"""Runs one dashboard container. Two implementations, one interface.

dashyard never waits on a container: ``start`` returns a handle that is stored in the
dashboard's instance record, and ``poll`` / ``address`` are called when someone next looks.
"""

import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import boto3

from .config import Settings
from .contract import split_s3_uri, split_secret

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
    # (environment variable, secret reference): from Secrets Manager, as named in dashboard.yaml
    secrets: tuple[tuple[str, str], ...] = ()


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

    def logs(self, handle: str, lines: int = 200) -> str:
        """The last ``lines`` lines the container wrote, oldest first. Empty if there are
        none (yet), or if the runner no longer has them."""

    def prepare(self, job: Job) -> None:
        """Called when a dashboard is registered or changed, before it is ever started:
        set up whatever limits it to its data locations."""

    def forget(self, name: str) -> None:
        """Called when a dashboard is removed: undo ``prepare``."""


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

    def _secrets_manager(self):
        return boto3.client(
            "secretsmanager",
            endpoint_url=self.settings.s3_endpoint_url,
            aws_access_key_id=self.settings.s3_access_key,
            aws_secret_access_key=self.settings.s3_secret_key,
            region_name=self.settings.region,
            verify=self.settings.s3_ca_bundle or None,
        )

    def prepare(self, job: Job) -> None:
        # The emulator has no IAM: there is no role to set up, and nothing is enforced.
        if job.secrets:  # but a secret that is not there is said now
            find_secrets(self._secrets_manager(), job)

    def _secret_values(self, job: Job) -> dict[str, str]:
        """Locally there is no ECS to hand the container its secrets, so dashyard reads
        them from the emulator and passes them on like any other setting. A stand-in: in
        AWS their values never pass through dashyard."""
        if not job.secrets:
            return {}
        client, out = self._secrets_manager(), {}
        for variable, ref in job.secrets:
            name, key = split_secret(ref)
            try:
                value = client.get_secret_value(SecretId=name)["SecretString"]
                out[variable] = json.loads(value)[key] if key else value
            except (client.exceptions.ClientError, KeyError, ValueError, TypeError) as e:
                raise RuntimeError(f"the secret for {variable} could not be read: {e}") from e
        return out

    def forget(self, name: str) -> None:
        pass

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
        try:  # from here on the companion exists: whatever goes wrong, take it down again
            cmd = [
                "run", "--detach", "--name", name, *labels,
                "--network", f"container:{name}-net",
                "--cpus", str(job.cpu / 1024),
                "--memory", f"{job.memory}m",
                "--label", f"{TIMEOUT_LABEL}={job.timeout_seconds or 0}",
            ]  # fmt: skip
            # Let the container's AWS SDK trust the emulator's certificate. The emulator
            # writes it owner-only and rewrites it at each start, so mount a fresh
            # world-readable copy (it is a public certificate).
            source = Path(self.settings.s3_ca_bundle).resolve()
            copy = source.parent / "ca-for-containers.pem"
            copy.write_bytes(source.read_bytes())
            copy.chmod(0o644)
            cmd += ["--volume", f"{copy}:{self.CA_PATH}:ro"]
            # The emulator has no IAM: it accepts any credentials and cannot limit them to
            # the dashboard's data locations. That limit is only real in AWS.
            env = {
                **env,
                "AWS_CA_BUNDLE": self.CA_PATH,
                "AWS_ENDPOINT_URL": f"https://127.0.0.1:{self.EMULATOR_PORT}",
                "AWS_ACCESS_KEY_ID": self.settings.s3_access_key,
                "AWS_SECRET_ACCESS_KEY": self.settings.s3_secret_key,
                **self._secret_values(job),
            }
            # As arguments, never through this process's own environment: a dashboard's
            # env must not be able to change how the docker command itself behaves (PATH,
            # DOCKER_HOST, ...). Nothing here is secret: v0 has no secrets, and the
            # emulator's keys are placeholders.
            for key, value in env.items():
                cmd += ["--env", f"{key}={value}"]
            _docker(*cmd, job.image)
        except Exception:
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

    def logs(self, handle: str, lines: int = 200) -> str:
        proc = subprocess.run(
            ["docker", "logs", "--tail", str(lines), handle], capture_output=True, text=True
        )
        return (proc.stdout + proc.stderr).strip() if proc.returncode == 0 else ""

    def address(self, handle: str, port: int) -> str | None:
        proc = subprocess.run(
            ["docker", "port", f"{handle}-net", f"{port}/tcp"], capture_output=True, text=True
        )
        lines = proc.stdout.split()
        return lines[0] if proc.returncode == 0 and lines else None

    def stop(self, handle: str) -> None:
        subprocess.run(["docker", "rm", "--force", handle, f"{handle}-net"], capture_output=True)


def _docker(*args: str) -> str:
    base = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "DOCKER_HOST")}
    proc = subprocess.run(["docker", *args], env=base, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {proc.stderr.strip()}")
    return proc.stdout


def _docker_time(value: str) -> datetime | None:
    """Docker timestamps have nanoseconds; '0001-01-01...' means 'not yet'."""
    if value.startswith("0001"):
        return None
    head, _, fraction = value.rstrip("Z").partition(".")
    return datetime.fromisoformat(f"{head}.{(fraction + '000000')[:6]}+00:00")


def find_secrets(client, job: Job) -> dict[str, tuple[str, str | None]]:
    """Where each of a job's secrets is: variable -> (the secret's full ARN, JSON key).

    Looks each one up by name without reading it. Raises ValueError, in words for whoever
    registered the dashboard, if one is not there."""
    located = {}
    for variable, ref in job.secrets:
        name, key = split_secret(ref)
        try:
            located[variable] = (client.describe_secret(SecretId=name)["ARN"], key)
        except client.exceptions.ClientError as e:
            code = e.response["Error"]["Code"]
            what = (
                "does not exist"
                if code == "ResourceNotFoundException"
                else f"cannot be found ({code})"
            )
            raise ValueError(
                f"secrets.{variable}: the secret '{name}' {what} in Secrets Manager. "
                "Create it there first; dashyard only ever holds its name"
            ) from e
    return located


def data_policy(data: tuple[str, ...]) -> dict | None:
    """The IAM policy that lets a dashboard read exactly its data locations.

    Read and list only. Listing is limited to the declared folders too, so a dashboard
    cannot even see the names of other objects in the same bucket. None if it has no data.
    """
    statements = []
    for uri in data:
        bucket, prefix = split_s3_uri(uri)
        arn = f"arn:aws:s3:::{bucket}"
        statements.append(
            {"Effect": "Allow", "Action": "s3:GetObject", "Resource": f"{arn}/{prefix}*"}
        )
        listing = {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": arn}
        if prefix:
            listing["Condition"] = {"StringLike": {"s3:prefix": [prefix, f"{prefix}*"]}}
        statements.append(listing)
        statements.append({"Effect": "Allow", "Action": "s3:GetBucketLocation", "Resource": arn})
    return {"Version": "2012-10-17", "Statement": statements} if statements else None


# A big number rather than "infinity", which not every `sleep` understands.
NO_TIMEOUT = str(10 * 365 * 24 * 3600)


class FargateRunner:
    """AWS mode: ECS ``RunTask`` on Fargate, one IAM role per dashboard.

    The stack owns a template task definition (logging, timeout sidecar). Images cannot be
    overridden at RunTask time, so each start registers a revision of ``dashyard-<name>``
    copied from the template with the dashboard's image, port, size and task role.

    The task role is how a dashboard gets its S3 access: ``dashyard-<name>``, created by
    ``prepare`` with a policy for exactly its data locations. ECS hands the container that
    role's credentials and refreshes them, so nothing expires however long it runs. Every
    such role carries the stack's permissions boundary (read-only S3, never dashyard's own
    bucket); dashyard's own permissions do not let it create a role without it.
    """

    ROLE_PATH = "/dashyard/"
    POLICY_NAME = "data"

    def __init__(self, settings: Settings, ecs=None, iam=None, cloudwatch=None, secrets=None):
        self.settings = settings
        self.ecs = ecs or boto3.client("ecs", region_name=settings.region)
        self.iam = iam or boto3.client("iam", region_name=settings.region)
        self.cloudwatch = cloudwatch or boto3.client("logs", region_name=settings.region)
        self.secrets = secrets or boto3.client("secretsmanager", region_name=settings.region)

    def _role_name(self, name: str) -> str:
        return f"dashyard-{name}"

    def prepare(self, job: Job) -> str:
        """Create or update the dashboard's role. Returns its ARN."""
        find_secrets(self.secrets, job)  # before anything is created: a missing one is said now
        role_name = self._role_name(job.name)
        trust = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"Service": "ecs-tasks.amazonaws.com"},
                    "Action": "sts:AssumeRole",
                    "Condition": {"StringEquals": {"aws:SourceAccount": self.settings.account_id}},
                }
            ],
        }
        try:
            arn = self.iam.create_role(
                Path=self.ROLE_PATH,
                RoleName=role_name,
                AssumeRolePolicyDocument=json.dumps(trust),
                PermissionsBoundary=self.settings.dashboard_boundary_arn,
                Description=f"S3 read access for the dashyard dashboard '{job.name}'",
                Tags=[{"Key": "dashyard:dashboard", "Value": job.name}],
            )["Role"]["Arn"]
        except self.iam.exceptions.EntityAlreadyExistsException:
            arn = self.iam.get_role(RoleName=role_name)["Role"]["Arn"]
        policy = data_policy(job.data)
        if policy:
            self.iam.put_role_policy(
                RoleName=role_name, PolicyName=self.POLICY_NAME, PolicyDocument=json.dumps(policy)
            )
        else:
            self._delete_policy(role_name)
        return arn

    def _delete_policy(self, role_name: str) -> None:
        try:
            self.iam.delete_role_policy(RoleName=role_name, PolicyName=self.POLICY_NAME)
        except self.iam.exceptions.NoSuchEntityException:
            pass

    def forget(self, name: str) -> None:
        role_name = self._role_name(name)
        self._delete_policy(role_name)
        try:
            self.iam.delete_role(RoleName=role_name)
        except self.iam.exceptions.NoSuchEntityException:
            pass

    def start(self, job: Job, instance_id: str, env: dict[str, str]) -> str:
        role_arn = self.prepare(job)  # also brings the policy in line with the definition
        template = self.ecs.describe_task_definition(taskDefinition=self.settings.task_template)[
            "taskDefinition"
        ]
        containers = template["containerDefinitions"]
        main = next(c for c in containers if c["name"] == "dashboard")
        main["image"] = job.image
        main["portMappings"] = [{"containerPort": job.port, "protocol": "tcp"}]
        # Secrets are named, never read, by dashyard: ECS fetches each one itself (with the
        # template's execution role) and puts it in the container's environment.
        located = find_secrets(self.secrets, job)
        if located:
            main["secrets"] = [
                {"name": variable, "valueFrom": f"{arn}:{key}::" if key else arn}
                for variable, (arn, key) in located.items()
            ]
        tags = [{"key": "dashyard:dashboard", "value": job.name}]
        task_def = self.ecs.register_task_definition(
            family=f"dashyard-{job.name}",
            containerDefinitions=containers,
            cpu=str(job.cpu),
            memory=str(job.memory),
            networkMode="awsvpc",
            requiresCompatibilities=["FARGATE"],
            executionRoleArn=template["executionRoleArn"],
            taskRoleArn=role_arn,
            runtimePlatform=template.get("runtimePlatform", {"operatingSystemFamily": "LINUX"}),
            tags=tags,
        )["taskDefinition"]["taskDefinitionArn"]
        request = {
            "cluster": self.settings.ecs_cluster,
            "taskDefinition": task_def,
            "launchType": "FARGATE",
            "networkConfiguration": {
                "awsvpcConfiguration": {
                    "subnets": self.settings.subnets.split(","),
                    # Inbound only from dashyard's own security group (see infra/stack.py).
                    "securityGroups": [self.settings.dashboard_security_group],
                    # A public address is for pulling the image without a NAT gateway;
                    # nothing can connect in. In private subnets there is none.
                    "assignPublicIp": "ENABLED" if self.settings.assign_public_ip else "DISABLED",
                }
            },
            "overrides": {
                "containerOverrides": [
                    {
                        "name": "dashboard",
                        "environment": [{"name": k, "value": v} for k, v in env.items()],
                    },
                    {
                        "name": "timeout",
                        "environment": [
                            {
                                "name": "TIMEOUT_SECONDS",
                                "value": str(job.timeout_seconds or NO_TIMEOUT),
                            }
                        ],
                    },
                ]
            },
            "tags": [*tags, {"key": "dashyard:instance", "value": instance_id}],
        }
        # A role made a moment ago can take a few seconds to be usable by ECS.
        for attempt in range(6):
            try:
                result = self.ecs.run_task(**request)
                break
            except self.ecs.exceptions.ClientError as e:
                if "assume" not in str(e).lower() or attempt == 5:
                    raise
                time.sleep(3)
        if not result["tasks"]:
            reasons = "; ".join(f["reason"] for f in result.get("failures", [])) or "unknown"
            raise RuntimeError(f"ECS did not start the task: {reasons}")
        return result["tasks"][0]["taskArn"]

    def _task(self, handle: str) -> dict | None:
        result = self.ecs.describe_tasks(cluster=self.settings.ecs_cluster, tasks=[handle])
        return result["tasks"][0] if result["tasks"] else None

    def poll(self, handle: str) -> RunState:
        task = self._task(handle)
        if task is None:  # ECS forgets stopped tasks after about an hour
            return RunState(False, None, "task no longer exists", gone=True)
        if task["lastStatus"] != "STOPPED":
            return RunState(True)
        codes = {c["name"]: c.get("exitCode") for c in task["containers"]}
        if codes.get("timeout") == TIMEOUT_EXIT_CODE:
            return RunState(False, TIMEOUT_EXIT_CODE, "timed out")
        # ECS often gives the same sentence for the task and for its container: say it once.
        reasons = [task.get("stoppedReason", "")]
        reasons += [c.get("reason", "") for c in task["containers"] if c["name"] == "dashboard"]
        said = list(dict.fromkeys(r for r in reasons if r))
        return RunState(False, codes.get("dashboard"), "\n".join(said))

    def logs(self, handle: str, lines: int = 200) -> str:
        # The template task definition logs the dashboard container to the stack's log
        # group, one stream per task: <prefix>/<container name>/<task id>.
        stream = f"dashboard/dashboard/{handle.rsplit('/', 1)[-1]}"
        try:
            events = self.cloudwatch.get_log_events(
                logGroupName=self.settings.dashboard_log_group,
                logStreamName=stream,
                limit=lines,
                startFromHead=False,
            )["events"]
        except self.cloudwatch.exceptions.ResourceNotFoundException:
            return ""  # nothing written yet, or the stream has expired
        return "\n".join(e["message"].rstrip("\n") for e in events)

    def address(self, handle: str, port: int) -> str | None:
        task = self._task(handle)
        for attachment in (task or {}).get("attachments", []):
            for detail in attachment.get("details", []):
                if detail["name"] == "privateIPv4Address":
                    return f"{detail['value']}:{port}"
        return None  # the task has no network interface yet

    def stop(self, handle: str) -> None:
        try:
            self.ecs.stop_task(
                cluster=self.settings.ecs_cluster, task=handle, reason="stopped by dashyard"
            )
        except self.ecs.exceptions.ClientError:
            pass  # already gone


def make_runner(settings: Settings) -> Runner:
    return FargateRunner(settings) if settings.is_aws else DockerRunner(settings)
