FROM node:22.22.2-bookworm-slim AS node

FROM python:3.12-slim-bookworm
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

WORKDIR /app
ENV PATH="/app/node_modules/.bin:$PATH" PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY agent/package.json agent/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --ignore-scripts --no-audit --no-fund \
    && npm rebuild opencode-ai --foreground-scripts \
    && pi --version && opencode --version
COPY agent/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY agent/run_opencode.py agent/container_entry.py ./agent/
COPY bin/mcp_bridge.py ./bin/
USER 65534:65534
ENTRYPOINT ["python3", "/app/agent/container_entry.py"]
