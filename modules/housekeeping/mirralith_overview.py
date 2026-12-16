from __future__ import annotations

import asyncio
import datetime as dt
import io
import logging
import math
from dataclasses import dataclass
from typing import Iterable, List

import discord
from PIL import Image, ImageDraw, ImageFont

from modules.common import runtime as runtime_helpers
from shared.config import cfg
from shared.sheets import core as sheets_core
from shared.sheets import recruitment
from shared.sheets.export_utils import ImageExportError, export_pdf_as_png, get_tab_gid

log = logging.getLogger("c1c.housekeeping.mirralith")


@dataclass(frozen=True)
class ImageSpec:
    label: str
    description: str
    tab_key: str
    range_key: str
    filename: str


IMAGE_SPECS: List[ImageSpec] = [
    ImageSpec(
        label="[MIRRALITH_CLAN_STATUS]",
        description="Mirralith • Clan Status",
        tab_key="MIRRALITH_TAB",
        range_key="MIRRALITH_CLAN_RANGE",
        filename="mirralith_clan_status.png",
    ),
    ImageSpec(
        label="[MIRRALITH_LEADERSHIP]",
        description="Mirralith • Clan Leadership",
        tab_key="MIRRALITH_TAB",
        range_key="MIRRALITH_LEADERSHIP_RANGE",
        filename="mirralith_leadership.png",
    ),
    ImageSpec(
        label="[MIRRALITH_CLUSTER_ELITE_END]",
        description="Cluster Structure",
        tab_key="CLUSTER_STRUCTURE_TAB",
        range_key="CLUSTER_ELITE_END_RANGE",
        filename="cluster_elite_end.png",
    ),
    ImageSpec(
        label="[MIRRALITH_CLUSTER_EARLY_END]",
        description="",
        tab_key="CLUSTER_STRUCTURE_TAB",
        range_key="CLUSTER_EARLY_END_RANGE",
        filename="cluster_early_end.png",
    ),
    ImageSpec(
        label="[MIRRALITH_CLUSTER_LATE]",
        description=" ",
        tab_key="CLUSTER_STRUCTURE_TAB",
        range_key="CLUSTER_LATE_RANGE",
        filename="cluster_late.png",
    ),
    ImageSpec(
        label="[MIRRALITH_CLUSTER_MID]",
        description=" ",
        tab_key="CLUSTER_STRUCTURE_TAB",
        range_key="CLUSTER_MID_RANGE",
        filename="cluster_mid.png",
    ),
    ImageSpec(
        label="[MIRRALITH_CLUSTER_EARLY]",
        description=" ",
        tab_key="CLUSTER_STRUCTURE_TAB",
        range_key="CLUSTER_EARLY_RANGE",
        filename="cluster_early.png",
    ),
    ImageSpec(
        label="[MIRRALITH_CLUSTER_BEGINNER]",
        description=" ",
        tab_key="CLUSTER_STRUCTURE_TAB",
        range_key="CLUSTER_BEGINNER_RANGE",
        filename="cluster_beginner.png",
    ),
]

_EXPORT_MAX_ATTEMPTS = 3
_EXPORT_PACING_SECONDS = 30.0
_GENERIC_EXPORT_RETRY_DELAYS = (30.0, 60.0)
_RATE_LIMIT_EXPORT_RETRY_DELAYS = (60.0, 120.0)


def _is_retryable_export_error(exc: ImageExportError) -> bool:
    reason = str(exc)
    if reason.startswith("pdf_export_status_"):
        try:
            status = int(reason.rsplit("_", 1)[-1])
        except ValueError:
            return False
        return status == 429 or 500 <= status < 600
    return reason.startswith("pdf_request_failed:") or reason in {
        "empty_pdf_response",
        "pdf_rasterization_returned_no_data",
    }


async def _export_spec_with_retry(
    spreadsheet_id: str,
    gid: str | int,
    range_value: str,
    *,
    label: str,
    tab_name: str,
) -> bytes:
    context = {"label": label, "tab": tab_name, "range": range_value}

    for attempt in range(1, _EXPORT_MAX_ATTEMPTS + 1):
        try:
            png_bytes = await export_pdf_as_png(
                spreadsheet_id,
                gid,
                range_value,
                log_context=context,
                fit_range_to_one_page=True,
                fail_on_multi_page=True,
                crop_to_content=True,
                raise_on_failure=True,
            )
            if png_bytes:
                # Match league publishing: pace every successful export so the
                # sequential Mirralith boards never burst Google's renderer.
                await asyncio.sleep(_EXPORT_PACING_SECONDS)
                return png_bytes
            raise ImageExportError("pdf_rasterization_returned_no_data")
        except ImageExportError as exc:
            if attempt >= _EXPORT_MAX_ATTEMPTS or not _is_retryable_export_error(exc):
                raise

            is_rate_limited = str(exc) == "pdf_export_status_429"
            delays = (
                _RATE_LIMIT_EXPORT_RETRY_DELAYS
                if is_rate_limited
                else _GENERIC_EXPORT_RETRY_DELAYS
            )
            delay = delays[attempt - 1]
            if exc.retry_after_seconds is not None:
                delay = max(delay, exc.retry_after_seconds)
            log.warning(
                "Mirralith export failed; retrying",
                extra={
                    **context,
                    "attempt": attempt,
                    "max_attempts": _EXPORT_MAX_ATTEMPTS,
                    "reason": str(exc),
                    "retry_after_seconds": delay,
                },
            )
            await asyncio.sleep(delay)

    raise ImageExportError("export_retry_exhausted")


def _normalize_rows(values: Iterable[Iterable[object]]) -> list[list[str]]:
    rows: list[list[str]] = []
    for row in values:
        normalized = [str(cell) if cell is not None else "" for cell in row]
        rows.append(normalized)
    return rows


def _pad_rows(rows: list[list[str]], columns: int) -> list[list[str]]:
    padded: list[list[str]] = []
    for row in rows:
        copy = list(row)
        while len(copy) < columns:
            copy.append("")
        padded.append(copy[:columns])
    return padded


def _column_widths(rows: list[list[str]], font: ImageFont.ImageFont) -> list[int]:
    widths: list[int] = []
    columns = max(len(row) for row in rows)
    for index in range(columns):
        widest = max(font.getlength(row[index]) for row in rows)
        widths.append(max(40, math.ceil(widest) + 6))
    return widths


def export_sheet_range_to_png(spreadsheet_id: str, tab_name: str, cell_range: str) -> bytes:
    """Render the given Sheets range into a PNG image and return the bytes."""

    a1_range = f"{tab_name}!{cell_range}" if tab_name else cell_range
    values = sheets_core.sheets_read(spreadsheet_id, a1_range)
    rows = _normalize_rows(values or [])
    if not rows:
        return b""

    columns = max(len(row) for row in rows)
    if columns <= 0:
        return b""

    font = ImageFont.load_default()
    padded_rows = _pad_rows(rows, columns)
    widths = _column_widths(padded_rows, font)
    text_height = font.getbbox("Ag")[3] - font.getbbox("Ag")[1]
    padding_x = 8
    padding_y = 6
    line_width = 1
    row_height = text_height + padding_y * 2

    image_width = int(sum(widths) + line_width * (columns + 1)) + padding_x * 2
    image_height = int(len(padded_rows) * row_height + line_width * (len(padded_rows) + 1)) + padding_y * 2

    image = Image.new("RGB", (image_width, image_height), color="white")
    draw = ImageDraw.Draw(image)

    # Grid lines
    y = padding_y
    for _ in range(len(padded_rows) + 1):
        draw.line([(0, y), (image_width, y)], fill=(220, 220, 220), width=line_width)
        y += row_height + line_width

    x = padding_x
    for width in widths:
        draw.line([(x, 0), (x, image_height)], fill=(220, 220, 220), width=line_width)
        x += width + line_width
    draw.line([(image_width - line_width, 0), (image_width - line_width, image_height)], fill=(220, 220, 220), width=line_width)

    # Cell text
    y = padding_y + line_width
    for row in padded_rows:
        x = padding_x + line_width
        for index, cell in enumerate(row):
            draw.text((x + 2, y + padding_y - 2), cell, font=font, fill=(20, 20, 20))
            x += widths[index] + line_width
        y += row_height + line_width

    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def build_mirralith_message_content(label: str, description: str, updated_date: str) -> str:
    lines = [
        " ",
        f"# {description}",
        f"-# *Last updated {updated_date}  ||{label}||*",
    ]
    return "\n".join(lines)


async def upsert_labeled_message(
    channel: discord.TextChannel, label: str, content: str, file: discord.File
) -> None:
    bot_member = getattr(getattr(channel, "guild", None), "me", None)
    bot_id = getattr(bot_member, "id", None)
    if bot_id is None:
        client_user = getattr(getattr(channel, "client", None), "user", None)
        bot_id = getattr(client_user, "id", None)

    async def _find_existing() -> discord.Message | None:
        try:
            async for message in channel.history(limit=50):
                if bot_id is not None and getattr(message.author, "id", None) != bot_id:
                    continue
                if label in (message.content or ""):
                    return message
        except Exception:
            log.exception(
                "failed to inspect history for Mirralith label",
                extra={"channel_id": getattr(channel, "id", None), "label": label},
            )
        return None

    try:
        existing = await _find_existing()
        if existing is not None:
            try:
                await existing.edit(content=content, attachments=[file])
                return
            except Exception:
                log.exception(
                    "failed to edit Mirralith message; sending new message instead",
                    extra={"channel_id": getattr(channel, "id", None), "label": label},
                )
        await channel.send(content=content, file=file)
    except Exception:
        log.exception(
            "failed to upsert Mirralith message",
            extra={"channel_id": getattr(channel, "id", None), "label": label},
        )
        raise


@dataclass(frozen=True)
class MirralithResult:
    total: int
    updated: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()
    reason: str = ""

    @property
    def status(self) -> str:
        if self.reason or not self.updated:
            return "failed"
        return "success" if len(self.updated) == self.total and not self.failed else "partial"

    @property
    def message(self) -> str:
        lines = [f"{len(self.updated)} of {self.total} overview images successfully updated."]
        if self.reason:
            lines.append(self.reason)
        if self.failed:
            lines.append("Failed: " + ", ".join(f"{label} ({reason})" for label, reason in self.failed))
        return "\n".join(lines)


async def _report_result(result: MirralithResult, trigger: str) -> MirralithResult:
    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    summary = (
        f"🧹 Mirralith overview job finished\nTrigger: {trigger}\n"
        f"Result: {result.status}\n{result.message}\nTimestamp: {timestamp}"
    )
    log.info("Mirralith overview job finished (result=%s)", result.status)
    try:
        await runtime_helpers.send_log_message(summary)
    except Exception:
        log.warning("failed to send Mirralith overview summary to log channel", exc_info=True)
    return result


async def run_mirralith_overview_job(bot: discord.Client, trigger: str = "scheduled") -> MirralithResult:
    log.info("Running Mirralith overview job (trigger=%s)", trigger)

    raw_channel_id = cfg.get("MIRRALITH_CHANNEL_ID")
    try:
        channel_id = int(raw_channel_id) if raw_channel_id is not None else None
    except (TypeError, ValueError):
        log.warning("Mirralith overview channel ID invalid; aborting")
        return await _report_result(MirralithResult(len(IMAGE_SPECS), reason="Invalid MIRRALITH_CHANNEL_ID."), trigger)

    if not channel_id:
        log.warning("Mirralith overview channel ID missing; aborting")
        return await _report_result(MirralithResult(len(IMAGE_SPECS), reason="Missing or invalid MIRRALITH_CHANNEL_ID."), trigger)

    channel = bot.get_channel(channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(channel_id)
        except Exception:
            log.exception("failed to resolve Mirralith overview channel", extra={"channel_id": channel_id})
            return await _report_result(MirralithResult(len(IMAGE_SPECS), reason="Destination channel could not be resolved."), trigger)

    if not isinstance(channel, discord.TextChannel):
        log.warning("Mirralith overview channel is not a text channel", extra={"channel_id": channel_id})
        return await _report_result(MirralithResult(len(IMAGE_SPECS), reason="Destination is not a text channel."), trigger)

    spreadsheet_id = cfg.get("RECRUITMENT_SHEET_ID")
    if not spreadsheet_id:
        log.warning("Recruitment sheet ID missing; skipping Mirralith overview job")
        return await _report_result(MirralithResult(len(IMAGE_SPECS), reason="Missing RECRUITMENT_SHEET_ID."), trigger)

    loop = asyncio.get_running_loop()
    run_time = dt.datetime.now(dt.timezone.utc)
    updated_date = run_time.date().isoformat()

    updated_labels: list[str] = []
    failed_labels: list[tuple[str, str]] = []

    for spec in IMAGE_SPECS:
        def record_failure(reason: str) -> None:
            failed_labels.append((spec.label, reason))

        try:
            tab_name = await recruitment.get_config_value_async(spec.tab_key, "") or ""
            range_value = await recruitment.get_config_value_async(spec.range_key, "") or ""
        except Exception as exc:
            record_failure("config lookup failed")
            log.warning(
                "Mirralith config lookup failed; skipping spec",
                extra={
                    "label": spec.label,
                    "tab_key": spec.tab_key,
                    "range_key": spec.range_key,
                    "error": str(exc),
                },
            )
            continue
        if not tab_name or not range_value:
            record_failure("tab or range missing")
            log.warning(
                "Mirralith spec missing tab or range; skipping",
                extra={"label": spec.label, "tab_key": spec.tab_key, "range_key": spec.range_key},
            )
            continue

        log.info(
            "Mirralith spec resolved",
            extra={"label": spec.label, "tab": tab_name, "cell_range": range_value},
        )

        if ":" not in range_value:
            record_failure("invalid range")
            log.error(
                "mirralith_export: invalid range (missing colon)",
                extra={"label": spec.label, "tab": tab_name, "range": range_value},
            )
            continue

        try:
            gid = await loop.run_in_executor(None, get_tab_gid, spreadsheet_id, tab_name)
        except Exception as exc:
            record_failure("gid lookup failed")
            log.error(
                "❌ error — mirralith_export • label=%s • tab=%s • range=%s • reason=%s",
                spec.label,
                tab_name,
                range_value,
                f"gid_lookup_failed:{exc}",
                extra={"label": spec.label, "tab": tab_name, "range": range_value},
            )
            continue

        if gid is None:
            record_failure("gid missing")
            log.error(
                "❌ error — mirralith_export • label=%s • tab=%s • range=%s • reason=%s",
                spec.label,
                tab_name,
                range_value,
                "gid_missing",
                extra={"label": spec.label, "tab": tab_name, "range": range_value},
            )
            continue

        try:
            png_bytes = await _export_spec_with_retry(
                spreadsheet_id,
                gid,
                range_value,
                label=spec.label,
                tab_name=tab_name,
            )
        except ImageExportError as exc:
            reason = str(exc)
            record_failure(reason)
            log.error(
                "❌ error — mirralith_export • label=%s • tab=%s • range=%s • reason=%s",
                spec.label,
                tab_name,
                range_value,
                reason,
                extra={"label": spec.label, "tab": tab_name, "range": range_value},
            )
            continue
        except Exception as exc:
            reason = f"export_exception:{type(exc).__name__}"
            record_failure(reason)
            log.exception(
                "❌ error — mirralith_export • label=%s • tab=%s • range=%s • reason=%s",
                spec.label,
                tab_name,
                range_value,
                reason,
                extra={"label": spec.label, "tab": tab_name, "range": range_value},
            )
            continue

        file = discord.File(io.BytesIO(png_bytes), filename=spec.filename)
        content = build_mirralith_message_content(spec.label, spec.description, updated_date)

        try:
            await upsert_labeled_message(channel, spec.label, content, file)
            updated_labels.append(spec.label)
        except Exception:
            record_failure("message upsert failed")
            log.exception(
                "failed to upsert Mirralith overview message",
                extra={"channel_id": channel_id, "label": spec.label},
            )

    return await _report_result(
        MirralithResult(len(IMAGE_SPECS), tuple(updated_labels), tuple(failed_labels)),
        trigger,
    )


__all__ = [
    "IMAGE_SPECS",
    "ImageSpec",
    "MirralithResult",
    "build_mirralith_message_content",
    "export_sheet_range_to_png",
    "run_mirralith_overview_job",
    "upsert_labeled_message",
]
