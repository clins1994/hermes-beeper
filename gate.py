"""Intake gate: decide whether one Beeper message wakes the agent.

The agent posts from the owner's own account, so the owner's messages, the agent's replies and
friends' messages all arrive as ordinary ``message.upserted`` events. Layers, in order:

1. echo: a message ID the adapter sent (``pendingMessageID``) is never handled;
2. marker: an own message that starts with the reply marker is the agent's, not the owner's;
3. once: a message ID is handled at most once (upserts repeat for pending/sent/seen/edits);
4. cursor: a message at or before the chat's cursor is old (an upsert of a read or edited message);
5. type: reactions, notices and unknown types never wake the agent;
6. invoker and trigger: the chat rule decides who may invoke it and whether a prefix is required;
7. breaker: a chat that hit the reply ceiling is paused.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum

from .config import ChatRule, RateLimits
from .events import MEDIA_TYPES, TEXT_TYPE, BeeperMessage, sort_key_after

_IMAGE_MARKER = re.compile(r"!\[[^\]]*\]\((mxc://[^)\s]+)\)")  # a custom emoji reply marker
_IMG_SRC = re.compile(r"""\ssrc=["']([^"']*)["']""")  # the src of an echoed <img> tag


class Drop(Enum):
    ECHO = "echo"
    MARKER = "marker"
    DUPLICATE = "duplicate"
    OLD = "old"
    TYPE = "type"
    INVOKER = "invoker"
    NO_TRIGGER = "no_trigger"
    EMPTY = "empty"
    BREAKER = "breaker"


@dataclass(frozen=True)
class Admit:
    """``text`` is what the sender wrote, trigger stripped (a media message's caption, "" for none).
    ``placeholder`` (``[attachment: image]``) marks a media message; the adapter shows it to the agent
    when it does not pass the file itself."""

    text: str
    placeholder: str = ""

    def with_placeholder(self) -> str:
        return f"{self.placeholder} {self.text}".strip()


class BoundedIdSet:
    """Insertion-ordered set capped at ``cap`` entries (oldest evicted)."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self._ids: OrderedDict[str, None] = OrderedDict()

    def add(self, item: str) -> None:
        self._ids[item] = None
        self._ids.move_to_end(item)
        while len(self._ids) > self._cap:
            self._ids.popitem(last=False)

    def __contains__(self, item: object) -> bool:
        return item in self._ids


def strip_trigger(text: str, trigger: str) -> str | None:
    """Text after ``trigger`` when the message starts with it as a whole word (case-insensitive), else None."""
    stripped = text.lstrip()
    if not stripped[: len(trigger)].lower() == trigger.lower():
        return None
    rest = stripped[len(trigger):]
    if rest and rest[0].isalnum():
        return None  # "!agentx" is not "!agent"
    return rest.lstrip(" \t,:;-").strip()


def _content(msg: BeeperMessage) -> tuple[str, str] | None:
    """(text or caption, media placeholder); None for types that never wake the agent. The trigger is
    matched against the caption, so a photo captioned ``!agent ...`` works in prefix mode."""
    if msg.type == TEXT_TYPE:
        return msg.text, ""
    if msg.type in MEDIA_TYPES:
        return msg.text, f"[attachment: {msg.type.lower()}]"
    return None


class ReplyBreaker:
    """Per-chat ceiling on agent replies in a sliding window (loop circuit breaker)."""

    def __init__(self, limits: RateLimits, clock: Callable[[], float] = time.monotonic) -> None:
        self._limit = limits.breaker_replies
        self._window = limits.breaker_window_seconds
        self._clock = clock
        self._sent: dict[str, deque[float]] = {}

    def _recent(self, chat_id: str) -> deque[float]:
        stamps = self._sent.setdefault(chat_id, deque())
        cutoff = self._clock() - self._window
        while stamps and stamps[0] <= cutoff:
            stamps.popleft()
        return stamps

    def tripped(self, chat_id: str) -> bool:
        return len(self._recent(chat_id)) >= self._limit

    def record(self, chat_id: str) -> None:
        self._recent(chat_id).append(self._clock())


class IntakeGate:
    """Stateful gate: sent IDs, handled IDs and per-chat cursors. One per adapter."""

    def _has_marker(self, text: str) -> bool:
        """The marker as sent or, for a custom emoji marker (``![name](mxc://...)``), its image as echoed in HTML."""
        marker = self.reply_marker.strip()
        if text.startswith(marker):
            return True
        image = _IMAGE_MARKER.match(marker)
        if not image or not text.lstrip().lower().startswith("<img"):
            return False
        src = _IMG_SRC.search(text.split(">", 1)[0])
        return bool(src) and src.group(1) == image.group(1)

    def __init__(self, *, reply_marker: str, breaker: ReplyBreaker, cursors: dict[str, str] | None = None) -> None:
        self.reply_marker = reply_marker
        self.breaker = breaker
        self.sent_ids = BoundedIdSet(2048)
        self.handled_ids = BoundedIdSet(8192)
        self.sent_files = BoundedIdSet(256)
        self.cursors: dict[str, str] = dict(cursors or {})

    def note_sent(self, message_id: str) -> None:
        if message_id:
            self.sent_ids.add(message_id)

    def note_sent_file(self, file_name: str, file_size: int) -> None:
        """Remember a photo the agent sent. Its echo can come back as a new message, without the caption
        (LINE splits a photo and its text into two messages), so the ID and the marker both miss it."""
        self.sent_files.add(f"{file_name}:{file_size}")

    def advance(self, msg: BeeperMessage) -> bool:
        """Move the chat cursor past ``msg``; False when ``msg`` is not newer than the cursor."""
        if not msg.sort_key:
            return True
        if not sort_key_after(msg.sort_key, self.cursors.get(msg.chat_id)):
            return False
        self.cursors[msg.chat_id] = msg.sort_key
        return True

    def _loop_drop(self, msg: BeeperMessage) -> Drop | None:
        if msg.id in self.sent_ids:
            return Drop.ECHO
        if msg.is_sender and self._has_marker(msg.text):
            return Drop.MARKER
        if msg.is_sender and any(a.fingerprint in self.sent_files for a in msg.attachments if a.fingerprint):
            return Drop.ECHO
        if msg.id in self.handled_ids:
            return Drop.DUPLICATE
        if not self.advance(msg):
            return Drop.OLD
        return None

    def evaluate(self, msg: BeeperMessage, rule: ChatRule) -> Admit | Drop:
        if (loop := self._loop_drop(msg)) is not None:
            return loop
        self.handled_ids.add(msg.id)
        if (content := _content(msg)) is None:
            return Drop.TYPE
        caption, placeholder = content
        if not rule.allows_sender(sender_id=msg.sender_id, is_self=msg.is_sender):
            return Drop.INVOKER
        text = strip_trigger(caption, rule.trigger)
        if text is None:
            if rule.mode != "always":
                return Drop.NO_TRIGGER
            text = caption.strip()
        if not text and not placeholder:
            return Drop.EMPTY
        if self.breaker.tripped(msg.chat_id):
            return Drop.BREAKER
        return Admit(text=text, placeholder=placeholder)
