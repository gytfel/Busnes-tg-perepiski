"""Хранилище сообщений и бизнес-подключений на SQLite (aiosqlite)."""
from __future__ import annotations

import logging
import os
import time
from asyncio import Lock
from dataclasses import dataclass

import aiosqlite

from app.media_store import remove_media_files, sweep_media_dir

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS connections (
    connection_id TEXT PRIMARY KEY,
    owner_id      INTEGER NOT NULL,
    user_chat_id  INTEGER,
    is_enabled    INTEGER NOT NULL DEFAULT 1,
    can_reply     INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    connection_id TEXT NOT NULL,
    chat_id       INTEGER NOT NULL,
    message_id    INTEGER NOT NULL,
    from_id       INTEGER,
    from_name     TEXT,
    chat_title    TEXT,
    outgoing      INTEGER NOT NULL DEFAULT 0,
    text          TEXT,
    media_type    TEXT,
    file_id       TEXT,
    forward_from  TEXT,
    media_path    TEXT,
    date          INTEGER NOT NULL,
    PRIMARY KEY (connection_id, chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_conn ON messages(connection_id);
CREATE INDEX IF NOT EXISTS idx_messages_lookup ON messages(chat_id, message_id);

CREATE TABLE IF NOT EXISTS known_users (
    user_id INTEGER PRIMARY KEY,
    updated INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    chat_id    INTEGER PRIMARY KEY,
    title      TEXT,
    sponsor_id INTEGER,
    is_active  INTEGER NOT NULL DEFAULT 0,
    added_by   INTEGER,
    updated    INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS group_members (
    chat_id   INTEGER NOT NULL,
    user_id   INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS group_messages (
    chat_id      INTEGER NOT NULL,
    message_id   INTEGER NOT NULL,
    from_id      INTEGER,
    from_name    TEXT,
    chat_title   TEXT,
    text         TEXT,
    media_type   TEXT,
    file_id      TEXT,
    forward_from TEXT,
    media_path   TEXT,
    date         INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_group_messages_chat ON group_messages(chat_id, date);

CREATE TABLE IF NOT EXISTS chat_exports (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_id    INTEGER NOT NULL,
    chat_id     INTEGER NOT NULL,
    chat_title  TEXT NOT NULL,
    file_id     TEXT NOT NULL,
    filename    TEXT NOT NULL,
    msg_count   INTEGER NOT NULL DEFAULT 0,
    media_count INTEGER NOT NULL DEFAULT 0,
    part_index  INTEGER NOT NULL DEFAULT 1,
    part_total  INTEGER NOT NULL DEFAULT 1,
    tg_msg_id   INTEGER,
    exported_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_exports_owner_chat
    ON chat_exports(owner_id, chat_id, exported_at DESC, id DESC);
"""


@dataclass(slots=True)
class StoredMessage:
    connection_id: str
    chat_id: int
    message_id: int
    from_id: int | None
    from_name: str | None
    chat_title: str | None
    outgoing: bool
    text: str | None
    media_type: str | None
    file_id: str | None
    date: int
    forward_from: str | None = None
    media_path: str | None = None  # локальная копия файла на диске


@dataclass(slots=True)
class ConnectionOwner:
    owner_id: int
    user_chat_id: int | None


@dataclass(slots=True)
class ChatSummary:
    chat_id: int
    chat_title: str
    msg_count: int
    media_count: int
    first_date: int
    last_date: int


@dataclass(slots=True)
class ChatExportRecord:
    id: int
    owner_id: int
    chat_id: int
    chat_title: str
    file_id: str
    filename: str
    msg_count: int
    media_count: int
    part_index: int
    part_total: int
    tg_msg_id: int | None
    exported_at: int


@dataclass(slots=True)
class CatalogChat:
    chat_id: int
    chat_title: str
    msg_count: int
    media_count: int
    first_date: int
    last_date: int
    archive_count: int = 0
    last_exported_at: int = 0


@dataclass(slots=True)
class GroupRecord:
    chat_id: int
    title: str | None
    sponsor_id: int | None
    is_active: bool
    added_by: int | None
    updated: int


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None
        self._lock = Lock()
        self._bound_owner: int | None = None
        self._known_users: set[int] = set()
        self._group_members_seen: set[tuple[int, int]] = set()

    async def init(self) -> None:
        self._db = await aiosqlite.connect(self.path)
        self._db.row_factory = aiosqlite.Row
        # Ограничиваем права на файл БД (только владелец процесса на POSIX).
        if self.path != ":memory:" and not self.path.startswith("file:"):
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        # Unicode-регистронезависимость: встроенные LOWER/NOCASE в SQLite
        # сворачивают только ASCII, поэтому регистрируем Python-функцию.
        await self._db.create_function(
            "pylower", 1, lambda s: s.lower() if s else s, deterministic=True
        )
        await self._db.executescript(SCHEMA)
        await self._migrate()
        await self._db.commit()
        cur = await self._db.execute(
            "SELECT owner_id FROM connections ORDER BY updated ASC LIMIT 1"
        )
        row = await cur.fetchone()
        if row is not None:
            self._bound_owner = int(row["owner_id"])
        cur = await self._db.execute(
            "SELECT user_id FROM known_users UNION SELECT owner_id AS user_id FROM connections"
        )
        self._known_users = {int(r["user_id"]) for r in await cur.fetchall()}

    async def _migrate(self) -> None:
        """Лёгкие миграции для баз, созданных старой версией."""
        assert self._db is not None
        cur = await self._db.execute("PRAGMA table_info(messages)")
        rows = await cur.fetchall()
        cols = {row["name"] for row in rows}
        if "forward_from" not in cols:
            await self._db.execute("ALTER TABLE messages ADD COLUMN forward_from TEXT")
        if "media_path" not in cols:
            await self._db.execute("ALTER TABLE messages ADD COLUMN media_path TEXT")

        cur = await self._db.execute("PRAGMA table_info(messages)")
        rows = await cur.fetchall()
        pk_cols = {row["name"] for row in rows if row["pk"]}
        if pk_cols != {"connection_id", "chat_id", "message_id"}:
            await self._migrate_messages_pk()

    async def _migrate_messages_pk(self) -> None:
        """Переводит PRIMARY KEY таблицы messages на (connection_id, chat_id, message_id)."""
        assert self._db is not None
        logger.info("Миграция БД: обновление PRIMARY KEY таблицы messages...")
        await self._db.execute("DROP TABLE IF EXISTS messages_new")
        await self._db.execute(
            """
            CREATE TABLE messages_new (
                connection_id TEXT NOT NULL,
                chat_id       INTEGER NOT NULL,
                message_id    INTEGER NOT NULL,
                from_id       INTEGER,
                from_name     TEXT,
                chat_title    TEXT,
                outgoing      INTEGER NOT NULL DEFAULT 0,
                text          TEXT,
                media_type    TEXT,
                file_id       TEXT,
                forward_from  TEXT,
                media_path    TEXT,
                date          INTEGER NOT NULL,
                PRIMARY KEY (connection_id, chat_id, message_id)
            )
            """
        )
        await self._db.execute(
            """
            INSERT OR IGNORE INTO messages_new
                (connection_id, chat_id, message_id, from_id, from_name, chat_title,
                 outgoing, text, media_type, file_id, forward_from, media_path, date)
            SELECT connection_id, chat_id, message_id, from_id, from_name, chat_title,
                   outgoing, text, media_type, file_id, forward_from, media_path, date
            FROM messages
            """
        )
        await self._db.execute("DROP TABLE messages")
        await self._db.execute("ALTER TABLE messages_new RENAME TO messages")
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_conn ON messages(connection_id)"
        )
        await self._db.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_lookup ON messages(chat_id, message_id)"
        )

    async def close(self) -> None:
        if self._db is not None:
            await self._db.close()
            self._db = None

    def bind_owner(self, owner_id: int) -> None:
        """Фиксирует первого владельца в памяти (защита от перехвата при пустом OWNER_ID)."""
        if self._bound_owner is None:
            self._bound_owner = owner_id

    async def get_bound_owner(self) -> int | None:
        if self._bound_owner is not None:
            return self._bound_owner
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT owner_id FROM connections ORDER BY updated ASC LIMIT 1"
            )
            row = await cur.fetchone()
        if row is not None:
            self._bound_owner = int(row["owner_id"])
        return self._bound_owner

    # --- Подключения -------------------------------------------------------
    async def save_connection(
        self,
        connection_id: str,
        owner_id: int,
        user_chat_id: int | None,
        is_enabled: bool,
        can_reply: bool,
    ) -> None:
        assert self._db is not None
        self.bind_owner(owner_id)
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO connections
                    (connection_id, owner_id, user_chat_id, is_enabled, can_reply, updated)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id) DO UPDATE SET
                    owner_id     = excluded.owner_id,
                    user_chat_id = excluded.user_chat_id,
                    is_enabled   = excluded.is_enabled,
                    can_reply    = excluded.can_reply,
                    updated      = excluded.updated
                """,
                (
                    connection_id,
                    owner_id,
                    user_chat_id,
                    int(is_enabled),
                    int(can_reply),
                    int(time.time()),
                ),
            )
            await self._db.commit()

    async def get_owner(self, connection_id: str) -> ConnectionOwner | None:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT owner_id, user_chat_id FROM connections WHERE connection_id = ?",
                (connection_id,),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        return ConnectionOwner(owner_id=row["owner_id"], user_chat_id=row["user_chat_id"])

    async def list_connections(self, owner_id: int) -> list[aiosqlite.Row]:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT * FROM connections WHERE owner_id = ? ORDER BY updated DESC",
                (owner_id,),
            )
            return list(await cur.fetchall())

    # --- Сообщения ---------------------------------------------------------
    async def save_message(self, msg: StoredMessage) -> None:
        assert self._db is not None
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO messages
                    (connection_id, chat_id, message_id, from_id, from_name,
                     chat_title, outgoing, text, media_type, file_id,
                     forward_from, media_path, date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(connection_id, chat_id, message_id) DO UPDATE SET
                    text         = excluded.text,
                    media_type   = excluded.media_type,
                    file_id      = excluded.file_id,
                    media_path   = COALESCE(excluded.media_path, messages.media_path),
                    from_id      = excluded.from_id,
                    from_name    = excluded.from_name,
                    chat_title   = excluded.chat_title,
                    forward_from = excluded.forward_from
                """,
                (
                    msg.connection_id,
                    msg.chat_id,
                    msg.message_id,
                    msg.from_id,
                    msg.from_name,
                    msg.chat_title,
                    int(msg.outgoing),
                    msg.text,
                    msg.media_type,
                    msg.file_id,
                    msg.forward_from,
                    msg.media_path,
                    msg.date,
                ),
            )
            await self._db.commit()

    @staticmethod
    def _row_to_message(row: aiosqlite.Row) -> StoredMessage:
        return StoredMessage(
            connection_id=row["connection_id"],
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            from_id=row["from_id"],
            from_name=row["from_name"],
            chat_title=row["chat_title"],
            outgoing=bool(row["outgoing"]),
            text=row["text"],
            media_type=row["media_type"],
            file_id=row["file_id"],
            date=row["date"],
            forward_from=row["forward_from"],
            media_path=row["media_path"],
        )

    @staticmethod
    def _like_pattern(query: str) -> str:
        escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    async def update_media_path(
        self, connection_id: str, chat_id: int, message_id: int, media_path: str
    ) -> None:
        assert self._db is not None
        async with self._lock:
            await self._db.execute(
                """
                UPDATE messages SET media_path = ?
                WHERE connection_id = ? AND chat_id = ? AND message_id = ?
                """,
                (media_path, connection_id, chat_id, message_id),
            )
            await self._db.commit()

    async def get_message(
        self,
        connection_id: str,
        chat_id: int,
        message_id: int,
        owner_id: int | None = None,
    ) -> StoredMessage | None:
        """Возвращает сохранённое сообщение строго в пределах владельца/подключения."""
        assert self._db is not None
        async with self._lock:
            if owner_id is not None:
                cur = await self._db.execute(
                    """
                    SELECT m.* FROM messages m
                    JOIN connections c ON c.connection_id = m.connection_id
                    WHERE c.owner_id = ? AND m.chat_id = ? AND m.message_id = ?
                    ORDER BY (m.connection_id = ?) DESC, m.date DESC
                    LIMIT 1
                    """,
                    (owner_id, chat_id, message_id, connection_id),
                )
            elif connection_id:
                cur = await self._db.execute(
                    """
                    SELECT * FROM messages
                    WHERE connection_id = ? AND chat_id = ? AND message_id = ?
                    """,
                    (connection_id, chat_id, message_id),
                )
            else:
                return None
            row = await cur.fetchone()
        return self._row_to_message(row) if row is not None else None

    async def search_messages(
        self, owner_id: int, query: str, limit: int = 20
    ) -> list[StoredMessage]:
        """Поиск по тексту сохранённых сообщений (регистронезависимо)."""
        assert self._db is not None
        pattern = self._like_pattern(query)
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT * FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                  AND text IS NOT NULL
                  AND pylower(text) LIKE pylower(?) ESCAPE '\\'
                ORDER BY date DESC
                LIMIT ?
                """,
                (owner_id, pattern, limit),
            )
            rows = await cur.fetchall()
        return [self._row_to_message(r) for r in rows]

    async def chat_messages(self, owner_id: int, chat_id: int) -> list[StoredMessage]:
        """Все сохранённые сообщения одного чата владельца (для экспорта при массовом удалении)."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT * FROM messages
                WHERE chat_id = ?
                  AND connection_id IN (
                      SELECT connection_id FROM connections WHERE owner_id = ?
                  )
                ORDER BY date, message_id
                """,
                (chat_id, owner_id),
            )
            rows = await cur.fetchall()
        return [self._row_to_message(r) for r in rows]

    async def count_chats(self, owner_id: int) -> int:
        """Число различных сохранённых диалогов владельца."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT COUNT(DISTINCT chat_id) AS c FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                """,
                (owner_id,),
            )
            row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def list_chats(
        self, owner_id: int, *, limit: int | None = 8, offset: int = 0
    ) -> tuple[list[ChatSummary], int]:
        """Список сохранённых диалогов владельца (от свежих к старым) и их общее число."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT COUNT(DISTINCT chat_id) AS c FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                """,
                (owner_id,),
            )
            total = int((await cur.fetchone())["c"])
            sql = """
                SELECT
                    m.chat_id,
                    (
                        SELECT m2.chat_title FROM messages m2
                        WHERE m2.chat_id = m.chat_id
                          AND m2.connection_id IN (
                              SELECT connection_id FROM connections WHERE owner_id = ?
                          )
                          AND m2.chat_title IS NOT NULL AND m2.chat_title != ''
                        ORDER BY m2.date DESC, m2.message_id DESC
                        LIMIT 1
                    ) AS title,
                    COUNT(*) AS msg_count,
                    SUM(CASE WHEN m.media_type IS NOT NULL THEN 1 ELSE 0 END) AS media_count,
                    MIN(m.date) AS first_date,
                    MAX(m.date) AS last_date
                FROM messages m
                WHERE m.connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                GROUP BY m.chat_id
                ORDER BY last_date DESC, m.chat_id ASC
                """
            params: tuple[int, ...]
            if limit is not None:
                sql += "LIMIT ? OFFSET ?"
                params = (owner_id, owner_id, limit, offset)
            else:
                params = (owner_id, owner_id)
            cur = await self._db.execute(sql, params)
            rows = await cur.fetchall()
        items = [
            ChatSummary(
                chat_id=int(r["chat_id"]),
                chat_title=str(r["title"] or r["chat_id"]),
                msg_count=int(r["msg_count"]),
                media_count=int(r["media_count"] or 0),
                first_date=int(r["first_date"] or 0),
                last_date=int(r["last_date"] or 0),
            )
            for r in rows
        ]
        return items, total

    async def get_chat_summary(self, owner_id: int, chat_id: int) -> ChatSummary | None:
        """Сводка по одному сохранённому диалогу владельца (None, если сообщений нет)."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT
                    COUNT(*) AS msg_count,
                    SUM(CASE WHEN media_type IS NOT NULL THEN 1 ELSE 0 END) AS media_count,
                    MIN(date) AS first_date,
                    MAX(date) AS last_date
                FROM messages
                WHERE chat_id = ?
                  AND connection_id IN (
                      SELECT connection_id FROM connections WHERE owner_id = ?
                  )
                """,
                (chat_id, owner_id),
            )
            row = await cur.fetchone()
            if row is None or int(row["msg_count"] or 0) == 0:
                return None
            t_cur = await self._db.execute(
                """
                SELECT chat_title FROM messages
                WHERE chat_id = ?
                  AND connection_id IN (
                      SELECT connection_id FROM connections WHERE owner_id = ?
                  )
                  AND chat_title IS NOT NULL AND chat_title != ''
                ORDER BY date DESC, message_id DESC
                LIMIT 1
                """,
                (chat_id, owner_id),
            )
            t_row = await t_cur.fetchone()
        title = str(t_row["chat_title"]) if t_row else str(chat_id)
        return ChatSummary(
            chat_id=chat_id,
            chat_title=title,
            msg_count=int(row["msg_count"]),
            media_count=int(row["media_count"] or 0),
            first_date=int(row["first_date"] or 0),
            last_date=int(row["last_date"] or 0),
        )

    # --- Каталог выгрузок (метаданные без хранения сообщений/медиа) ---------
    async def record_chat_export(
        self,
        *,
        owner_id: int,
        chat_id: int,
        chat_title: str,
        file_id: str,
        filename: str,
        msg_count: int,
        media_count: int,
        part_index: int = 1,
        part_total: int = 1,
        tg_msg_id: int | None = None,
        exported_at: int | None = None,
    ) -> None:
        """Сохраняет ссылку (file_id) на отправленный HTML-файл чата в Telegram."""
        assert self._db is not None
        ts = int(time.time()) if exported_at is None else exported_at
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO chat_exports
                    (owner_id, chat_id, chat_title, file_id, filename,
                     msg_count, media_count, part_index, part_total, tg_msg_id, exported_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    owner_id,
                    chat_id,
                    chat_title,
                    file_id,
                    filename,
                    msg_count,
                    media_count,
                    part_index,
                    part_total,
                    tg_msg_id,
                    ts,
                ),
            )
            await self._db.commit()

    @staticmethod
    def _row_to_chat_export(row: aiosqlite.Row) -> ChatExportRecord:
        return ChatExportRecord(
            id=int(row["id"]),
            owner_id=int(row["owner_id"]),
            chat_id=int(row["chat_id"]),
            chat_title=str(row["chat_title"]),
            file_id=str(row["file_id"]),
            filename=str(row["filename"]),
            msg_count=int(row["msg_count"] or 0),
            media_count=int(row["media_count"] or 0),
            part_index=int(row["part_index"] or 1),
            part_total=int(row["part_total"] or 1),
            tg_msg_id=int(row["tg_msg_id"]) if row["tg_msg_id"] is not None else None,
            exported_at=int(row["exported_at"] or 0),
        )

    async def list_chat_exports(
        self, owner_id: int, chat_id: int, *, limit: int = 6, offset: int = 0
    ) -> tuple[list[ChatExportRecord], int]:
        """Выгрузки одного чата (свежие сверху) и их общее число."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT COUNT(*) AS c FROM chat_exports WHERE owner_id = ? AND chat_id = ?",
                (owner_id, chat_id),
            )
            total = int((await cur.fetchone())["c"])
            cur = await self._db.execute(
                """
                SELECT * FROM chat_exports
                WHERE owner_id = ? AND chat_id = ?
                ORDER BY exported_at DESC, part_index ASC, id DESC
                LIMIT ? OFFSET ?
                """,
                (owner_id, chat_id, limit, offset),
            )
            rows = await cur.fetchall()
        return [self._row_to_chat_export(r) for r in rows], total

    async def get_chat_export(self, owner_id: int, export_id: int) -> ChatExportRecord | None:
        """Одна запись каталога выгрузок строго в пределах owner_id."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT * FROM chat_exports WHERE id = ? AND owner_id = ?",
                (export_id, owner_id),
            )
            row = await cur.fetchone()
        return self._row_to_chat_export(row) if row is not None else None

    async def _build_catalog_chat_unlocked(
        self, owner_id: int, chat_id: int
    ) -> CatalogChat | None:
        assert self._db is not None
        cur = await self._db.execute(
            """
            SELECT
                COUNT(*) AS msg_count,
                SUM(CASE WHEN media_type IS NOT NULL THEN 1 ELSE 0 END) AS media_count,
                MIN(date) AS first_date,
                MAX(date) AS last_date
            FROM messages
            WHERE chat_id = ?
              AND connection_id IN (
                  SELECT connection_id FROM connections WHERE owner_id = ?
              )
            """,
            (chat_id, owner_id),
        )
        m_row = await cur.fetchone()
        msg_count = int(m_row["msg_count"] or 0) if m_row else 0
        media_count = int(m_row["media_count"] or 0) if m_row else 0
        first_date = int(m_row["first_date"] or 0) if m_row else 0
        last_date = int(m_row["last_date"] or 0) if m_row else 0

        live_title = ""
        if msg_count > 0:
            t_cur = await self._db.execute(
                """
                SELECT chat_title FROM messages
                WHERE chat_id = ?
                  AND connection_id IN (
                      SELECT connection_id FROM connections WHERE owner_id = ?
                  )
                  AND chat_title IS NOT NULL AND chat_title != ''
                ORDER BY date DESC, message_id DESC
                LIMIT 1
                """,
                (chat_id, owner_id),
            )
            t_row = await t_cur.fetchone()
            if t_row is not None:
                live_title = str(t_row["chat_title"])

        cur = await self._db.execute(
            """
            SELECT COUNT(*) AS cnt, MAX(exported_at) AS last_ts
            FROM chat_exports
            WHERE owner_id = ? AND chat_id = ?
            """,
            (owner_id, chat_id),
        )
        a_row = await cur.fetchone()
        archive_count = int(a_row["cnt"] or 0) if a_row else 0
        last_exported_at = int(a_row["last_ts"] or 0) if a_row else 0

        if msg_count == 0 and archive_count == 0:
            return None

        archive_title = ""
        if archive_count > 0:
            at_cur = await self._db.execute(
                """
                SELECT chat_title FROM chat_exports
                WHERE owner_id = ? AND chat_id = ?
                  AND chat_title IS NOT NULL AND chat_title != ''
                ORDER BY exported_at DESC, id DESC
                LIMIT 1
                """,
                (owner_id, chat_id),
            )
            at_row = await at_cur.fetchone()
            if at_row is not None:
                archive_title = str(at_row["chat_title"])

        return CatalogChat(
            chat_id=chat_id,
            chat_title=live_title or archive_title or str(chat_id),
            msg_count=msg_count,
            media_count=media_count,
            first_date=first_date,
            last_date=last_date,
            archive_count=archive_count,
            last_exported_at=last_exported_at,
        )

    async def list_catalog_chats(
        self, owner_id: int, *, limit: int = 8, offset: int = 0
    ) -> tuple[list[CatalogChat], int]:
        """Объединённый список чатов: невыгруженные сообщения на сервере + выгрузки в Telegram."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT COUNT(DISTINCT chat_id) AS c FROM (
                    SELECT chat_id FROM messages
                    WHERE connection_id IN (
                        SELECT connection_id FROM connections WHERE owner_id = ?
                    )
                    UNION
                    SELECT chat_id FROM chat_exports WHERE owner_id = ?
                )
                """,
                (owner_id, owner_id),
            )
            total = int((await cur.fetchone())["c"])
            cur = await self._db.execute(
                """
                SELECT u.chat_id, MAX(u.last_activity) AS last_activity
                FROM (
                    SELECT chat_id, MAX(date) AS last_activity
                    FROM messages
                    WHERE connection_id IN (
                        SELECT connection_id FROM connections WHERE owner_id = ?
                    )
                    GROUP BY chat_id
                    UNION ALL
                    SELECT chat_id, MAX(exported_at) AS last_activity
                    FROM chat_exports
                    WHERE owner_id = ?
                    GROUP BY chat_id
                ) u
                GROUP BY u.chat_id
                ORDER BY last_activity DESC, u.chat_id ASC
                LIMIT ? OFFSET ?
                """,
                (owner_id, owner_id, limit, offset),
            )
            chat_ids = [int(r["chat_id"]) for r in await cur.fetchall()]
            items: list[CatalogChat] = []
            for cid in chat_ids:
                item = await self._build_catalog_chat_unlocked(owner_id, cid)
                if item is not None:
                    items.append(item)
        return items, total

    async def get_catalog_chat(self, owner_id: int, chat_id: int) -> CatalogChat | None:
        """Сводка по диалогу (живые сообщения на сервере + архивные выгрузки в Telegram)."""
        assert self._db is not None
        async with self._lock:
            return await self._build_catalog_chat_unlocked(owner_id, chat_id)

    async def all_messages(self, owner_id: int) -> list[StoredMessage]:
        """Все сохранённые сообщения владельца для экспорта (по чату, затем по времени)."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT * FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                ORDER BY COALESCE(chat_title, ''), chat_id, date, message_id
                """,
                (owner_id,),
            )
            rows = await cur.fetchall()
        return [self._row_to_message(r) for r in rows]

    def db_size_bytes(self) -> int:
        try:
            return os.path.getsize(self.path)
        except OSError:
            return 0

    async def distinct_owners(self) -> list[int]:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute("SELECT DISTINCT owner_id FROM connections")
            return [row["owner_id"] for row in await cur.fetchall()]

    async def purge_owner_messages(
        self,
        owner_id: int,
        keys: list[tuple[str, int, int]] | None = None,
        *,
        drop_empty_connections: bool = False,
        vacuum: bool = True,
    ) -> tuple[int, int, int]:
        """Удаляет сообщения только указанного owner_id (и опционально его подключения).

        Если передан keys — удаляются только сообщения из снимка экспорта, чтобы
        не потерять сообщения, пришедшие во время формирования/отправки файла.
        Возвращает (удалено сообщений, удалено подключений, освобождено байт).
        """
        assert self._db is not None
        if keys is not None and not keys:
            return 0, 0, 0

        size_before = self.db_size_bytes()
        deleted_msgs = 0
        deleted_conns = 0
        safe_media_paths: list[str] = []
        owner_conn_ids: list[str] = []
        should_sweep = False
        include_unprefixed = False

        async with self._lock:
            cur = await self._db.execute(
                "SELECT connection_id FROM connections WHERE owner_id = ?",
                (owner_id,),
            )
            owner_conn_ids = [r["connection_id"] for r in await cur.fetchall()]

            if keys is not None:
                await self._db.execute(
                    """
                    CREATE TEMP TABLE IF NOT EXISTS _purge_keys (
                        connection_id TEXT NOT NULL,
                        chat_id       INTEGER NOT NULL,
                        message_id    INTEGER NOT NULL,
                        PRIMARY KEY (connection_id, chat_id, message_id)
                    )
                    """
                )
                await self._db.execute("DELETE FROM _purge_keys")
                await self._db.executemany(
                    "INSERT OR IGNORE INTO _purge_keys (connection_id, chat_id, message_id) "
                    "VALUES (?, ?, ?)",
                    keys,
                )
                cur = await self._db.execute(
                    """
                    SELECT DISTINCT m.media_path FROM messages m
                    JOIN _purge_keys k
                      ON m.connection_id = k.connection_id
                     AND m.chat_id = k.chat_id
                     AND m.message_id = k.message_id
                    WHERE m.connection_id IN (
                        SELECT connection_id FROM connections WHERE owner_id = ?
                    )
                      AND m.media_path IS NOT NULL
                    """,
                    (owner_id,),
                )
                candidate_paths = [r["media_path"] for r in await cur.fetchall()]
                cur = await self._db.execute(
                    """
                    DELETE FROM messages
                    WHERE connection_id IN (
                        SELECT connection_id FROM connections WHERE owner_id = ?
                    )
                      AND EXISTS (
                          SELECT 1 FROM _purge_keys k
                          WHERE k.connection_id = messages.connection_id
                            AND k.chat_id = messages.chat_id
                            AND k.message_id = messages.message_id
                      )
                    """,
                    (owner_id,),
                )
                deleted_msgs = cur.rowcount if cur.rowcount >= 0 else 0
                await self._db.execute("DELETE FROM _purge_keys")
            else:
                cur = await self._db.execute(
                    """
                    SELECT DISTINCT media_path FROM messages
                    WHERE connection_id IN (
                        SELECT connection_id FROM connections WHERE owner_id = ?
                    )
                      AND media_path IS NOT NULL
                    """,
                    (owner_id,),
                )
                candidate_paths = [r["media_path"] for r in await cur.fetchall()]
                cur = await self._db.execute(
                    """
                    DELETE FROM messages
                    WHERE connection_id IN (
                        SELECT connection_id FROM connections WHERE owner_id = ?
                    )
                    """,
                    (owner_id,),
                )
                deleted_msgs = cur.rowcount if cur.rowcount >= 0 else 0

            cur = await self._db.execute(
                """
                SELECT COUNT(*) AS c FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                """,
                (owner_id,),
            )
            remaining = int((await cur.fetchone())["c"])

            if drop_empty_connections and remaining == 0:
                cur = await self._db.execute(
                    "DELETE FROM connections WHERE owner_id = ?",
                    (owner_id,),
                )
                deleted_conns = cur.rowcount if cur.rowcount >= 0 else 0
                cur = await self._db.execute(
                    "SELECT COUNT(DISTINCT owner_id) AS c FROM connections WHERE owner_id != ?",
                    (owner_id,),
                )
                other_owners = int((await cur.fetchone())["c"])
                should_sweep = True
                include_unprefixed = other_owners == 0

            safe_media_paths = await self._filter_unreferenced_media(candidate_paths)

            await self._db.commit()
            remove_media_files(safe_media_paths)
            if should_sweep:
                sweep_media_dir(owner_conn_ids, include_unprefixed=include_unprefixed)

            if vacuum:
                await self._try_vacuum()
            size_after = self.db_size_bytes()

        return deleted_msgs, deleted_conns, max(0, size_before - size_after)

    async def cleanup_empty_owner_after_export(self, owner_id: int) -> tuple[int, int]:
        """После пакетной очистки чатов: удаляет подключения, если сообщений не осталось, и сжимает БД.

        Возвращает (удалено подключений, освобождено байт от VACUUM).
        """
        assert self._db is not None
        size_before = self.db_size_bytes()
        deleted_conns = 0
        owner_conn_ids: list[str] = []
        should_sweep = False
        include_unprefixed = False

        async with self._lock:
            cur = await self._db.execute(
                "SELECT connection_id FROM connections WHERE owner_id = ?",
                (owner_id,),
            )
            owner_conn_ids = [r["connection_id"] for r in await cur.fetchall()]
            cur = await self._db.execute(
                """
                SELECT COUNT(*) AS c FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                """,
                (owner_id,),
            )
            remaining = int((await cur.fetchone())["c"])
            if remaining == 0:
                cur = await self._db.execute(
                    "DELETE FROM connections WHERE owner_id = ?",
                    (owner_id,),
                )
                deleted_conns = cur.rowcount if cur.rowcount >= 0 else 0
                cur = await self._db.execute(
                    "SELECT COUNT(DISTINCT owner_id) AS c FROM connections WHERE owner_id != ?",
                    (owner_id,),
                )
                other_owners = int((await cur.fetchone())["c"])
                should_sweep = True
                include_unprefixed = other_owners == 0
                await self._db.commit()

            if should_sweep:
                sweep_media_dir(owner_conn_ids, include_unprefixed=include_unprefixed)
            await self._try_vacuum()
            size_after = self.db_size_bytes()

        return deleted_conns, max(0, size_before - size_after)

    async def _filter_unreferenced_media(self, candidate_paths: list[str]) -> list[str]:
        """Возвращает только те пути, на которые больше нет ссылок в БД."""
        if not candidate_paths:
            return []
        assert self._db is not None
        await self._db.execute(
            "CREATE TEMP TABLE IF NOT EXISTS _check_media (path TEXT PRIMARY KEY)"
        )
        await self._db.execute("DELETE FROM _check_media")
        await self._db.executemany(
            "INSERT OR IGNORE INTO _check_media (path) VALUES (?)",
            [(p,) for p in candidate_paths],
        )
        cur = await self._db.execute(
            """
            SELECT c.path FROM _check_media c
            WHERE NOT EXISTS (SELECT 1 FROM messages m WHERE m.media_path = c.path)
              AND NOT EXISTS (SELECT 1 FROM group_messages g WHERE g.media_path = c.path)
            """
        )
        safe = [r["path"] for r in await cur.fetchall()]
        await self._db.execute("DELETE FROM _check_media")
        return safe

    async def _try_vacuum(self) -> None:
        assert self._db is not None
        try:
            await self._db.execute("VACUUM")
            await self._db.commit()
        except Exception as exc:
            logger.warning("Не удалось сжать БД (VACUUM): %s", exc)

    async def clear_messages(
        self, owner_id: int, keys: list[tuple[str, int, int]] | None = None
    ) -> tuple[int, int]:
        """Удаляет сообщения владельца, но ОСТАВЛЯЕТ подключение. Сжимает БД.

        Для авто-обслуживания: освобождает место, бот продолжает работать без
        переподключения. Возвращает (удалено сообщений, освобождено байт).
        """
        deleted_msgs, _, freed = await self.purge_owner_messages(
            owner_id, keys=keys, drop_empty_connections=False
        )
        return deleted_msgs, freed

    async def count_messages(self, owner_id: int) -> int:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT COUNT(*) AS c FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                """,
                (owner_id,),
            )
            row = await cur.fetchone()
        return int(row["c"]) if row else 0

    # --- Пользователи и группы ---------------------------------------------
    async def record_known_user(self, user_id: int) -> None:
        if user_id <= 0 or user_id in self._known_users:
            return
        assert self._db is not None
        self._known_users.add(user_id)
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO known_users (user_id, updated) VALUES (?, ?)
                ON CONFLICT(user_id) DO UPDATE SET updated = excluded.updated
                """,
                (user_id, int(time.time())),
            )
            await self._db.commit()

    async def upsert_group(
        self,
        chat_id: int,
        title: str | None,
        *,
        sponsor_id: int | None,
        is_active: bool,
        added_by: int | None = None,
    ) -> None:
        assert self._db is not None
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO groups (chat_id, title, sponsor_id, is_active, added_by, updated)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    title      = COALESCE(excluded.title, groups.title),
                    sponsor_id = excluded.sponsor_id,
                    is_active  = excluded.is_active,
                    added_by   = COALESCE(excluded.added_by, groups.added_by),
                    updated    = excluded.updated
                """,
                (chat_id, title, sponsor_id, int(is_active), added_by, int(time.time())),
            )
            await self._db.commit()

    async def get_group(self, chat_id: int) -> GroupRecord | None:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute("SELECT * FROM groups WHERE chat_id = ?", (chat_id,))
            row = await cur.fetchone()
        if row is None:
            return None
        return GroupRecord(
            chat_id=int(row["chat_id"]),
            title=row["title"],
            sponsor_id=row["sponsor_id"],
            is_active=bool(row["is_active"]),
            added_by=row["added_by"],
            updated=int(row["updated"]),
        )

    async def set_group_active(
        self, chat_id: int, active: bool, sponsor_id: int | None = None
    ) -> None:
        assert self._db is not None
        now = int(time.time())
        async with self._lock:
            if not active:
                await self._db.execute(
                    "UPDATE groups SET is_active = 0, sponsor_id = NULL, updated = ? WHERE chat_id = ?",
                    (now, chat_id),
                )
            elif sponsor_id is not None:
                await self._db.execute(
                    "UPDATE groups SET is_active = 1, sponsor_id = ?, updated = ? WHERE chat_id = ?",
                    (sponsor_id, now, chat_id),
                )
            else:
                await self._db.execute(
                    "UPDATE groups SET is_active = 1, updated = ? WHERE chat_id = ?",
                    (now, chat_id),
                )
            await self._db.commit()

    async def active_group_ids(self) -> list[int]:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT chat_id FROM groups WHERE is_active = 1 ORDER BY updated DESC"
            )
            return [int(r["chat_id"]) for r in await cur.fetchall()]

    async def record_group_member(self, chat_id: int, user_id: int) -> None:
        if user_id <= 0:
            return
        await self.record_known_user(user_id)
        key = (chat_id, user_id)
        if key in self._group_members_seen:
            return
        assert self._db is not None
        self._group_members_seen.add(key)
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO group_members (chat_id, user_id, last_seen)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET last_seen = excluded.last_seen
                """,
                (chat_id, user_id, int(time.time())),
            )
            await self._db.commit()

    async def remove_group_member(self, chat_id: int, user_id: int) -> None:
        self._group_members_seen.discard((chat_id, user_id))
        assert self._db is not None
        async with self._lock:
            await self._db.execute(
                "DELETE FROM group_members WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            await self._db.commit()

    async def group_candidates(self, chat_id: int) -> list[int]:
        """ID известных участников группы и всех известных пользователей бота."""
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT user_id FROM group_members WHERE chat_id = ?
                UNION
                SELECT added_by AS user_id FROM groups WHERE chat_id = ? AND added_by IS NOT NULL
                UNION
                SELECT owner_id AS user_id FROM connections
                UNION
                SELECT user_id FROM known_users
                """,
                (chat_id, chat_id),
            )
            rows = await cur.fetchall()
        return [int(r["user_id"]) for r in rows if r["user_id"]]

    @staticmethod
    def _row_to_group_message(row: aiosqlite.Row) -> StoredMessage:
        chat_id = int(row["chat_id"])
        return StoredMessage(
            connection_id=f"group:{chat_id}",
            chat_id=chat_id,
            message_id=int(row["message_id"]),
            from_id=row["from_id"],
            from_name=row["from_name"],
            chat_title=row["chat_title"],
            outgoing=False,
            text=row["text"],
            media_type=row["media_type"],
            file_id=row["file_id"],
            date=int(row["date"]),
            forward_from=row["forward_from"],
            media_path=row["media_path"],
        )

    async def save_group_message(self, msg: StoredMessage) -> None:
        assert self._db is not None
        async with self._lock:
            await self._db.execute(
                """
                INSERT INTO group_messages
                    (chat_id, message_id, from_id, from_name, chat_title,
                     text, media_type, file_id, forward_from, media_path, date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    text         = excluded.text,
                    media_type   = excluded.media_type,
                    file_id      = excluded.file_id,
                    media_path   = COALESCE(excluded.media_path, group_messages.media_path),
                    from_id      = COALESCE(excluded.from_id, group_messages.from_id),
                    from_name    = excluded.from_name,
                    chat_title   = excluded.chat_title,
                    forward_from = COALESCE(excluded.forward_from, group_messages.forward_from)
                """,
                (
                    msg.chat_id,
                    msg.message_id,
                    msg.from_id,
                    msg.from_name,
                    msg.chat_title,
                    msg.text,
                    msg.media_type,
                    msg.file_id,
                    msg.forward_from,
                    msg.media_path,
                    msg.date,
                ),
            )
            await self._db.commit()

    async def update_group_media_path(
        self, chat_id: int, message_id: int, media_path: str
    ) -> None:
        assert self._db is not None
        async with self._lock:
            await self._db.execute(
                """
                UPDATE group_messages SET media_path = ?
                WHERE chat_id = ? AND message_id = ?
                """,
                (media_path, chat_id, message_id),
            )
            await self._db.commit()

    async def get_group_message(self, chat_id: int, message_id: int) -> StoredMessage | None:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT * FROM group_messages WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            )
            row = await cur.fetchone()
        return self._row_to_group_message(row) if row is not None else None

    async def search_group_messages(
        self, chat_id: int, query: str, limit: int = 20
    ) -> list[StoredMessage]:
        assert self._db is not None
        pattern = self._like_pattern(query)
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT * FROM group_messages
                WHERE chat_id = ?
                  AND text IS NOT NULL
                  AND pylower(text) LIKE pylower(?) ESCAPE '\\'
                ORDER BY date DESC
                LIMIT ?
                """,
                (chat_id, pattern, limit),
            )
            rows = await cur.fetchall()
        return [self._row_to_group_message(r) for r in rows]

    async def all_group_messages(self, chat_id: int) -> list[StoredMessage]:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT * FROM group_messages WHERE chat_id = ? ORDER BY date, message_id",
                (chat_id,),
            )
            rows = await cur.fetchall()
        return [self._row_to_group_message(r) for r in rows]

    async def count_group_messages(self, chat_id: int) -> int:
        assert self._db is not None
        async with self._lock:
            cur = await self._db.execute(
                "SELECT COUNT(*) AS c FROM group_messages WHERE chat_id = ?",
                (chat_id,),
            )
            row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def purge_group_messages(
        self, chat_id: int, keys: list[tuple[str, int, int]] | None = None
    ) -> tuple[int, int]:
        """Удаляет сообщения конкретной группы (или снимок) и её медиафайлы."""
        assert self._db is not None
        msg_ids = [mid for _, cid, mid in keys if cid == chat_id] if keys is not None else None
        if keys is not None and not msg_ids:
            return 0, 0

        size_before = self.db_size_bytes()
        deleted_msgs = 0
        async with self._lock:
            if msg_ids is not None:
                await self._db.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS _purge_grp_ids (message_id INTEGER PRIMARY KEY)"
                )
                await self._db.execute("DELETE FROM _purge_grp_ids")
                await self._db.executemany(
                    "INSERT OR IGNORE INTO _purge_grp_ids (message_id) VALUES (?)",
                    [(mid,) for mid in msg_ids],
                )
                cur = await self._db.execute(
                    """
                    SELECT DISTINCT media_path FROM group_messages
                    WHERE chat_id = ?
                      AND media_path IS NOT NULL
                      AND message_id IN (SELECT message_id FROM _purge_grp_ids)
                    """,
                    (chat_id,),
                )
                candidate_paths = [r["media_path"] for r in await cur.fetchall()]
                cur = await self._db.execute(
                    """
                    DELETE FROM group_messages
                    WHERE chat_id = ?
                      AND message_id IN (SELECT message_id FROM _purge_grp_ids)
                    """,
                    (chat_id,),
                )
                deleted_msgs = cur.rowcount if cur.rowcount >= 0 else 0
                await self._db.execute("DELETE FROM _purge_grp_ids")
            else:
                cur = await self._db.execute(
                    """
                    SELECT DISTINCT media_path FROM group_messages
                    WHERE chat_id = ? AND media_path IS NOT NULL
                    """,
                    (chat_id,),
                )
                candidate_paths = [r["media_path"] for r in await cur.fetchall()]
                cur = await self._db.execute(
                    "DELETE FROM group_messages WHERE chat_id = ?", (chat_id,)
                )
                deleted_msgs = cur.rowcount if cur.rowcount >= 0 else 0

            cur = await self._db.execute(
                "SELECT COUNT(*) AS c FROM group_messages WHERE chat_id = ?", (chat_id,)
            )
            remaining = int((await cur.fetchone())["c"])
            safe_media_paths = await self._filter_unreferenced_media(candidate_paths)

            await self._db.commit()
            remove_media_files(safe_media_paths)
            if remaining == 0:
                sweep_media_dir([f"group:{chat_id}"], include_unprefixed=False)

            await self._try_vacuum()
            size_after = self.db_size_bytes()

        return deleted_msgs, max(0, size_before - size_after)
