import dataclasses
import logging
from collections import defaultdict
from datetime import datetime, UTC
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Protocol, runtime_checkable

import logfire
from pydantic import TypeAdapter
from pydantic_ai.messages import FilePart, ModelMessage, ModelRequest, ModelResponse, ThinkingPart

if TYPE_CHECKING:  # Annotation-only: a runtime import closes storage.models -> core.config -> agent -> storage.base.
    from kibernikto.storage.models import ConversationInfo

logger = logging.getLogger(__name__)

CHAT_DATA_RECORD = "chat_data"  # Record name shared by the writer (LoggedChatData) and the Logfire reader.

_DEFAULT_HISTORY_SIZE = 13

# Single canonical adapter for ModelMessage persistence — shared by all backends
# so serialized payloads are byte-compatible across file/sql stores.
_model_message_adapter: TypeAdapter = TypeAdapter(list[ModelMessage])


def serialize_messages(messages: List[ModelMessage]) -> list[dict]:
    """Serialize messages to a JSON-compatible list of dicts (canonical storage form)."""
    return _model_message_adapter.dump_python(messages, mode="json")


def deserialize_messages(raw) -> List[ModelMessage]:
    """Validate messages from a JSON-compatible payload (canonical storage form)."""
    return _model_message_adapter.validate_python(raw)


def _is_memory_snapshot(metadata: object) -> bool:
    """True for the harness memory marker: a dict with ``origin`` (>=0.6x) or a legacy ``origin:scope`` string."""
    origin = metadata.get("origin") if isinstance(metadata, dict) else metadata
    return isinstance(origin, str) and origin.startswith("pydantic-ai-harness.memory")


def _sanitize(messages: List[ModelMessage], *, keep_thinking: bool = False) -> List[ModelMessage]:
    """Drop instructions, binaries and reasoning so persisted history stays small.

    * ``ModelRequest.instructions`` — re-resolved every turn by
      ``pydantic_ai`` (``_agent_graph._prepare_request`` → ``_get_instructions``).
      The provider never reads historical ``instructions`` —
      ``models/__init__.py:_get_instruction_parts`` prefers
      ``model_request_parameters.instruction_parts`` and only falls back to
      ``message.instructions`` for bare ``model.request()`` callers.
      Persisting them just bloats JSON and burns tokens on replay.
      The only code that actually rehydrates them is the ``suspended``-turn
      resume path (Anthropic ``pause_turn`` / OpenAI background), which our
      Telegram bot never hits (it always sends a fresh prompt → ``UserError``
      on a suspended tail instead).
    * ``FilePart`` — bytes live in the media store, not history.
    * ``ThinkingPart`` — replayed to the provider on every turn; keep only
      when ``keep_thinking`` is set (signature is always dropped).
    """
    cleaned: List[ModelMessage] = []
    for msg in messages:
        if isinstance(msg, ModelRequest):
            parts = []
            for part in msg.parts:
                # Strip injected memory notebook snapshot from stored history
                content = getattr(part, "content", None)
                if isinstance(content, list):
                    filtered_subparts = [
                        sub for sub in content
                        if not _is_memory_snapshot(getattr(sub, "metadata", None))
                    ]
                    if len(filtered_subparts) != len(content):
                        if not filtered_subparts:
                            continue
                        part = dataclasses.replace(part, content=filtered_subparts)
                elif _is_memory_snapshot(getattr(part, "metadata", None)):
                    continue
                parts.append(part)
            if msg.instructions is not None or len(parts) != len(msg.parts):
                msg = dataclasses.replace(msg, instructions=None, parts=parts)
        if isinstance(msg, ModelResponse):
            parts = []
            for part in msg.parts:
                if isinstance(part, FilePart):
                    continue  # bytes live in the media store, not history
                if isinstance(part, ThinkingPart):
                    if not keep_thinking:
                        continue  # reasoning is replayed — don't store it
                    if part.signature:
                        part = dataclasses.replace(part, signature=None)
                parts.append(part)
            if len(parts) != len(msg.parts):
                msg = dataclasses.replace(msg, parts=parts)
        cleaned.append(msg)
    return cleaned


def _window(messages: List[ModelMessage], history_size: int) -> List[ModelMessage]:
    """Slice last ``history_size`` messages, aligned to a ``request`` boundary."""
    if not messages:
        return []
    start_index = max(0, len(messages) - history_size)
    while start_index > 0 and messages[start_index].kind != "request":
        start_index -= 1
    while start_index < len(messages) and messages[start_index].kind != "request":
        start_index += 1
    return messages[start_index:]


@runtime_checkable
class HistoryStorage(Protocol):
    """Any per-conversation history backend — in-memory, file, postgres, etc."""

    async def get_conversation(self, conversation_id: str) -> List[ModelMessage]: ...

    async def get_full_conversation(self, conversation_id: str, limit: int = 5000) -> List[ModelMessage]: ...

    async def get_active_conversations(self, since: datetime) -> set[str]: ...

    async def add_messages(self, conversation_id: str, messages: List[ModelMessage]) -> None: ...

    async def replace_messages(self, conversation_id: str, messages: List[ModelMessage]) -> None: ...


@runtime_checkable
class MediaStore(Protocol):
    """Any media backend — local filestore, S3, etc.

    ``media_ref`` is backend-agnostic: ``{conversation_id}/{file}``. Implementations
    resolve it to a local path (file) or an object key (s3) internally.

    The interface is async-only: local-file backends use ``asyncio.to_thread``,
    remote backends (S3) are naturally async. No sync convenience methods —
    they create a false sense of compatibility across backends.
    """

    async def save(self, conversation_id: str, data: bytes, ext: str = "bin", name: str | None = None) -> str: ...

    async def read(self, media_ref: str) -> bytes: ...

    async def exists(self, media_ref: str) -> bool: ...

    def tmp_path(self, name: str) -> Path: ...

    @staticmethod
    def cleanup_tmp(path: Path) -> None: ...


@runtime_checkable
class ChatDataStore(Protocol):
    """Any per-conversation data backend (credits) — file, postgres, etc."""

    async def load(self, conversation_id: str) -> ConversationInfo: ...

    async def save(self, conversation_id: str, info: ConversationInfo) -> None: ...


def emit_chat_data(conversation_id: str, info: ConversationInfo) -> None:
    """Write one ``chat_data`` Logfire record (the snapshot ``LogfireChatDataStorage`` reads back)."""
    logfire.info(
        CHAT_DATA_RECORD, conversation_id=str(conversation_id), credits=info.credits, response_mode=info.response_mode
    )


class LoggedChatData:
    """``ChatDataStore`` decorator: every save, and the first load per chat, emits a ``chat_data`` record."""

    def __init__(self, inner: ChatDataStore, *, snapshot_on_load: bool = True) -> None:
        self._inner = inner
        self._snapshot_on_load = snapshot_on_load  # Off for a backend whose load may return an unsaved fallback.
        self._seen: set[str] = set()

    async def load(self, conversation_id: str) -> ConversationInfo:
        info = await self._inner.load(conversation_id)
        cid = str(conversation_id)
        if self._snapshot_on_load and cid not in self._seen:
            self._seen.add(cid)
            emit_chat_data(cid, info)  # Covers defaults the backend created inside load and pre-existing chats.
        return info

    async def save(self, conversation_id: str, info: ConversationInfo) -> None:
        await self._inner.save(conversation_id, info)
        self._seen.add(str(conversation_id))
        emit_chat_data(conversation_id, info)


class MemoryHistoryStorage:
    """In-memory per-conversation store (lost on restart). One impl of ``HistoryStorage``."""

    def __init__(
        self, history_size: int = _DEFAULT_HISTORY_SIZE, *, keep_thinking: bool = False
    ) -> None:
        self._storage: Dict[str, List[ModelMessage]] = defaultdict(list)
        self._last_activity: Dict[str, datetime] = {}
        self._history_size = history_size
        self._keep_thinking = keep_thinking

    async def get_conversation(self, conversation_id: str) -> List[ModelMessage]:
        return _window(self._storage[str(conversation_id)], self._history_size)

    async def get_full_conversation(self, conversation_id: str, limit: int = 5000) -> List[ModelMessage]:
        return self._storage[str(conversation_id)][-limit:]

    async def get_active_conversations(self, since: datetime) -> set[str]:
        return {cid for cid, activity in self._last_activity.items() if activity >= since}

    async def add_messages(self, conversation_id: str, messages: List[ModelMessage]) -> None:
        if not messages:
            return
        cid = str(conversation_id)
        self._storage[cid].extend(messages)
        self._storage[cid] = _sanitize(self._storage[cid], keep_thinking=self._keep_thinking)
        self._last_activity[cid] = datetime.now(UTC)

    async def replace_messages(self, conversation_id: str, messages: List[ModelMessage]) -> None:
        cid = str(conversation_id)
        clean = _sanitize(list(messages), keep_thinking=self._keep_thinking)
        if not clean:
            self._storage[cid] = []
            return
        stored = self._storage[cid]
        if len(clean) >= len(stored):
            self._storage[cid] = clean
        else:
            stored[-len(clean):] = clean
