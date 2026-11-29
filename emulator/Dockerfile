# AWS Emulator (https://github.com/aws/aws-emulator), installed from AWS's own package.
# AWS publishes packages, not a container image, so this builds one.
# The base image is an argument so it can come from a mirror (Docker Hub rate-limits pulls).
ARG BASE_IMAGE=amazonlinux:2023
FROM ${BASE_IMAGE}
ARG TARGETARCH
RUN arch=$([ "$TARGETARCH" = "arm64" ] && echo aarch64 || echo x86_64) \
 && dnf install -y \
      "https://downloads.aws.com/aws-emulator/packages/aws-emulator/LTS/latest/aws-emulator-${arch}.rpm" \
 && dnf clean all \
 && mkdir -p /home/emulator && chown 1000:1000 /home/emulator
# The same image doubles as the forwarder that lets each dashboard container reach the
# emulator on its own 127.0.0.1 (see forward.py and DockerRunner in src/dashyard/runner.py).
COPY forward.py /opt/dashyard/forward.py
ENV HOME=/home/emulator
USER 1000:1000
EXPOSE 9297
ENTRYPOINT ["aws-emulator", "--bind", "0.0.0.0"]
