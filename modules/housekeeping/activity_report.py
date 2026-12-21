"""Read-only Discord message activity reporting for admin writing aids."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import discord

from modules.common.embeds import get_embed_colour

log = logging.getLogger(__name__)

ProgressCallback = Callable[["ScanProgress"], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ActivityEntry:
    member_id: int
    display_name: str
    username: str
    messages: int


@dataclass(frozen=True, slots=True)
class ScanProgress:
    scanned_sources: int
    total_sources: int
    counted_messages: int


@dataclass(frozen=True, slots=True)
class ActivityScanResult:
    start: datetime
    end: datetime
    entries: tuple[ActivityEntry, ...]
    total_messages: int
    source_count: int
    text_channel_count: int
    thread_count: int
    former_member_messages: int
    skipped_sources: tuple[str, ...]


def _source_label(source: object) -> str:
    name = str(getattr(source, "name", None) or "unknown")
    parent = getattr(source, "parent", None)
    parent_name = str(getattr(parent, "name", None) or "").strip()
    if parent_name:
        return f"#{parent_name} › {name}"
    return f"#{name}"


def _can_read(source: object, guild: discord.Guild) -> bool:
    guild_member = getattr(guild, "me", None)
    permissions_for = getattr(source, "permissions_for", None)
    if guild_member is None or not callable(permissions_for):
        return False
    permissions = permissions_for(guild_member)
    return bool(
        getattr(permissions, "view_channel", False)
        and getattr(permissions, "read_message_history", False)
    )


def _is_public_thread(thread: object) -> bool:
    is_private = getattr(thread, "is_private", None)
    return not callable(is_private) or not bool(is_private())


def _message_counts(message: object) -> bool:
    author = getattr(message, "author", None)
    if author is None or bool(getattr(author, "bot", False)):
        return False
    if getattr(message, "webhook_id", None) is not None:
        return False
    message_type = getattr(message, "type", discord.MessageType.default)
    return message_type in (discord.MessageType.default, discord.MessageType.reply)


async def _discover_public_sources(
    guild: discord.Guild,
    *,
    start: datetime,
    end: datetime,
) -> tuple[list[object], int, int, list[str]]:
    sources: list[object] = []
    skipped: list[str] = []
    seen_ids: set[int] = set()
    text_channel_count = 0
    thread_count = 0

    text_channels = list(getattr(guild, "text_channels", ()) or ())
    forums = list(getattr(guild, "forums", ()) or ())

    for channel in text_channels:
        if not _can_read(channel, guild):
            skipped.append(f"{_source_label(channel)} (no history access)")
            continue
        channel_id = int(getattr(channel, "id", 0) or 0)
        if channel_id and channel_id not in seen_ids:
            seen_ids.add(channel_id)
            sources.append(channel)
            text_channel_count += 1

    for forum in forums:
        if not _can_read(forum, guild):
            skipped.append(f"{_source_label(forum)} (no history access)")

    for thread in list(getattr(guild, "threads", ()) or ()):
        if not _is_public_thread(thread):
            continue
        if not _can_read(thread, guild):
            skipped.append(f"{_source_label(thread)} (no history access)")
            continue
        thread_id = int(getattr(thread, "id", 0) or 0)
        if thread_id and thread_id not in seen_ids:
            seen_ids.add(thread_id)
            sources.append(thread)
            thread_count += 1

    for parent in [*text_channels, *forums]:
        if not _can_read(parent, guild):
            continue
        archived_threads = getattr(parent, "archived_threads", None)
        if not callable(archived_threads):
            continue
        try:
            if parent in forums:
                archived_thread_iterator = archived_threads(
                    limit=None,
                    before=end,
                )
            else:
                archived_thread_iterator = archived_threads(
                    private=False,
                    limit=None,
                    before=end,
                )
            async for thread in archived_thread_iterator:
                archive_timestamp = getattr(thread, "archive_timestamp", None)
                if archive_timestamp is not None and archive_timestamp < start:
                    break
                if not _is_public_thread(thread):
                    continue
                if not _can_read(thread, guild):
                    skipped.append(f"{_source_label(thread)} (no history access)")
                    continue
                thread_id = int(getattr(thread, "id", 0) or 0)
                if not thread_id or thread_id in seen_ids:
                    continue
                seen_ids.add(thread_id)
                sources.append(thread)
                thread_count += 1
        except (discord.Forbidden, discord.HTTPException) as exc:
            skipped.append(
                f"{_source_label(parent)} archived threads ({type(exc).__name__})"
            )
            log.warning(
                "activity report archived thread discovery failed",
                extra={
                    "source": _source_label(parent),
                    "reason": type(exc).__name__,
                },
            )

    return sources, text_channel_count, thread_count, skipped


async def scan_guild_activity(
    guild: discord.Guild,
    *,
    start: datetime,
    end: datetime,
    progress: ProgressCallback | None = None,
) -> ActivityScanResult:
    """Count human-authored messages in readable public guild history."""

    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("activity scan boundaries must be timezone-aware")
    if start >= end:
        raise ValueError("activity scan start must be before end")

    sources, text_channel_count, thread_count, skipped = (
        await _discover_public_sources(guild, start=start, end=end)
    )
    counts: Counter[int] = Counter()
    fallback_names: dict[int, tuple[str, str]] = {}
    scanned_sources = 0

    for source in sources:
        try:
            async for message in source.history(
                limit=None,
                after=start,
                before=end,
                oldest_first=True,
            ):
                if not _message_counts(message):
                    continue
                author = message.author
                author_id = int(getattr(author, "id", 0) or 0)
                if not author_id:
                    continue
                counts[author_id] += 1
                fallback_names[author_id] = (
                    str(
                        getattr(author, "display_name", None)
                        or getattr(author, "name", "unknown")
                    ),
                    str(getattr(author, "name", None) or "unknown"),
                )
        except (discord.Forbidden, discord.HTTPException) as exc:
            skipped.append(f"{_source_label(source)} ({type(exc).__name__})")
            log.warning(
                "activity report history scan failed",
                extra={
                    "source": _source_label(source),
                    "reason": type(exc).__name__,
                },
            )
        finally:
            scanned_sources += 1
            if progress is not None:
                await progress(
                    ScanProgress(
                        scanned_sources=scanned_sources,
                        total_sources=len(sources),
                        counted_messages=sum(counts.values()),
                    )
                )

    entries: list[ActivityEntry] = []
    former_member_messages = 0
    for member_id, message_count in counts.items():
        member = guild.get_member(member_id)
        if member is None:
            former_member_messages += message_count
            continue
        fallback_display, fallback_username = fallback_names[member_id]
        entries.append(
            ActivityEntry(
                member_id=member_id,
                display_name=str(
                    getattr(member, "display_name", None) or fallback_display
                ),
                username=str(getattr(member, "name", None) or fallback_username),
                messages=message_count,
            )
        )

    entries.sort(key=lambda entry: (-entry.messages, entry.display_name.casefold()))
    return ActivityScanResult(
        start=start,
        end=end,
        entries=tuple(entries),
        total_messages=sum(entry.messages for entry in entries),
        source_count=len(sources),
        text_channel_count=text_channel_count,
        thread_count=thread_count,
        former_member_messages=former_member_messages,
        skipped_sources=tuple(dict.fromkeys(skipped)),
    )


def _entry_labels(entries: Sequence[ActivityEntry]) -> dict[int, str]:
    duplicate_names = Counter(entry.display_name.casefold() for entry in entries)
    labels: dict[int, str] = {}
    for entry in entries:
        label = entry.display_name
        if duplicate_names[entry.display_name.casefold()] > 1:
            label = f"{label} ({entry.username})"
        labels[entry.member_id] = discord.utils.escape_markdown(label)
    return labels


def _skipped_summary(skipped_sources: Sequence[str]) -> str:
    if not skipped_sources:
        return "None"
    visible = [discord.utils.escape_markdown(item) for item in skipped_sources[:8]]
    lines = [f"• {item}" for item in visible]
    remaining = len(skipped_sources) - len(visible)
    if remaining:
        lines.append(f"• …and {remaining} more")
    return "\n".join(lines)


def build_activity_embeds(
    result: ActivityScanResult,
    *,
    limit: int = 25,
) -> list[discord.Embed]:
    """Render a paginated, non-pinging admin activity report."""

    requested = max(1, min(int(limit), 50))
    entries = list(result.entries[:requested])
    labels = _entry_labels(entries)
    page_size = 20
    pages = [
        entries[index : index + page_size]
        for index in range(0, len(entries), page_size)
    ]
    if not pages:
        pages = [[]]

    embeds: list[discord.Embed] = []
    for page_index, page_entries in enumerate(pages, start=1):
        start_rank = (page_index - 1) * page_size + 1
        lines = [
            f"**{rank}. {labels[entry.member_id]}** — {entry.messages:,} messages"
            for rank, entry in enumerate(page_entries, start=start_rank)
        ]
        if not lines:
            lines = ["No current members had countable messages in this period."]

        embed = discord.Embed(
            title="2026 Member Activity",
            description="\n".join(lines),
            colour=get_embed_colour("admin"),
        )
        embed.add_field(
            name="Coverage",
            value=(
                f"{result.total_messages:,} messages from "
                f"{len(result.entries):,} current members\n"
                f"{result.text_channel_count:,} text channels and "
                f"{result.thread_count:,} public threads"
            ),
            inline=False,
        )
        if page_index == len(pages):
            embed.add_field(
                name=f"Skipped sources ({len(result.skipped_sources):,})",
                value=_skipped_summary(result.skipped_sources),
                inline=False,
            )
            if result.former_member_messages:
                embed.add_field(
                    name="Former members",
                    value=(
                        f"{result.former_member_messages:,} messages were excluded "
                        "because "
                        "their authors are no longer in the server."
                    ),
                    inline=False,
                )
        embed.set_footer(
            text=(
                f"Writing aid only • Message activity, not voice activity • "
                f"Page {page_index}/{len(pages)}"
            )
        )
        embeds.append(embed)

    return embeds


__all__ = [
    "ActivityEntry",
    "ActivityScanResult",
    "ScanProgress",
    "build_activity_embeds",
    "scan_guild_activity",
]
