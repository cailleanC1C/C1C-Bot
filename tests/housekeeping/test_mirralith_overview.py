import pytest

from modules.housekeeping import mirralith_overview as mirralith
from shared.sheets.export_utils import ImageExportError


@pytest.mark.asyncio
async def test_export_spec_retries_retryable_failure_then_succeeds(monkeypatch):
    attempts = []
    sleeps = []

    async def export(*args, **kwargs):
        attempts.append((args, kwargs))
        if len(attempts) == 1:
            raise ImageExportError("pdf_export_status_429", retry_after_seconds=0.25)
        return b"png"

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(mirralith, "export_pdf_as_png", export)
    monkeypatch.setattr(mirralith.asyncio, "sleep", sleep)

    result = await mirralith._export_spec_with_retry(
        "sheet123",
        "456",
        "A65:F69",
        label="[MIRRALITH_CLUSTER_BEGINNER]",
        tab_name="cluster_structure",
    )

    assert result == b"png"
    assert len(attempts) == 2
    # Match the league exporter: a 429 has a 60s floor even when Google's
    # Retry-After is shorter, then successful exports get 30s pacing.
    assert sleeps == [60.0, 30.0]
    assert attempts[0][1]["raise_on_failure"] is True


@pytest.mark.asyncio
async def test_export_spec_reports_final_retryable_failure(monkeypatch):
    attempts = 0
    sleeps = []

    async def export(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise ImageExportError("empty_pdf_response")

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(mirralith, "export_pdf_as_png", export)
    monkeypatch.setattr(mirralith.asyncio, "sleep", sleep)

    with pytest.raises(ImageExportError, match="empty_pdf_response"):
        await mirralith._export_spec_with_retry(
            "sheet123",
            "456",
            "A65:F69",
            label="[MIRRALITH_CLUSTER_BEGINNER]",
            tab_name="cluster_structure",
        )

    assert attempts == mirralith._EXPORT_MAX_ATTEMPTS
    assert sleeps == [30.0, 60.0]


@pytest.mark.asyncio
async def test_export_spec_does_not_retry_nonretryable_failure(monkeypatch):
    attempts = 0

    async def export(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise ImageExportError("auth_failure:bad credentials")

    monkeypatch.setattr(mirralith, "export_pdf_as_png", export)

    with pytest.raises(ImageExportError, match="auth_failure"):
        await mirralith._export_spec_with_retry(
            "sheet123",
            "456",
            "A65:F69",
            label="[MIRRALITH_CLUSTER_BEGINNER]",
            tab_name="cluster_structure",
        )

    assert attempts == 1


@pytest.mark.asyncio
async def test_export_spec_429_honors_longer_google_retry_after(monkeypatch):
    attempts = 0
    sleeps = []

    async def export(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ImageExportError("pdf_export_status_429", retry_after_seconds=180.0)
        return b"png"

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(mirralith, "export_pdf_as_png", export)
    monkeypatch.setattr(mirralith.asyncio, "sleep", sleep)

    result = await mirralith._export_spec_with_retry(
        "sheet123",
        "456",
        "A65:F69",
        label="[MIRRALITH_CLUSTER_BEGINNER]",
        tab_name="cluster_structure",
    )

    assert result == b"png"
    assert sleeps == [180.0, 30.0]


@pytest.mark.parametrize("value, expected", [("123456789012345678", 123456789012345678), ("", None), ("invalid", None)])
def test_mirralith_env_snapshot(monkeypatch, value, expected):
    from shared import config

    monkeypatch.setenv("MIRRALITH_CHANNEL_ID", value)
    assert config._load_config_snapshot()["MIRRALITH_CHANNEL_ID"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("config, channel, fetch_error, reason", [
    ({}, None, False, "MIRRALITH_CHANNEL_ID"),
    ({"MIRRALITH_CHANNEL_ID": "invalid"}, None, False, "MIRRALITH_CHANNEL_ID"),
    ({"MIRRALITH_CHANNEL_ID": 123}, None, True, "could not be resolved"),
    ({"MIRRALITH_CHANNEL_ID": 123}, object(), False, "not a text channel"),
])
async def test_job_reports_abort(monkeypatch, config, channel, fetch_error, reason):
    from unittest.mock import AsyncMock, Mock

    monkeypatch.setattr(mirralith, "cfg", config)
    bot = Mock()
    bot.get_channel.return_value = channel
    bot.fetch_channel = AsyncMock(side_effect=RuntimeError("unavailable") if fetch_error else None)
    report = AsyncMock()
    monkeypatch.setattr(mirralith.runtime_helpers, "send_log_message", report)
    result = await mirralith.run_mirralith_overview_job(bot, trigger="manual")
    assert result.status == "failed"
    assert not result.updated
    assert reason in result.reason
    assert "Result: failed" in report.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_count, status", [(0, "success"), (1, "partial"), (8, "failed")])
async def test_job_counts_only_successful_posts(monkeypatch, failed_count, status):
    from unittest.mock import AsyncMock, Mock

    channel = Mock(spec=mirralith.discord.TextChannel)
    bot = Mock()
    bot.get_channel.return_value = channel
    monkeypatch.setattr(mirralith, "cfg", {"MIRRALITH_CHANNEL_ID": 123, "RECRUITMENT_SHEET_ID": "sheet"})
    monkeypatch.setattr(mirralith.recruitment, "get_config_value_async", AsyncMock(side_effect=lambda key, default: "A1:B2" if key.endswith("RANGE") else "tab"))
    monkeypatch.setattr(mirralith, "get_tab_gid", Mock(return_value=1))
    monkeypatch.setattr(mirralith, "_export_spec_with_retry", AsyncMock(return_value=b"png"))
    upsert = AsyncMock(side_effect=[RuntimeError("send failed")] * failed_count + [None] * (8 - failed_count))
    monkeypatch.setattr(mirralith, "upsert_labeled_message", upsert)
    report = AsyncMock()
    monkeypatch.setattr(mirralith.runtime_helpers, "send_log_message", report)
    result = await mirralith.run_mirralith_overview_job(bot)
    assert result.status == status
    assert len(result.updated) == 8 - failed_count
    assert len(result.failed) == failed_count
    assert f"Result: {status}" in report.call_args.args[0]


@pytest.mark.asyncio
async def test_upsert_propagates_send_failure():
    from unittest.mock import AsyncMock, Mock

    async def history(**kwargs):
        if False:
            yield None

    channel = Mock()
    channel.history = history
    channel.send = AsyncMock(side_effect=RuntimeError("send failed"))
    with pytest.raises(RuntimeError, match="send failed"):
        await mirralith.upsert_labeled_message(channel, "label", "content", Mock())


@pytest.mark.asyncio
async def test_manual_refresh_reports_failure(monkeypatch):
    from unittest.mock import AsyncMock, Mock
    from cogs import housekeeping_mirralith as cog_module

    result = mirralith.MirralithResult(8, reason="Missing MIRRALITH_CHANNEL_ID.")
    monkeypatch.setattr(cog_module, "run_mirralith_overview_job", AsyncMock(return_value=result))
    cog = cog_module.MirralithOverviewCog(Mock())
    ctx = Mock()
    ctx.send = AsyncMock()
    await cog.mirralith_refresh.callback(cog, ctx)
    embed = ctx.send.call_args.kwargs["embed"]
    assert embed.title == "Mirralith Overview — Failed"
    assert "MIRRALITH_CHANNEL_ID" in embed.description
