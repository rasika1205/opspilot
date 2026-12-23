# The MCP server, the only service that knows the GitHub token. On its own:
#
#   docker build -f docker/mcp.Dockerfile -t opspilot-mcp:0.1.0 .
#   docker run --rm --env-file .env -p 127.0.0.1:8101:8101 opspilot-mcp:0.1.0

FROM python:3.11-slim
WORKDIR /app

# The packages come before the code. Docker keeps finished layers, so after a change
# in the code only the lines below this one run again.
COPY pyproject.toml constraints.txt ./
RUN pip install --no-cache-dir -c constraints.txt ".[mcp]"

COPY mcp_server ./mcp_server

# Show every line in the log at once. Listen to other containers, not only to this one.
ENV PYTHONUNBUFFERED=1 MCP_HOST=0.0.0.0
EXPOSE 8101

# Not root, and not the owner of these files either.
USER 10001
CMD ["python", "-m", "mcp_server.server", "--http"]
