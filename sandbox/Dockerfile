# Task sandbox and verifier image. The agent's commands run here, never on the host.
FROM python:3.13-slim-bookworm

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ripgrep \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest==8.3.5 \
 && useradd --uid 10001 --user-group --no-create-home agent \
 && mkdir /workspace && chown 10001:10001 /workspace

# The root filesystem is mounted read-only at run time; HOME and /tmp are tmpfs.
ENV HOME=/tmp \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GIT_CONFIG_NOSYSTEM=1

USER 10001:10001
WORKDIR /workspace
CMD ["sleep", "infinity"]
