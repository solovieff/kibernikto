"""A peer bot's words travel as framed data with their sender, never as the user's own prompt."""

from __future__ import annotations

from collections.abc import Sequence

from aiogram.types import Message
from pydantic import TypeAdapter, ValidationError
from pydantic_ai.framing import register_tag, wrap
from pydantic_ai.messages import TextContent, UserContent
from pydantic_ai_harness._peer_message import PEER_MESSAGE_ORIGIN
from pydantic_ai_harness.peers import PeerMessage, PeerSender

# The tag the harness `Peers` capability registers: one frame means peer words everywhere.
register_tag('peer_message')

_PEER_MESSAGE = TypeAdapter(PeerMessage)


def peer_text(text: str, *, peer: PeerMessage, request_id: str | None = None,
              binaries: int = 0) -> TextContent:
    """Frame ``text`` for the model and keep ``peer`` as its provenance metadata."""
    metadata: dict[str, object] = {
        'origin': PEER_MESSAGE_ORIGIN,
        'message': _PEER_MESSAGE.dump_python(peer, mode='json'),
    }
    if request_id is not None or binaries:
        metadata['kibernikto'] = {'request_id': request_id, 'binaries': binaries}
    frame = wrap('peer_message', text, sender=peer.sender.handle, id=peer.id)
    return TextContent(content=frame, metadata=metadata)


def peer_message_of(message: Message, text: str, *, request_id: str | None = None,
                    binaries: int = 0) -> TextContent:
    """A bot's inbound ``message`` as peer data; ``request_id`` marks our own envelope protocol."""
    sender = message.from_user
    if sender is None:  # Provenance is meaningless without a sender; callers only pass bot messages.
        raise ValueError('peer provenance requires a message sender')
    handle = f'@{sender.username}' if sender.username else sender.full_name
    peer = PeerMessage(
        id=str(message.message_id),
        sender=PeerSender(id=str(sender.id), handle=handle),
        recipient=str(message.bot.id) if message.bot is not None else '',
        text=text,
        sent_at=message.date,
        reply_to=str(message.reply_to_message.message_id) if message.reply_to_message else None,
    )
    return peer_text(text, peer=peer, request_id=request_id, binaries=binaries)


def with_peer_provenance(parts: list[UserContent], message: Message, *, request_id: str | None = None,
                         binaries: int = 0) -> list[UserContent]:
    """Replace a bot message's text part in place; binaries and other parts stay untouched."""
    for index, part in enumerate(parts):
        if isinstance(part, str) and part.strip():
            parts[index] = peer_message_of(message, part, request_id=request_id, binaries=binaries)
            break
    return parts


def find_peer_text(parts: Sequence[UserContent]) -> TextContent | None:
    """The peer frame in ``parts``, wherever it sits among binaries."""
    for part in parts:
        if isinstance(part, TextContent) and isinstance(part.metadata, dict) \
                and part.metadata.get('origin') == PEER_MESSAGE_ORIGIN:
            return part
    return None


def read_peer(parts: Sequence[UserContent]) -> PeerMessage | None:
    """The validated ``PeerMessage`` a peer frame carries, or ``None`` for anything else."""
    frame = find_peer_text(parts)
    if frame is None or not isinstance(frame.metadata, dict):
        return None
    try:
        return _PEER_MESSAGE.validate_python(frame.metadata.get('message'))
    except ValidationError:
        return None


def peer_request_id(parts: Sequence[UserContent]) -> str | None:
    """Our envelope request id, when the peer frame was an atomic multimodal request."""
    frame = find_peer_text(parts)
    if frame is None or not isinstance(frame.metadata, dict):
        return None
    extra = frame.metadata.get('kibernikto')
    request_id = extra.get('request_id') if isinstance(extra, dict) else None
    return request_id if isinstance(request_id, str) else None
