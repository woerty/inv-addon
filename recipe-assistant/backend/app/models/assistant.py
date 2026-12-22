"""The assistant's conversations: threads, turns, the exact API messages, proposals.

A thread is one conversation. Each question starts a turn: the typed text,
who asked, how it ended and what it cost. The messages are the protocol sent
to Claude, append-only and numbered per thread by `seq`; `content` holds the
API blocks exactly as sent or received (thinking blocks with their signature,
`tool_use`, `tool_result`, ...), `synthetic` marks blocks the server wrote
itself. A proposal is a change Claude suggested; nothing happens until a
person taps it.

Times the app sets are naive UTC.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class AssistantThread(Base):
    __tablename__ = "assistant_threads"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )
    #: Input tokens of the thread's last model round (cache included): how long it has grown.
    last_input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    turns: Mapped[list[AssistantTurn]] = relationship(
        back_populates="thread", cascade="all, delete-orphan", order_by="AssistantTurn.id"
    )
    messages: Mapped[list[AssistantMessage]] = relationship(
        back_populates="thread", cascade="all, delete-orphan", order_by="AssistantMessage.seq"
    )
    proposals: Mapped[list[AssistantProposal]] = relationship(
        back_populates="thread", cascade="all, delete-orphan", order_by="AssistantProposal.id"
    )


class AssistantTurn(Base):
    __tablename__ = "assistant_turns"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assistant_threads.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    #: The text as typed.
    question: Mapped[str] = mapped_column(Text, nullable=False)
    author: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")
    #: "running", "done", "stopped", "failed" or "refused".
    status: Mapped[str] = mapped_column(String, nullable=False)
    #: Why it failed, in German.
    error: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default="")
    #: Text of an answer cut off mid-stream; never part of the protocol.
    partial_text: Mapped[str] = mapped_column(
        Text, nullable=False, default="", server_default=""
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    input_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    output_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    cache_read_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    cache_write_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    #: Estimated cost in millionths of a US dollar.
    cost_usd_micros: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    #: Which models answered, fallback included.
    models: Mapped[str] = mapped_column(String, nullable=False, default="", server_default="")

    thread: Mapped[AssistantThread] = relationship(back_populates="turns")
    messages: Mapped[list[AssistantMessage]] = relationship(
        back_populates="turn", cascade="all, delete-orphan", order_by="AssistantMessage.seq"
    )


class AssistantMessage(Base):
    __tablename__ = "assistant_messages"
    __table_args__ = (
        UniqueConstraint("thread_id", "seq", name="uq_assistant_messages_thread_id_seq"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assistant_threads.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    turn_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assistant_turns.id", ondelete="CASCADE"), nullable=False
    )
    #: Position in the thread's protocol.
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    #: "user" or "assistant".
    role: Mapped[str] = mapped_column(String, nullable=False)
    #: The API content blocks, exactly as sent or received.
    content: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False)
    #: Written by the server, not typed or answered (hidden on the page).
    synthetic: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )

    thread: Mapped[AssistantThread] = relationship(back_populates="messages")
    turn: Mapped[AssistantTurn] = relationship(back_populates="messages")


class AssistantProposal(Base):
    __tablename__ = "assistant_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assistant_threads.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    turn_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assistant_turns.id", ondelete="CASCADE"), nullable=False
    )
    #: The `tool_use` block that made the proposal.
    tool_use_id: Mapped[str] = mapped_column(String, nullable=False)
    #: "cart", "plan", "stock" or "rule".
    kind: Mapped[str] = mapped_column(String, nullable=False)
    #: "pending", "running", "done", "partial", "failed", "dismissed",
    #: "superseded" or "expired".
    status: Mapped[str] = mapped_column(String, nullable=False, index=True)
    #: What the card shows and a tap carries out. (none_as_null: None is SQL NULL, not JSON null.)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON(none_as_null=True), nullable=False)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=_utcnow, server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    #: When the result was told to Claude (in the next question of the thread).
    reported_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    thread: Mapped[AssistantThread] = relationship(back_populates="proposals")
