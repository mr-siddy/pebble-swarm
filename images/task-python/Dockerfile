# What the judge runs everything in: Python 3.12, git, pytest, and Node 22 with npm for projects with a frontend.
# Graders have no network. What a prepared task needs must be installed here; a project's own packages come in a
# volume (swarm.environment).
#
# The grader runs containers as root with a read-only root filesystem and tmpfs /work, /tmp
# and /home/runner; untrusted code runs as `runner` (1000), the perf baseline as `baseline`
# (1001). python3 is required: the grader's root-side runner is a Python script.
ARG NODE_VERSION=22.24.0
FROM node:${NODE_VERSION}-bookworm-slim AS node

FROM python:3.12-slim
ARG NODE_VERSION
LABEL swarm.node.version="${NODE_VERSION}"
ENV PYTHONNOUSERSITE=1
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN apt-get update \
 && apt-get install -y --no-install-recommends git procps \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir pytest==8.3.4 \
 && ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && useradd --create-home --uid 1000 runner \
 && useradd --no-create-home --uid 1001 baseline \
 && mkdir /work
WORKDIR /work
