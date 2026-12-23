# The agent service: Google ADK and the model. It has no port, because nobody calls it.
# It takes its work from PostgreSQL, and Redis tells it when to look.
#
#   docker build -f docker/agents.Dockerfile -t opspilot-agents:0.1.0 .

FROM python:3.11-slim
WORKDIR /app

COPY pyproject.toml constraints.txt ./
RUN pip install --no-cache-dir -c constraints.txt ".[agents]"

# The rules, the tables and the data formats are in backend/. Both services use them.
COPY backend ./backend
COPY agents ./agents

ENV PYTHONUNBUFFERED=1
USER 10001
CMD ["python", "-m", "agents.service"]
