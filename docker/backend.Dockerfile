# The API in Flask, and the web page.
#
#   docker build -f docker/backend.Dockerfile -t opspilot-backend:0.1.0 .

# Node.js is only needed to build the page. The finished image does not contain it.
FROM node:24-slim AS page
WORKDIR /page
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend ./
RUN npm run build

FROM python:3.11-slim
WORKDIR /app

COPY pyproject.toml constraints.txt ./
RUN pip install --no-cache-dir -c constraints.txt ".[backend]"

COPY --from=page /page/dist ./frontend/dist
# From mcp_server/ it needs only the module that signs approved actions.
COPY mcp_server/__init__.py mcp_server/approval.py ./mcp_server/
COPY backend ./backend
COPY main.py ./

ENV PYTHONUNBUFFERED=1 OPSPILOT_HOST=0.0.0.0
EXPOSE 8100

USER 10001
CMD ["python", "main.py"]
