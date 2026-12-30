# A second pair of images, for projects that serve a page: Chromium and Playwright, so that a test can open it.
# The judge's is FROM the task image; the agents' is images/agent built FROM this one. Both share the browser's layer.
#
# In our containers Chromium needs the arguments --no-sandbox --disable-dev-shm-usage (swarm.environment.CHROMIUM_ARGS):
# there are no rights to make a sandbox of its own, and /dev/shm is small.
ARG BASE_IMAGE=swarm-task-python:3
FROM ${BASE_IMAGE}
ARG PLAYWRIGHT_VERSION=1.55.0
LABEL swarm.playwright.version="${PLAYWRIGHT_VERSION}"
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers
RUN pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
 && playwright install --with-deps --only-shell chromium \
 && rm -rf /var/lib/apt/lists/* /root/.cache
