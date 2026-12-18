"""Экспорт переписки в самодостаточный HTML со встроенными медиа.

Медиа (фото, видео, голосовые, кружки, аудио, анимации, стикеры-картинки)
скачиваются из Telegram (или читаются из локальной копии на диске) и вшиваются
в HTML через data:URI (base64), поэтому экспортный файл можно открыть в браузере
и сразу смотреть/слушать вложения.

Устойчивость:
- HTML пишется потоково во временный файл на диске (а не собирается целиком в
  память) — чтобы не словить OOM на маленьком сервере.
- Поддерживается многотомный экспорт: если переписка и вложения не помещаются в
  один файл (лимит отправки Telegram ≤50 МБ), экспорт автоматически продолжается
  в следующих частях (part 1, part 2, …).
- Бюджет считается по фактическому размеру ВЫХОДНОГО файла (с учётом base64 и
  текста), плюс жёсткий потолок на часть < лимита отправки Telegram.
- Флуд-лимиты Telegram (429 retry_after) при скачивании повторяются, а не
  трактуются как потеря файла.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TextIO

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter

from app.utils import esc

logger = logging.getLogger(__name__)

# Жёсткий потолок размера одного готового файла (запас под лимит отправки ботом 50 МБ).
MAX_FILE_BYTES = 48 * 1024 * 1024
# Запас под футер/хвост файла.
RESERVE_BYTES = 256 * 1024
# Небольшая пауза между скачиваниями, чтобы реже упираться во флуд-лимит.
DOWNLOAD_PAUSE = 0.03
# Сколько раз повторять скачивание при флуд-лимите (429).
RETRY_ATTEMPTS = 5
# Размер чанка для потокового base64 (кратен 3, чтобы не было паддинга в середине).
CHUNK_BYTES = 48 * 1024

EXT_MIME: dict[str, str] = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
    "webp": "image/webp", "gif": "image/gif",
    "oga": "audio/ogg", "ogg": "audio/ogg", "opus": "audio/ogg",
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav",
    "mp4": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
}

FALLBACK_MIME: dict[str, str] = {
    "photo": "image/jpeg", "voice": "audio/ogg",
    "audio": "audio/mpeg", "video": "video/mp4", "video_note": "video/mp4",
    "animation": "video/mp4", "sticker": "image/webp",
}

EMBEDDABLE = {
    "photo", "voice", "audio", "video", "video_note", "animation", "sticker",
}


@dataclass(slots=True)
class ExportStats:
    total: int = 0            # сообщений с медиа
    embedded: int = 0         # встроено медиа
    skipped_size: int = 0     # не влезло в бюджет/потолок
    too_big: int = 0          # больше лимита getFile (~20 МБ)
    failed: int = 0           # иная ошибка скачивания
    media_bytes: int = 0      # сырой объём встроенных медиа
    file_bytes: int = 0       # суммарный размер HTML-файлов
    truncated_msgs: int = 0   # сообщений не попало из-за потолка частей/размера
    notes: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ExportPart:
    path: str
    file_bytes: int = 0
    msg_count: int = 0
    embedded: int = 0
    media_bytes: int = 0


@dataclass(slots=True)
class _PreparedMedia:
    local_path: str | None
    buf: io.BytesIO | None
    raw_len: int
    opening: str
    closing: str
    projected: int

    def close(self) -> None:
        if self.buf is not None:
            self.buf.close()
            self.buf = None


class _PartWriter:
    def __init__(self, part_index: int, total_messages: int, generated: str) -> None:
        fd, path = tempfile.mkstemp(suffix=".html", prefix=f"export_p{part_index}_")
        self._fh: TextIO = os.fdopen(fd, "w", encoding="utf-8")
        self.part = ExportPart(path=path)
        self.current_chat_key: tuple[int | None, str] | None = None
        self.write(_head(generated, total_messages, part_index=part_index))

    def write(self, chunk: str) -> int:
        self._fh.write(chunk)
        n = len(chunk.encode("utf-8"))
        self.part.file_bytes += n
        return n

    def finish(self, stats: ExportStats | None = None) -> ExportPart:
        self.write(_footer(self.part, stats=stats))
        self._fh.close()
        return self.part

    def abort(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass
        try:
            os.remove(self.part.path)
        except OSError:
            pass


def cleanup_export_parts(parts: list[ExportPart]) -> None:
    """Удаляет все временные файлы многотомного экспорта."""
    for part in parts:
        try:
            os.remove(part.path)
        except OSError:
            pass


def part_filename(prefix: str, stamp: str, index: int, total: int) -> str:
    if total <= 1:
        return f"{prefix}_{stamp}.html"
    return f"{prefix}_{stamp}_part{index}of{total}.html"


def part_caption(
    base_caption: str, part: ExportPart, index: int, total: int, stats: ExportStats
) -> str:
    if total <= 1:
        text = base_caption
    else:
        text = (
            f"{base_caption}\n"
            f"📄 Часть <b>{index} из {total}</b>: сообщений {part.msg_count}, "
            f"медиа в части: {part.embedded}."
        )
    if index == total and stats.notes:
        text += "\n\n⚠️ " + " ".join(stats.notes)
    return text[:1024]


def _mime_for(file_path: str, media_type: str) -> str | None:
    ext = file_path.rsplit(".", 1)[-1].lower() if "." in file_path else ""
    if ext == "tgs":  # анимационный стикер (lottie) — в браузере не играется
        return None
    if ext in EXT_MIME:
        return EXT_MIME[ext]
    return FALLBACK_MIME.get(media_type)


def _media_tags(mime: str, media_type: str) -> tuple[str, str]:
    """HTML-обёртка медиа как (открытие с началом data:URI, закрытие).

    Base64 пишется между ними потоково — чтобы не держать его копии в памяти.
    """
    head = f"data:{mime};base64,"
    if mime.startswith("image/"):
        return f'<img class="media" loading="lazy" src="{head}', '">'
    if mime.startswith("audio/"):
        return f'<audio class="media" controls preload="none" src="{head}', '"></audio>'
    if mime.startswith("video/"):
        cls = "media round" if media_type == "video_note" else "media"
        return f'<video class="{cls}" controls preload="none" src="{head}', '"></video>'
    return f'<a class="media dl" download href="{head}', '">⬇️ скачать вложение</a>'


def _att_html(media_type: str, note: str = "") -> str:
    return f"<div class='att'>[вложение: {esc(media_type)}{note}]</div>"


async def _retry_telegram(coro_factory):
    await asyncio.sleep(DOWNLOAD_PAUSE)
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return await coro_factory()
        except TelegramRetryAfter as exc:
            if attempt == RETRY_ATTEMPTS - 1:
                raise
            logger.info("Флуд-лимит, пауза %s c", exc.retry_after)
            await asyncio.sleep(exc.retry_after + 1)
    raise RuntimeError("unreachable")


async def _prepare_media(
    bot: Bot,
    m,
    per_part_media_bytes: int,
    ceiling: int,
    msg_shell_bytes: int,
    stats: ExportStats,
) -> tuple[_PreparedMedia | None, str]:
    """Подготавливает одно вложение или возвращает HTML-заглушку."""
    if m.media_type not in EMBEDDABLE:
        return None, _att_html(m.media_type)
    if per_part_media_bytes <= 0:
        stats.skipped_size += 1
        return None, _att_html(m.media_type, " — не вошло по размеру")

    local = getattr(m, "media_path", None)
    if local and os.path.exists(local):
        try:
            raw_len = os.path.getsize(local)
        except OSError:
            raw_len = 0
        if raw_len > 0:
            mime = _mime_for(local, m.media_type)
            if mime is None:
                return None, _att_html(m.media_type)
            opening, closing = _media_tags(mime, m.media_type)
            b64_len = (raw_len + 2) // 3 * 4
            projected = len(opening.encode("utf-8")) + b64_len + len(closing.encode("utf-8"))
            if raw_len > per_part_media_bytes or msg_shell_bytes + 4096 + projected > ceiling:
                stats.skipped_size += 1
                return None, _att_html(m.media_type, " — не вошло по размеру")
            return (
                _PreparedMedia(
                    local_path=local,
                    buf=None,
                    raw_len=raw_len,
                    opening=opening,
                    closing=closing,
                    projected=projected,
                ),
                "",
            )

    try:
        tg_file = await _retry_telegram(lambda: bot.get_file(m.file_id))
        file_path = tg_file.file_path or ""
        if not file_path:
            stats.failed += 1
            return None, _att_html(m.media_type, " — ошибка скачивания")

        mime = _mime_for(file_path, m.media_type)
        if mime is None:
            return None, _att_html(m.media_type)
        opening, closing = _media_tags(mime, m.media_type)

        tg_size = getattr(tg_file, "file_size", None)
        if tg_size:
            b64_est = (tg_size + 2) // 3 * 4
            proj_est = len(opening.encode("utf-8")) + b64_est + len(closing.encode("utf-8"))
            if tg_size > per_part_media_bytes or msg_shell_bytes + 4096 + proj_est > ceiling:
                stats.skipped_size += 1
                return None, _att_html(m.media_type, " — не вошло по размеру")

        buf = await _retry_telegram(lambda: bot.download_file(file_path))
    except Exception as exc:
        text = str(exc).lower()
        if "too big" in text or "file is too big" in text:
            stats.too_big += 1
            return None, _att_html(m.media_type, " — слишком большое")
        logger.warning("Не удалось скачать %s: %s", m.media_type, exc)
        stats.failed += 1
        return None, _att_html(m.media_type, " — ошибка скачивания")

    buf.seek(0, 2)
    raw_len = buf.tell()
    buf.seek(0)
    if raw_len <= 0:
        buf.close()
        stats.failed += 1
        return None, _att_html(m.media_type, " — ошибка скачивания")

    b64_len = (raw_len + 2) // 3 * 4
    projected = len(opening.encode("utf-8")) + b64_len + len(closing.encode("utf-8"))
    if raw_len > per_part_media_bytes or msg_shell_bytes + 4096 + projected > ceiling:
        buf.close()
        stats.skipped_size += 1
        return None, _att_html(m.media_type, " — не вошло по размеру")

    return (
        _PreparedMedia(
            local_path=None,
            buf=buf,
            raw_len=raw_len,
            opening=opening,
            closing=closing,
            projected=projected,
        ),
        "",
    )


def _write_media(writer: _PartWriter, media: _PreparedMedia) -> None:
    try:
        writer.write(media.opening)
        if media.local_path:
            with open(media.local_path, "rb") as fh:
                while True:
                    chunk = fh.read(CHUNK_BYTES)
                    if not chunk:
                        break
                    writer.write(base64.b64encode(chunk).decode("ascii"))
        elif media.buf is not None:
            while True:
                chunk = media.buf.read(CHUNK_BYTES)
                if not chunk:
                    break
                writer.write(base64.b64encode(chunk).decode("ascii"))
        writer.write(media.closing)
    finally:
        media.close()


async def build_export_parts(
    bot: Bot,
    messages: list,
    per_part_media_bytes: int,
    *,
    max_parts: int = 20,
    max_file_bytes: int = MAX_FILE_BYTES,
) -> tuple[list[ExportPart], ExportStats]:
    """Пишет HTML-экспорт в одну или несколько частей. Возвращает (части, статистика).

    Вызывающий обязан удалить все временные файлы после отправки (cleanup_export_parts).
    """
    stats = ExportStats()
    generated = datetime.now(tz=timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    max_parts = max(1, max_parts)
    ceiling = max(512 * 1024, max_file_bytes - RESERVE_BYTES)

    finished_parts: list[ExportPart] = []
    writer = _PartWriter(part_index=1, total_messages=len(messages), generated=generated)

    try:
        for idx, m in enumerate(messages):
            chat_title = m.chat_title or "—"
            chat_key = (getattr(m, "chat_id", None), chat_title)
            header_html = f"<h2>💬 {esc(chat_title)}</h2>"
            header_bytes = len(header_html.encode("utf-8"))

            cls = "msg out" if m.outgoing else "msg"
            who = "Вы" if m.outgoing else (m.from_name or "собеседник")
            msg_buf = [f"<div class='{cls}'><div class='meta'>{esc(who)} · {_fmt_ts(m.date)}</div>"]
            fwd = getattr(m, "forward_from", None)
            if fwd:
                msg_buf.append(f"<div class='fwd'>↪️ переслано от {esc(fwd)}</div>")
            if m.text:
                msg_buf.append(esc(m.text).replace("\n", "<br>"))
            if not m.text and not m.media_type:
                msg_buf.append("<span class='empty'>(пустое сообщение)</span>")
            msg_prefix = "".join(msg_buf)
            msg_shell_bytes = len(msg_prefix.encode("utf-8")) + header_bytes + len("</div>")

            media: _PreparedMedia | None = None
            att_html = ""
            if m.media_type and m.file_id:
                stats.total += 1
                media, att_html = await _prepare_media(
                    bot, m, per_part_media_bytes, ceiling, msg_shell_bytes, stats
                )

            def _rollover() -> None:
                nonlocal writer
                part_done = writer.finish(stats=None)
                finished_parts.append(part_done)
                stats.file_bytes += part_done.file_bytes
                writer = _PartWriter(
                    part_index=len(finished_parts) + 1,
                    total_messages=len(messages),
                    generated=generated,
                )

            can_open_more = (len(finished_parts) + 1) < max_parts

            if media is not None:
                need_header = chat_key != writer.current_chat_key
                extra_header = header_bytes if need_header else 0
                would_overflow_file = (
                    writer.part.file_bytes
                    + extra_header
                    + len(msg_prefix.encode("utf-8"))
                    + media.projected
                    + len("</div>")
                    > ceiling
                )
                would_overflow_media = (
                    writer.part.media_bytes + media.raw_len > per_part_media_bytes
                )
                if writer.part.msg_count > 0 and (would_overflow_file or would_overflow_media):
                    if can_open_more:
                        _rollover()
                        can_open_more = (len(finished_parts) + 1) < max_parts
                    else:
                        media.close()
                        media = None
                        stats.skipped_size += 1
                        att_html = _att_html(m.media_type, " — не вошло по размеру")

            need_header = chat_key != writer.current_chat_key
            needed_bytes = (
                (header_bytes if need_header else 0)
                + len(msg_prefix.encode("utf-8"))
                + (media.projected if media is not None else len(att_html.encode("utf-8")))
                + len("</div>")
            )
            if writer.part.file_bytes + needed_bytes >= ceiling:
                if writer.part.msg_count > 0 and can_open_more:
                    _rollover()
                else:
                    if media is not None:
                        media.close()
                    stats.truncated_msgs = len(messages) - idx
                    break

            if chat_key != writer.current_chat_key:
                writer.current_chat_key = chat_key
                writer.write(header_html)

            writer.write(msg_prefix)
            if media is not None:
                raw_len = media.raw_len
                _write_media(writer, media)
                writer.part.media_bytes += raw_len
                writer.part.embedded += 1
                stats.media_bytes += raw_len
                stats.embedded += 1
            elif att_html:
                writer.write(att_html)
            writer.write("</div>")
            writer.part.msg_count += 1

        _collect_notes(stats)
        if finished_parts and writer.part.msg_count == 0 and stats.truncated_msgs > 0:
            writer.abort()
            # Перезаписывать notes не обязательно: их отдадим в подписи к последнему файлу.
        else:
            last_part = writer.finish(stats=stats)
            finished_parts.append(last_part)
            stats.file_bytes += last_part.file_bytes
    except Exception:
        writer.abort()
        cleanup_export_parts(finished_parts)
        raise

    return finished_parts, stats


async def build_export(
    bot: Bot, messages: list, media_budget_bytes: int
) -> tuple[str, ExportStats]:
    """Совместимая обёртка (однотомный режим)."""
    parts, stats = await build_export_parts(bot, messages, media_budget_bytes, max_parts=1)
    return parts[0].path, stats


def _collect_notes(stats: ExportStats) -> None:
    if stats.skipped_size:
        stats.notes.append(
            f"{stats.skipped_size} вложений не вошли по размеру (лимит экспорта)."
        )
    if stats.too_big:
        stats.notes.append(
            f"{stats.too_big} вложений больше ~20 МБ — Telegram не отдаёт их боту."
        )
    if stats.failed:
        stats.notes.append(f"{stats.failed} вложений не удалось скачать.")
    if stats.truncated_msgs:
        stats.notes.append(
            f"{stats.truncated_msgs} сообщений не попали в файл — упёрлись в потолок "
            "размера или числа частей (EXPORT_MAX_PARTS)."
        )


def _fmt_ts(ts: int) -> str:
    try:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%d.%m.%Y %H:%M")
    except Exception:
        return "—"


def _head(generated: str, count: int, *, part_index: int = 1) -> str:
    part_label = f" · Часть {part_index}" if part_index > 1 else ""
    parts = [
        "<!doctype html><html lang='ru'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'>",
        f"<title>Экспорт переписки{part_label}</title><style>",
        "body{font-family:-apple-system,Segoe UI,Roboto,sans-serif;margin:0;",
        "background:#0e1621;color:#e6edf3;padding:16px;}",
        "h1{font-size:20px;} h2{font-size:16px;margin:24px 0 8px;color:#6ab7ff;",
        "border-bottom:1px solid #22303c;padding-bottom:4px;}",
        ".msg{padding:8px 12px;margin:6px 0;border-radius:10px;background:#17212b;",
        "max-width:680px;} .msg.out{background:#2b5278;margin-left:auto;}",
        ".meta{font-size:12px;color:#8a98a5;margin-bottom:4px;}",
        ".att{font-size:12px;color:#f0b232;margin-top:4px;}",
        ".fwd{font-size:12px;color:#6ab7ff;margin-bottom:4px;}",
        ".empty{color:#8a98a5;font-style:italic;}",
        ".media{display:block;margin-top:6px;max-width:320px;border-radius:10px;}",
        "audio.media{width:280px;} video.media{max-height:360px;}",
        ".media.round{width:220px;height:220px;border-radius:50%;object-fit:cover;}",
        ".media.dl{color:#6ab7ff;} .notes{color:#f0b232;font-size:13px;}",
        "</style></head><body>",
        f"<h1>Экспорт переписки{part_label}</h1>"
        f"<p class='meta'>Сформировано: {generated}. Всего сообщений в выгрузке: {count}.</p>",
    ]
    if count == 0:
        parts.append("<p class='empty'>Нет сохранённых сообщений.</p>")
    return "".join(parts)


def _footer(part: ExportPart, *, stats: ExportStats | None = None) -> str:
    notes_html = ""
    if stats and stats.notes:
        items = "".join(f"<li>{esc(n)}</li>" for n in stats.notes)
        notes_html = f"<ul class='notes'>{items}</ul>"
    summary = (
        f"<p class='meta'>В этой части: {part.msg_count} сообщений, "
        f"встроено медиа: {part.embedded} ({part.media_bytes // (1024 * 1024)} МБ).</p>"
    )
    if stats and stats.embedded != part.embedded:
        summary += (
            f"<p class='meta'>Всего в выгрузке встроено медиа: {stats.embedded} "
            f"({stats.media_bytes // (1024 * 1024)} МБ).</p>"
        )
    return summary + notes_html + "</body></html>"
