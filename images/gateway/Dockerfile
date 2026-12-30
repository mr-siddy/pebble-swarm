# The metering gateway (spec §7.3). Build with swarm.gateway.build_image(), which sends a minimal
# context: this Dockerfile, pyproject.toml, uv.lock and src/swarm.
#
# Runtime env: SWARM_DATABASE_URL, ANTHROPIC_API_KEY, OPENAI_API_KEY, SWARM_UPSTREAM_ANTHROPIC,
# SWARM_UPSTREAM_OPENAI, PORT (8787). SWARM_DATABASE_URL is required. Runs as an unprivileged
# user; works with a read-only rootfs. Base images are pinned by (multi-arch index) digest.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
COPY --from=ghcr.io/astral-sh/uv:0.8.15@sha256:a5727064a0de127bdb7c9d3c1383f3a9ac307d9f2d8a391edc7896c54289ced0 /uv /usr/local/bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv PATH=/opt/venv/bin:$PATH PYTHONPATH=/app/src PORT=8787
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN rm -rf /root/.cache \
 && useradd --no-create-home --uid 10001 gateway
USER 10001
EXPOSE 8787
CMD ["python", "-m", "swarm.gateway"]
