"""The settings come from the environment and, on a developer's computer, from the file .env."""

import logging
import os
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]


def load_settings(path: Path = ROOT / ".env") -> None:
    """Read .env. The environment wins, and a line that nobody filled in does not count as a setting."""
    for name in [name for name, value in os.environ.items() if not value]:
        del os.environ[name]  # Docker Compose passes on such lines as empty variables
    for name, value in dotenv_values(path).items():
        if value and not os.getenv(name):
            os.environ[name] = value


def start_logging() -> None:
    """One line per event on the console. That is also what `docker compose logs` shows."""
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.WARNING)
    for name in ("opspilot", "waitress"):
        logging.getLogger(name).setLevel(logging.INFO)


def first_line(error: BaseException) -> str:
    """For the log and the page. Errors of databases and libraries can be long."""
    error = getattr(error, "orig", None) or error  # what PostgreSQL said, without the words of SQLAlchemy
    return (str(error).strip().splitlines() or [type(error).__name__])[0][:300]
