# Base image for Python tasks. Agents and graders have no network, so every
# dependency a task needs must be installed here.
#
# The grader runs containers as root with a read-only root filesystem and tmpfs /work, /tmp
# and /home/runner; untrusted code runs as `runner` (1000), the perf baseline as `baseline`
# (1001). python3 is required: the grader's root-side runner is a Python script.
FROM python:3.12-slim
ENV PYTHONNOUSERSITE=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends git procps \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest==8.3.4 \
 && useradd --create-home --uid 1000 runner \
 && useradd --no-create-home --uid 1001 baseline \
 && mkdir /work
WORKDIR /work
