import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from cogs.app_admin import AppAdmin
from modules.common import runtime as runtime_helpers
from modules.housekeeping import activity_report


def test_activity_2026_command_runs_scan_and_replaces_status(monkeypatch):
    async def _run() -> None:
        cog = AppAdmin(object())
        guild = SimpleNamespace(name="C1C Cluster")
        status = SimpleNamespace(edit=AsyncMock())
        ctx = SimpleNamespace(
            guild=guild,
            reply=AsyncMock(return_value=status),
            send=AsyncMock(),
        )
        result = activity_report.ActivityScanResult(
            start=dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc),
            end=dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc),
            entries=(
                activity_report.ActivityEntry(1, "Alice", "alice", 100),
            ),
            total_messages=100,
            source_count=2,
            text_channel_count=1,
            thread_count=1,
            former_member_messages=0,
            skipped_sources=(),
        )
        scan = AsyncMock(return_value=result)
        monkeypatch.setattr(activity_report, "scan_guild_activity", scan)
        embed = discord.Embed(title="Result")
        monkeypatch.setattr(
            activity_report,
            "build_activity_embeds",
            lambda _result, *, limit: [embed],
        )
        log_message = AsyncMock()
        monkeypatch.setattr(runtime_helpers, "send_log_message", log_message)

        await cog.activity_2026.callback(cog, ctx, 10)

        assert scan.await_count == 1
        kwargs = scan.await_args.kwargs
        assert kwargs["start"] == dt.datetime(
            2026, 1, 1, tzinfo=dt.timezone.utc
        )
        assert kwargs["end"] == dt.datetime(
            2027, 1, 1, tzinfo=dt.timezone.utc
        )
        assert callable(kwargs["progress"])
        status.edit.assert_awaited_once_with(content=None, embed=embed)
        ctx.send.assert_not_awaited()
        assert "messages=100" in log_message.await_args.args[0]

    asyncio.run(_run())


def test_activity_2026_command_rejects_direct_messages():
    async def _run() -> None:
        cog = AppAdmin(object())
        ctx = SimpleNamespace(guild=None, reply=AsyncMock())

        await cog.activity_2026.callback(cog, ctx)

        ctx.reply.assert_awaited_once_with(
            "This command can only be used inside a Discord server.",
            mention_author=False,
        )

    asyncio.run(_run())

