import asyncio
import datetime as dt
from types import SimpleNamespace

import discord

from modules.housekeeping import activity_report


class FakeMember:
    def __init__(self, member_id: int, display_name: str, username: str) -> None:
        self.id = member_id
        self.display_name = display_name
        self.name = username


class FakeAuthor(FakeMember):
    def __init__(
        self,
        member_id: int,
        display_name: str,
        username: str,
        *,
        bot: bool = False,
    ) -> None:
        super().__init__(member_id, display_name, username)
        self.bot = bot


class FakeMessage:
    def __init__(
        self,
        author: FakeAuthor,
        created_at: dt.datetime,
        *,
        message_type: discord.MessageType = discord.MessageType.default,
        webhook_id: int | None = None,
    ) -> None:
        self.author = author
        self.created_at = created_at
        self.type = message_type
        self.webhook_id = webhook_id


class FakeSource:
    def __init__(
        self,
        source_id: int,
        name: str,
        messages: list[FakeMessage],
        *,
        readable: bool = True,
        parent=None,
    ) -> None:
        self.id = source_id
        self.name = name
        self.parent = parent
        self.messages = messages
        self.readable = readable

    def permissions_for(self, _member):
        return SimpleNamespace(
            view_channel=self.readable,
            read_message_history=self.readable,
        )

    async def history(self, *, limit, after, before, oldest_first):
        assert limit is None
        assert oldest_first is True
        for message in sorted(self.messages, key=lambda item: item.created_at):
            if after < message.created_at < before:
                yield message


class FakeThread(FakeSource):
    def __init__(
        self,
        source_id: int,
        name: str,
        messages: list[FakeMessage],
        *,
        private: bool = False,
        archive_timestamp: dt.datetime | None = None,
        parent=None,
    ) -> None:
        super().__init__(source_id, name, messages, parent=parent)
        self.private = private
        self.archive_timestamp = archive_timestamp

    def is_private(self) -> bool:
        return self.private


class FakeParent(FakeSource):
    def __init__(
        self,
        source_id: int,
        name: str,
        messages: list[FakeMessage] | None = None,
        *,
        readable: bool = True,
    ) -> None:
        super().__init__(source_id, name, messages or [], readable=readable)
        self.archived: list[FakeThread] = []

    async def archived_threads(self, *, private, limit, before):
        assert private is False
        assert limit is None
        ordered = sorted(
            self.archived,
            key=lambda thread: thread.archive_timestamp or before,
            reverse=True,
        )
        for thread in ordered:
            if thread.archive_timestamp is None or thread.archive_timestamp < before:
                yield thread


class FakeForum(FakeParent):
    async def archived_threads(self, *, limit, before):
        assert limit is None
        ordered = sorted(
            self.archived,
            key=lambda thread: thread.archive_timestamp or before,
            reverse=True,
        )
        for thread in ordered:
            if thread.archive_timestamp is None or thread.archive_timestamp < before:
                yield thread


class FakeGuild:
    def __init__(
        self,
        *,
        text_channels: list[FakeParent],
        forums: list[FakeParent],
        threads: list[FakeThread],
        members: list[FakeMember],
    ) -> None:
        self.me = object()
        self.text_channels = text_channels
        self.forums = forums
        self.threads = threads
        self._members = {member.id: member for member in members}

    def get_member(self, member_id: int):
        return self._members.get(member_id)


def test_scan_counts_current_humans_across_public_history():
    async def _run() -> None:
        start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
        end = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
        message_time = dt.datetime(2026, 6, 1, tzinfo=dt.timezone.utc)
        alice = FakeAuthor(1, "Alice", "alice")
        bob = FakeAuthor(2, "Bob", "bob")
        bot = FakeAuthor(99, "Bot", "bot", bot=True)
        former = FakeAuthor(3, "Former", "former")

        general = FakeParent(
            10,
            "general",
            [
                FakeMessage(alice, message_time),
                FakeMessage(alice, message_time),
                FakeMessage(bot, message_time),
                FakeMessage(bob, message_time, webhook_id=123),
                FakeMessage(
                    bob,
                    message_time,
                    message_type=discord.MessageType.thread_starter_message,
                ),
                FakeMessage(former, message_time),
            ],
        )
        locked = FakeParent(11, "staff-logs", readable=False)
        active = FakeThread(
            20,
            "active-topic",
            [FakeMessage(alice, message_time)],
            parent=general,
        )
        private = FakeThread(
            21,
            "private-ticket",
            [FakeMessage(alice, message_time)],
            private=True,
            parent=general,
        )
        forum = FakeForum(30, "guides")
        archived = FakeThread(
            31,
            "archived-topic",
            [FakeMessage(bob, message_time), FakeMessage(bob, message_time)],
            archive_timestamp=dt.datetime(2026, 7, 1, tzinfo=dt.timezone.utc),
            parent=forum,
        )
        too_old = FakeThread(
            32,
            "old-topic",
            [FakeMessage(alice, message_time)],
            archive_timestamp=dt.datetime(2025, 12, 1, tzinfo=dt.timezone.utc),
            parent=forum,
        )
        forum.archived = [archived, too_old]
        guild = FakeGuild(
            text_channels=[general, locked],
            forums=[forum],
            threads=[active, private],
            members=[alice, bob],
        )
        progress: list[activity_report.ScanProgress] = []

        async def record_progress(item: activity_report.ScanProgress) -> None:
            progress.append(item)

        result = await activity_report.scan_guild_activity(
            guild,
            start=start,
            end=end,
            progress=record_progress,
        )

        assert [(entry.display_name, entry.messages) for entry in result.entries] == [
            ("Alice", 3),
            ("Bob", 2),
        ]
        assert result.total_messages == 5
        assert result.former_member_messages == 1
        assert result.text_channel_count == 1
        assert result.thread_count == 2
        assert result.source_count == 3
        assert result.skipped_sources == ("#staff-logs (no history access)",)
        assert progress[-1] == activity_report.ScanProgress(3, 3, 6)

    asyncio.run(_run())


def test_build_activity_embeds_paginates_and_disambiguates_names():
    start = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    end = dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc)
    entries = [
        activity_report.ActivityEntry(
            member_id=index,
            display_name="Same Name" if index in (1, 2) else f"Member {index}",
            username=f"user{index}",
            messages=100 - index,
        )
        for index in range(1, 26)
    ]
    result = activity_report.ActivityScanResult(
        start=start,
        end=end,
        entries=tuple(entries),
        total_messages=sum(entry.messages for entry in entries),
        source_count=10,
        text_channel_count=6,
        thread_count=4,
        former_member_messages=3,
        skipped_sources=("#locked (no history access)",),
    )

    embeds = activity_report.build_activity_embeds(result, limit=25)

    assert len(embeds) == 2
    assert "Same Name (user1)" in embeds[0].description
    assert "Same Name (user2)" in embeds[0].description
    assert "**21." in embeds[1].description
    assert "Message activity, not voice activity" in embeds[1].footer.text
    assert all("<@" not in (embed.description or "") for embed in embeds)
