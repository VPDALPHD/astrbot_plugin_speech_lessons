"""Build permission-filtered journal material from a stable SQLite snapshot."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from .clock import journal_day, sql_time


@dataclass
class Batch:
    day: str
    text: str = ""
    evidence: list[tuple[str, float]] = field(default_factory=list)


def extract(content) -> str:
    """Extract text and explicit media descriptions without copying file data."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        return " ".join(filter(None, map(extract, content)))
    if not isinstance(content, dict):
        return ""
    kind = str(content.get("type", "")).lower()
    if kind in {"think", "tool_call", "tool_result", "reasoning", "reply", "at"}:
        return ""
    if kind in {"image", "image_url", "video", "video_url"}:
        label = "图片" if kind.startswith("image") else "视频"
        data = content.get("data")
        for source in (content, data):
            if isinstance(source, dict):
                for key in ("description", "caption", "alt", "summary"):
                    value = source.get(key)
                    if isinstance(value, str) and value.strip():
                        return f"［{label}：{value.strip()[:500]}］"
        return f"［{label}］"
    for key in ("text", "data", "message", "content"):
        text = extract(content.get(key))
        if text:
            return text
    return ""


def history(path: Path, start: datetime, end: datetime, last_id: int | None, allowed):
    """Read new time ranges and rows inserted late with a higher SQLite ID.

    Args:
        path: Host message database.
        start: Inclusive UTC or zoned time boundary.
        end: Exclusive snapshot time.
        last_id: Previous high-water ID, absent on initial and manual reads.
        allowed: Conversation authorization predicate.

    Returns:
        Ordered messages and the last observed ID in this snapshot.
    """
    lower, upper = sql_time(start), sql_time(end)
    messages = []
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        columns = {
            r[1] for r in db.execute("PRAGMA table_info(platform_message_history)")
        }
        if not columns:
            # Legacy snapshots provide only conversation-level timestamps.
            rows = db.execute(
                "SELECT updated_at,user_id,content FROM conversations "
                "WHERE updated_at>=? AND updated_at<? ORDER BY updated_at,rowid",
                (lower, upper),
            )
            for stamp, origin, content in rows:
                if not allowed(origin):
                    continue
                payload = json.loads(content or "[]")
                for item in payload if isinstance(payload, list) else []:
                    if isinstance(item, dict) and item.get("role") in (
                        "user",
                        "assistant",
                    ):
                        text = extract(item.get("content"))
                        if text:
                            messages.append((stamp, origin, item["role"], text, True))
            return messages, None

        highest = db.execute(
            "SELECT COALESCE(MAX(rowid),0) FROM platform_message_history"
        ).fetchone()[0]
        active = "AND is_active=1" if "is_active" in columns else ""
        rows = db.execute(
            "SELECT created_at,user_id,sender_id,content FROM platform_message_history "
            "WHERE created_at<? AND (created_at>=? OR rowid>?) "
            f"{active} ORDER BY created_at,rowid",
            (upper, lower, last_id),
        )
        for stamp, origin, sender, content in rows:
            if not allowed(origin):
                continue
            try:
                payload = json.loads(content)
            except (ValueError, TypeError):
                payload = content
            if isinstance(payload, dict) and payload.get("type") in (
                "bot",
                "assistant",
            ):
                sender = "bot"
            text = extract(payload)
            if text:
                messages.append((stamp, origin, sender, text, False))
    return messages, highest


def batches(messages, zone, cut, limit):
    """Pack messages by journal date with anonymous session and speaker boundaries.

    Args:
        messages: Chronological rows from history().
        zone: AstrBot display timezone.
        cut: Local hour that starts a journal day.
        limit: Maximum number of characters in a block.

    Returns:
        Review batches with original human excerpts for checking evidence.
    """
    groups = {}
    sessions = {}
    speakers = {}
    for stamp, origin, sender, text, legacy in messages:
        at = datetime.fromisoformat(stamp)
        if at.tzinfo is None:
            at = at.replace(tzinfo=UTC)
        at = at.astimezone(zone)
        day = journal_day(at, cut)
        session = sessions.setdefault(origin, len(sessions) + 1)
        if str(sender).lower() in {"bot", "assistant"}:
            speaker = "她"
        else:
            number = speakers.setdefault((origin, sender), len(speakers) + 1)
            speaker = f"发言者{number}"
        kind = "群聊" if ":GroupMessage:" in str(origin) else "私聊"
        groups.setdefault((day, session, kind), []).append((at, speaker, text, legacy))

    result = []
    for (day, session, kind), lines in groups.items():
        previous = None
        heading_at = None
        for at, speaker, text, legacy in lines:
            gap = int((at.timestamp() - previous.timestamp()) / 60) if previous else 0
            heading = f"【{kind}{session} · {at:%Y-%m-%d %H:%M}】"
            if legacy:
                heading = f"【{kind}{session} · 会话快照，单条时间未知】"
            elif gap >= 15:
                heading += f"（距本会话上一条 {gap} 分钟）"
            prefix = f"[{speaker}] "
            while text:
                block = result[-1] if result and result[-1].day == day else None
                refresh = (
                    heading_at is None
                    or at.timestamp() - heading_at.timestamp() >= 1800
                    or at.date() != heading_at.date()
                )
                label = heading + "\n" if refresh or gap >= 15 else ""
                if (
                    block is None
                    or len(block.text) + len(label) + len(prefix) + len(text) + 1
                    > limit
                ):
                    block = Batch(day)
                    result.append(block)
                    label = heading + "\n"
                if label:
                    heading_at = at
                size = limit - len(block.text) - len(label) - len(prefix) - 1
                piece, text = text[:size], text[size:]
                block.text += label + prefix + piece + "\n"
                if (
                    speaker != "她"
                    and not legacy
                    and piece not in ("［图片］", "［视频］")
                ):
                    block.evidence.append((piece, at.timestamp()))
                previous = at
    return result
