# check=skip=SecretsUsedInArgOrEnv
# Research Assist in one image: the API, web app, jobs and scheduler, MCP server (/mcp), pdftotext, git,
# the agent harness (Claude Code: alphaXiv, AI features) and the embedding model for semantic search.
#
#   docker compose up            → http://localhost:8484, with a sample library on the first start
#
# Everything the app writes (database, secrets, the harness login) lives in the /data volume.
#
# compose builds on every `up` (compose.yaml), so the slow steps (system packages, the harness, Python
# dependencies, the embedding model) come before the app's code: after a `git pull` only the code layers
# and the web app build run again. No image is referenced but the two base images: no `# syntax=` line
# and no `COPY --from=<registry image>`.

# --- web app -------------------------------------------------------------------------------------
FROM node:22-slim AS web
WORKDIR /src/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# --- server --------------------------------------------------------------------------------------
FROM python:3.13-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl git poppler-utils \
 && rm -rf /var/lib/apt/lists/*

# The user the server runs as, and the volume it writes to.
RUN useradd --create-home --uid 1000 --shell /bin/bash research \
 && mkdir -p /data \
 && chown research:research /data

# The agent harness, Claude Code, from its official installer. alphaXiv sync, Discover, the AI brief and
# "Ask this paper" run through it. Sign it in: `docker compose exec -it research-assist claude`
# (docs/SETUP.md "Connect your accounts").
# CLAUDE_CODE_VERSION: stable, latest or a version number.
ARG CLAUDE_CODE_VERSION=stable
RUN curl -fsSL https://claude.ai/install.sh -o /tmp/install-claude.sh \
 && bash /tmp/install-claude.sh "$CLAUDE_CODE_VERSION" \
 && install -m 0755 "$(readlink -f /root/.local/bin/claude)" /usr/local/bin/claude \
 && rm -rf /tmp/install-claude.sh /root/.local/bin/claude /root/.local/share/claude /root/.claude /root/.claude.json

RUN pip install --no-cache-dir --disable-pip-version-check --root-user-action=ignore "uv==0.11.*"
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app/backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# The embedding model (~65 MB), so semantic search works offline from the first start. This layer depends
# only on the lockfile and EMBED_MODEL, never on the app's code, so an update doesn't download it again.
# EMBED_MODEL must be research_assist.embeddings.MODEL_NAME: the check at the end fails the build otherwise
# (and backend/tests/test_packaging.py catches it first). HF_HOME keeps Hugging Face's own files (download
# logs, caches) out of the image; without progress bars the log says what is happening instead.
ARG EMBED_MODEL=BAAI/bge-small-en-v1.5
ENV RA_MODELS_DIR=/opt/research-assist/models
RUN echo "Downloading the embedding model $EMBED_MODEL (~65 MB; later builds reuse it)" \
 && HF_HOME=/tmp/hf HF_HUB_DISABLE_PROGRESS_BARS=1 HF_HUB_VERBOSITY=error \
    /app/.venv/bin/python -W "ignore:Cannot enable progress bars" -c \
      "import sys; from fastembed import TextEmbedding; TextEmbedding(sys.argv[1], cache_dir=sys.argv[2])" \
      "$EMBED_MODEL" "$RA_MODELS_DIR" \
 && rm -rf /tmp/hf \
 && chown -R research:research /opt/research-assist

# The app's code: everything from here on runs again after a code change (seconds).
COPY backend/ ./
RUN uv sync --frozen --no-dev
COPY --from=web /src/frontend/dist /app/frontend/dist

USER research
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    RA_HOST=0.0.0.0 \
    RA_PORT=8484 \
    RA_IN_CONTAINER=1 \
    RA_AUTH=none \
    RA_DATA_DIR=/data \
    RA_FRONTEND_DIST=/app/frontend/dist \
    CLAUDE_CONFIG_DIR=/data/claude \
    DISABLE_AUTOUPDATER=1
# As the server's user: the harness runs, and the baked model is the one the app uses and loads offline.
RUN CLAUDE_CONFIG_DIR=/tmp/claude-check claude --version && rm -rf /tmp/claude-check \
 && HF_HOME=/tmp/hf HF_HUB_OFFLINE=1 python -c \
      "import sys; from fastembed import TextEmbedding; from research_assist.embeddings import MODEL_NAME; \
assert MODEL_NAME == sys.argv[1], f'EMBED_MODEL is {sys.argv[1]!r} but the app uses {MODEL_NAME!r}'; \
TextEmbedding(MODEL_NAME, cache_dir=sys.argv[2], local_files_only=True)" "$EMBED_MODEL" "$RA_MODELS_DIR" \
 && rm -rf /tmp/hf
VOLUME /data
EXPOSE 8484
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8484/api/health || exit 1
CMD ["research-assist", "serve"]
