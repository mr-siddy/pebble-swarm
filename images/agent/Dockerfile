# Agent image: a task image plus Node 22 and the two agent CLIs (Claude Code, Codex).
#
# Agents run as `runner` (uid 1000, HOME /home/runner), inherited from the task image. No
# credentials are baked in: api mode gets a lease token and gateway URL via env, owner
# subscription mode gets the owner's token at run time (see swarm.agents.build_run).
ARG BASE_IMAGE=swarm-task-python:2
ARG NODE_VERSION=22.24.0

FROM node:${NODE_VERSION}-bookworm-slim AS node

FROM ${BASE_IMAGE}
ARG NODE_VERSION
ARG CLAUDE_CODE_VERSION=2.1.353
ARG CODEX_VERSION=0.179.0
LABEL swarm.node.version="${NODE_VERSION}" \
      swarm.claude-code.version="${CLAUDE_CODE_VERSION}" \
      swarm.codex.version="${CODEX_VERSION}"
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates ripgrep \
 && rm -rf /var/lib/apt/lists/* \
 && npm install -g --no-fund --no-audit \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" \
 && npm cache clean --force \
 && rm -rf /root/.npm \
 && claude --version && codex --version
ENV DISABLE_AUTOUPDATER=1 \
    DISABLE_TELEMETRY=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1
