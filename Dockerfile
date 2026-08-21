# Offendersearch MCP server — streamable-HTTP transport for Cloud Run.
#
# Build from THIS directory (self-contained; it does not need the engine):
#   docker build -t offendersearch-mcp services/mcp-server
#
# The container serves the MCP streamable-HTTP endpoint at /mcp. Point an MCP
# client (Claude Desktop, Claude API, agent runtime) at https://<host>/mcp and
# send the API key in the X-API-Key header (or bake a single-tenant key in via
# the OFFENDERSEARCH_API_KEY env var).
FROM python:3.11-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MCP_TRANSPORT=streamable-http

WORKDIR /app

# Deps first for layer caching.
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py ./server.py

# Non-root.
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser

# Cloud Run injects PORT (default 8080). FastMCP/uvicorn reads it via FASTMCP_PORT;
# we bind uvicorn to $PORT directly for the streamable-HTTP ASGI app.
ENV PORT=8080
EXPOSE 8080

# Serve the streamable-HTTP ASGI app (exposed as `http_app` in server.py). The
# MCP endpoint is mounted at /mcp.
CMD ["sh", "-c", "exec uvicorn server:http_app --host 0.0.0.0 --port ${PORT:-8080}"]
