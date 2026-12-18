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


class Database:
    def __init__(self, path: str) -> None:
        self.path = path
        self._db: aiosqlite.Connection | None = None
        self._lock = Lock()
        self._bound_owner: int | None = None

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
        pattern = f"%{query}%"
        async with self._lock:
            cur = await self._db.execute(
                """
                SELECT * FROM messages
                WHERE connection_id IN (
                    SELECT connection_id FROM connections WHERE owner_id = ?
                )
                  AND text IS NOT NULL
                  AND pylower(text) LIKE pylower(?)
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
                ORDER BY chat_title, date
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

            if candidate_paths:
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
                    WHERE NOT EXISTS (
                        SELECT 1 FROM messages m WHERE m.media_path = c.path
                    )
                    """
                )
                safe_media_paths = [r["path"] for r in await cur.fetchall()]
                await self._db.execute("DELETE FROM _check_media")

            await self._db.commit()
            remove_media_files(safe_media_paths)
            if should_sweep:
                sweep_media_dir(owner_conn_ids, include_unprefixed=include_unprefixed)

            # VACUUM нельзя внутри транзакции — после commit() она закрыта.
            try:
                await self._db.execute("VACUUM")
                await self._db.commit()
            except Exception as exc:
                logger.warning("Не удалось сжать БД (VACUUM): %s", exc)
            size_after = self.db_size_bytes()

        return deleted_msgs, deleted_conns, max(0, size_before - size_after)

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
