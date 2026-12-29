"""SqlHistoryStorage — per-message HistoryStorage via SQLAlchemy async (PG or SQLite).

One ``ModelMessage`` per row in ``chat_messages`` — no giant JSON blobs, no
in-memory cache, no whole-chat reads on every turn. ``get_conversation`` reads
only the tail rows needed for the window; ``add_messages`` appends new rows.
"""

import logging
from datetime import datetime
from typing import List

from pydantic import TypeAdapter
from pydantic_ai.messages import ModelMessage
from sqlalchemy import delete, func, select

from kibernikto.ai.agent.core.config import AGENT_KIBERNIKTO_SETTINGS
from kibernikto.storage.base import _sanitize, _window
from kibernikto.storage.config import STORAGE_SETTINGS
from kibernikto.storage.sql.engine import get_session
from kibernikto.storage.sql.models import ChatMessageRow

logger = logging.getLogger(__name__)

# Single-message adapter — the payload column stores one serialized ModelMessage.
_message_adapter: TypeAdapter = TypeAdapter(ModelMessage)

# Slack multiplier moved to STORAGE_SETTINGS.HISTORY_WINDOW_SLACK.


class SqlHistoryStorage:  # satisfies HistoryStorage (structural)
    """Per-message history storage — one row per ``ModelMessage``."""

    def __init__(
        self,
        *,
        name: str,
        history_size: int = AGENT_KIBERNIKTO_SETTINGS.HISTORY_SIZE,
        keep_thinking: bool = AGENT_KIBERNIKTO_SETTINGS.KEEP_THINKING_IN_HISTORY,
    ) -> None:
        self._name = name
        self._history_size = history_size
        self._keep_thinking = keep_thinking

    async def _read_tail(self, conversation_id: str, limit: int) -> List[ModelMessage]:
        """Read the last ``limit`` messages for *conversation_id*, oldest-first."""
        cid = str(conversation_id)
        async with await get_session() as session:
            stmt = (
                select(ChatMessageRow.payload)
                .where(
                    ChatMessageRow.conversation_id == cid,
                    ChatMessageRow.name == self._name,
                )
                .order_by(ChatMessageRow.seq.desc())
                .limit(limit)
            )
            rows = (await session.execute(stmt)).scalars().all()
        messages: List[ModelMessage] = []
        for raw in reversed(rows):
            try:
                messages.append(_message_adapter.validate_python(raw))
            except Exception as exc:
                logger.warning("Skipping unparseable message for conversation %s: %s", cid, exc)
        return messages

    async def _next_seq(self, session, conversation_id: str) -> int:
        stmt = select(func.coalesce(func.max(ChatMessageRow.seq), -1)).where(
            ChatMessageRow.conversation_id == conversation_id,
            ChatMessageRow.name == self._name,
        )
        return (await session.execute(stmt)).scalar_one() + 1

    # ── HistoryStorage ─────────────────────────────────────────────────────

    async def get_conversation(self, conversation_id: str) -> List[ModelMessage]:
        # Fetch the tail with slack so _window can align to a request boundary.
        tail = await self._read_tail(conversation_id, self._history_size * STORAGE_SETTINGS.HISTORY_WINDOW_SLACK)
        return _window(tail, self._history_size)

    async def get_full_conversation(self, conversation_id: str, limit: int = 5000) -> List[ModelMessage]:
        return await self._read_tail(conversation_id, limit)

    async def get_active_conversations(self, since: datetime) -> set[str]:
        stmt = (
            select(ChatMessageRow.conversation_id)
            .where(ChatMessageRow.name == self._name, ChatMessageRow.created_at >= since)
            .distinct()
        )
        async with await get_session() as session:
            return set((await session.execute(stmt)).scalars().all())

    async def add_messages(self, conversation_id: str, messages: List[ModelMessage]) -> None:
        if not messages:
            return
        cid = str(conversation_id)
        clean = _sanitize(messages, keep_thinking=self._keep_thinking)
        async with await get_session() as session:
            seq = await self._next_seq(session, cid)
            for msg in clean:
                session.add(ChatMessageRow(
                    conversation_id=cid,
                    name=self._name,
                    seq=seq,
                    kind=msg.kind,
                    payload=_message_adapter.dump_python(msg, mode="json"),
                ))
                seq += 1
            await session.commit()

    async def replace_messages(self, conversation_id: str, messages: List[ModelMessage]) -> None:
        cid = str(conversation_id)
        clean = _sanitize(list(messages), keep_thinking=self._keep_thinking)
        async with await get_session() as session:
            if not clean:
                await session.execute(delete(ChatMessageRow).where(
                    ChatMessageRow.conversation_id == cid,
                    ChatMessageRow.name == self._name,
                ))
                await session.commit()
                return
            stmt = (
                select(ChatMessageRow)
                .where(
                    ChatMessageRow.conversation_id == cid,
                    ChatMessageRow.name == self._name,
                )
                .order_by(ChatMessageRow.seq.desc())
                .limit(len(clean))
            )
            tail_rows = list(reversed((await session.execute(stmt)).scalars().all()))
            if len(tail_rows) == len(clean):
                for row, msg in zip(tail_rows, clean, strict=True):
                    row.kind = msg.kind
                    row.payload = _message_adapter.dump_python(msg, mode="json")
            else:
                await session.execute(delete(ChatMessageRow).where(
                    ChatMessageRow.conversation_id == cid,
                    ChatMessageRow.name == self._name,
                ))
                for seq, msg in enumerate(clean):
                    session.add(ChatMessageRow(
                        conversation_id=cid,
                        name=self._name,
                        seq=seq,
                        kind=msg.kind,
                        payload=_message_adapter.dump_python(msg, mode="json"),
                    ))
            await session.commit()
