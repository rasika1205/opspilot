"""PostgreSQL: the tables, and the connection to them.

ADK keeps its own tables (sessions, events, ...) in the same database. Those hold
the exact place where a workflow stopped. The tables here hold what people look at.
"""

import os
from datetime import datetime
from typing import Any

from sqlalchemy import (
    URL,
    CheckConstraint,
    Connection,
    DateTime,
    Engine,
    ForeignKey,
    Identity,
    Text,
    create_engine,
    func,
    inspect,
    make_url,
    select,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from backend.settings import ROOT

EMBEDDED_DATA = ROOT / ".data" / "postgres"

ACTIVE = ("running", "executing")  # the agent service is, or should be, working on it
STATUSES = (*ACTIVE, "awaiting_approval", "completed", "rejected", "failed")


class Base(DeclarativeBase):
    type_annotation_map = {
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB(none_as_null=True),
        list[str]: JSONB(none_as_null=True),
        Any: JSONB(none_as_null=True),
        str: Text,
    }


class Workflow(Base):
    __tablename__ = "workflows"
    __table_args__ = (CheckConstraint(f"status IN {STATUSES}", name="known_status"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    request: Mapped[str]
    dry_run: Mapped[bool]
    status: Mapped[str] = mapped_column(default="running", index=True)
    proposal: Mapped[dict[str, Any] | None]
    result: Mapped[dict[str, Any] | None]
    error: Mapped[str | None]
    # How often the agent service began to work on it without getting to an end since then.
    starts: Mapped[int] = mapped_column(default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class WorkflowStep(Base):
    """One finished or running piece of work: a plain step, an agent call or a tool call."""

    __tablename__ = "workflow_steps"

    id: Mapped[int] = mapped_column(Identity(), primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str]  # step, agent or tool
    name: Mapped[str]
    status: Mapped[str] = mapped_column(default="running")  # running, completed, failed or interrupted
    input: Mapped[Any | None]
    output: Mapped[Any | None]
    error: Mapped[str | None]
    tokens: Mapped[int | None]
    started_at: Mapped[datetime] = mapped_column(server_default=func.clock_timestamp())
    finished_at: Mapped[datetime | None]


class Approval(Base):
    __tablename__ = "approvals"

    # One decision per workflow: the unique key makes a second one impossible.
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), primary_key=True)
    decision: Mapped[str]
    comment: Mapped[str] = mapped_column(default="")
    actions: Mapped[list[str] | None]  # keys of the approved actions; null means all of them
    # The key of each approved action and its signature. A dry run has none, so it can never write.
    signatures: Mapped[dict[str, Any] | None]
    decided_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ExecutedAction(Base):
    """One write to GitHub. The row is saved as "intent" before the write and updated after it."""

    __tablename__ = "executed_actions"

    key: Mapped[str] = mapped_column(primary_key=True)
    workflow_id: Mapped[str] = mapped_column(ForeignKey("workflows.id", ondelete="CASCADE"), index=True)
    step: Mapped[str]
    title: Mapped[str]
    status: Mapped[str] = mapped_column(default="intent")  # intent, done, dry_run or failed
    issue_number: Mapped[int | None]
    issue_url: Mapped[str | None]
    recovered: Mapped[bool] = mapped_column(default=False)
    error: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]


# ---- the server ----------------------------------------------------------------------------

_embedded: Any = None  # keeps the embedded server running for as long as this process does


def _embedded_url() -> str:
    global _embedded
    try:
        import pixeltable_pgserver
        import psutil
    except ImportError:
        raise RuntimeError(
            'Set DATABASE_URL in .env, or install the embedded server: pip install -e ".[dev]"'
        ) from None
    EMBEDDED_DATA.mkdir(parents=True, exist_ok=True)
    _embedded = pixeltable_pgserver.get_server(EMBEDDED_DATA)
    # The library stops the server together with its last user. It never forgets a user that crashed.
    users = _embedded.global_process_id_list
    for pid in users.get_and_add(os.getpid()):
        if not psutil.pid_exists(pid):
            users.get_and_remove(pid)
    return _embedded.get_uri()


def database_url() -> URL:
    """The address in DATABASE_URL. Without one, start an embedded server that stops with this process."""
    return make_url(os.getenv("DATABASE_URL") or _embedded_url())


def open_engine(url: URL) -> Engine:
    """For the API. The agent service works with asyncio and opens its own."""
    options = {"connect_timeout": 5, "options": "-c timezone=utc"}
    return create_engine(url.set(drivername="postgresql+psycopg"), pool_pre_ping=True, connect_args=options)


# ---- the tables ------------------------------------------------------------------------------

TABLES_LOCK = 8100  # any number, but the same in every service

# For a database from before the agents became a service of their own.
CHANGES = (
    "ALTER TABLE approvals ADD COLUMN signatures JSONB",
    "ALTER TABLE workflows ADD COLUMN starts INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE workflows DROP COLUMN IF EXISTS recoveries",
)


def create_tables(connection: Connection) -> None:
    """Create what is missing. All services do this when they start, so the lock lets one go first."""
    connection.execute(select(func.pg_advisory_xact_lock(TABLES_LOCK)))
    Base.metadata.create_all(connection)
    if "starts" not in {column["name"] for column in inspect(connection).get_columns("workflows")}:
        for change in CHANGES:
            connection.execute(text(change))
