"""Runs one dashboard container. Two implementations, one interface.

dashyard never waits on a container: ``start`` returns a handle that is stored in the
dashboard's instance record, and ``poll`` / ``address`` are called when someone next looks.
"""

import json
import os
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from .config import Settings

TIMEOUT_EXIT_CODE = 124
TIMEOUT_LABEL = "dashyard.timeout_seconds"


@dataclass(frozen=True)
class Job:
    """What to run: an unmodified image that serves HTTP on ``port``."""

    name: str  # the dashboard's name
    image: str
    port: int
    cpu: int
    memory: int
    timeout_seconds: int | None = None  # hard limit on one start; None = runs until stopped
    data: tuple[str, ...] = ()  # the S3 locations it may read


@dataclass
class RunState:
    running: bool
    exit_code: int | None = None
    detail: str = ""  # why it stopped, if it did: log tail or stop reason
    gone: bool = False  # the runner no longer knows this container; nothing can be said


class Runner(Protocol):
    def start(self, job: Job, instance_id: str, env: dict[str, str]) -> str:
        """Start the container with ``env`` and return a handle for the other methods."""

    def poll(self, handle: str) -> RunState:
        """Report whether the container is still running and, if not, how it ended."""

    def address(self, handle: str, port: int) -> str | None:
        """``host:port`` where dashyard can reach the container, once it has one."""

    def stop(self, handle: str) -> None:
        """Stop the container now and forget it. Harmless if it has already gone."""


class DockerRunner:
    """Local mode: ``docker run``, with the container's port published on a free local port.

    The emulator's certificate is only valid for 127.0.0.1, and an unmodified container
    listens on a port of its own choosing, so it can neither call the emulator by name nor
    share the emulator's network namespace (two Streamlit dashboards would both want 8501).
    So each dashboard gets a small companion container first: it owns the network namespace
    and the published port, and forwards 127.0.0.1:9297 to the emulator. The dashboard then
    joins that namespace, where https://127.0.0.1:9297 works as it does on the host.
    """

    CA_PATH = "/etc/dashyard/emulator-ca.pem"
    EMULATOR_PORT = "9297"

    def __init__(self, settings: Settings):
        self.settings = settings

    def start(self, job: Job, instance_id: str, env: dict[str, str]) -> str:
        name = f"dashyard-{job.name}-{instance_id}"
        labels = ["--label", f"dashyard.dashboard={job.name}"]
        _docker(
            "run", "--detach", "--name", f"{name}-net", *labels,
            "--network", self.settings.docker_network,
            "--publish", f"127.0.0.1::{job.port}",
            "--entrypoint", "python3", self.settings.emulator_image,
            "/opt/dashyard/forward.py", self.settings.emulator_host, self.EMULATOR_PORT,
        )  # fmt: skip
        cmd = [
            "run", "--detach", "--name", name, *labels,
            "--network", f"container:{name}-net",
            "--cpus", str(job.cpu / 1024),
            "--memory", f"{job.memory}m",
            "--label", f"{TIMEOUT_LABEL}={job.timeout_seconds or 0}",
        ]  # fmt: skip
        # Let the container's AWS SDK trust the emulator's certificate. The emulator writes
        # it owner-only and rewrites it at each start, so mount a fresh world-readable copy
        # (it is a public certificate).
        source = Path(self.settings.s3_ca_bundle).resolve()
        copy = source.parent / "ca-for-containers.pem"
        copy.write_bytes(source.read_bytes())
        copy.chmod(0o644)
        cmd += ["--volume", f"{copy}:{self.CA_PATH}:ro"]
        # The emulator has no IAM: it accepts any credentials and cannot limit them to the
        # dashboard's data locations. That limit is only real in AWS.
        env = {
            **env,
            "AWS_CA_BUNDLE": self.CA_PATH,
            "AWS_ENDPOINT_URL": f"https://127.0.0.1:{self.EMULATOR_PORT}",
            "AWS_ACCESS_KEY_ID": self.settings.s3_access_key,
            "AWS_SECRET_ACCESS_KEY": self.settings.s3_secret_key,
        }
        for key in env:
            cmd += ["--env", key]  # values come from the subprocess env, not the command line
        try:
            _docker(*cmd, job.image, env=env)
        except RuntimeError:
            self.stop(name)
            raise
        if job.timeout_seconds:
            # Hard limit, even if nobody is looking. If this process restarts the timer is
            # lost, so poll() enforces the same deadline from the container's start time.
            timer = threading.Timer(job.timeout_seconds, self._kill, [name])
            timer.daemon = True
            timer.start()
        return name

    @staticmethod
    def _kill(name: str) -> None:
        subprocess.run(["docker", "kill", name], capture_output=True)

    def poll(self, handle: str) -> RunState:
        proc = subprocess.run(
            ["docker", "inspect", "--format", "{{json .}}", handle], capture_output=True, text=True
        )
        if proc.returncode != 0:
            return RunState(False, None, "container no longer exists", gone=True)
        info = json.loads(proc.stdout)
        state = info["State"]
        timeout = int(info["Config"]["Labels"].get(TIMEOUT_LABEL, 0))
        started = _docker_time(state["StartedAt"])
        if state["Status"] in ("created", "running"):
            overdue = (
                timeout and started and (datetime.now(UTC) - started).total_seconds() > timeout
            )
            if not overdue:
                return RunState(True)
            self._kill(handle)
            return RunState(False, TIMEOUT_EXIT_CODE, "timed out")
        code = state["ExitCode"]
        if code == 137 and not state.get("OOMKilled"):
            finished = _docker_time(state["FinishedAt"])
            if timeout and started and finished and (finished - started).total_seconds() >= timeout:
                return RunState(False, TIMEOUT_EXIT_CODE, "timed out")
        logs = subprocess.run(
            ["docker", "logs", "--tail", "15", handle], capture_output=True, text=True
        )
        detail = (logs.stdout + logs.stderr).strip()
        if state.get("OOMKilled"):
            detail = f"out of memory\n{detail}".strip()
        return RunState(False, code, detail)

    def address(self, handle: str, port: int) -> str | None:
        proc = subprocess.run(
            ["docker", "port", f"{handle}-net", f"{port}/tcp"], capture_output=True, text=True
        )
        lines = proc.stdout.split()
        return lines[0] if proc.returncode == 0 and lines else None

    def stop(self, handle: str) -> None:
        subprocess.run(["docker", "rm", "--force", handle, f"{handle}-net"], capture_output=True)


def _docker(*args: str, env: dict[str, str] | None = None) -> str:
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST")}
    proc = subprocess.run(
        ["docker", *args], env={**base, **(env or {})}, capture_output=True, text=True
    )
    if proc.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout


def _docker_time(value: str) -> datetime | None:
    """Docker timestamps have nanoseconds; '0001-01-01...' means 'not yet'."""
    if value.startswith("0001"):
        return None
    head, _, fraction = value.rstrip("Z").partition(".")
    return datetime.fromisoformat(f"{head}.{(fraction + '000000')[:6]}+00:00")


def make_runner(settings: Settings) -> Runner:
    if settings.is_aws:
        raise NotImplementedError("the Fargate runner arrives with the AWS stack")
    return DockerRunner(settings)
