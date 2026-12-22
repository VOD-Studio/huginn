"""SQLite storage. Everything runs on the event loop thread, so one connection is enough."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from .spec import Range
from .transcript import ChatLine

SCHEMA = """
CREATE TABLE IF NOT EXISTS command_menus (
    owner_id INTEGER PRIMARY KEY,
    commands TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    added_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    thread_id INTEGER,
    date INTEGER NOT NULL,
    sender_key TEXT NOT NULL,
    reply_to INTEGER,
    text TEXT NOT NULL,
    image_file_id TEXT,
    PRIMARY KEY (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS messages_by_date ON messages (chat_id, date);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    date INTEGER NOT NULL,
    sender_key TEXT NOT NULL,
    text TEXT NOT NULL,
    image_file_id TEXT
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at INTEGER NOT NULL,
    source TEXT NOT NULL,
    material TEXT NOT NULL,
    images TEXT
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    labels TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    issue_url TEXT,
    tg_message_id INTEGER,
    tg_chat_id INTEGER,
    tg_thread_id INTEGER,
    creator_id INTEGER,
    quoted_image_id TEXT
);
CREATE INDEX IF NOT EXISTS drafts_by_message ON drafts (tg_message_id);
CREATE TABLE IF NOT EXISTS issue_subscriptions (
    repo TEXT NOT NULL,
    number INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    state TEXT,
    updated_at TEXT,
    comments INTEGER,
    last_comment INTEGER,
    PRIMARY KEY (repo, number, user_id)
);
"""


@dataclass(frozen=True)
class ChatInfo:
    chat_id: int
    title: str
    count: int
    oldest: int | None


@dataclass(frozen=True)
class Draft:
    id: int
    job_id: int
    title: str
    body: str
    labels: list[str]
    status: str
    issue_url: str | None
    tg_message_id: int | None
    tg_chat_id: int | None = None
    tg_thread_id: int | None = None
    creator_id: int | None = None
    quoted_image_id: str | None = None


@dataclass(frozen=True)
class IssueCursor:
    state: str
    updated_at: str
    comments: int
    last_comment: int


class Store:
    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        migrations = (
            ("messages", "image_file_id", "TEXT"),
            ("inbox", "image_file_id", "TEXT"),
            ("jobs", "images", "TEXT"),
            ("drafts", "tg_chat_id", "INTEGER"),
            ("drafts", "tg_thread_id", "INTEGER"),
            ("drafts", "creator_id", "INTEGER"),
            ("drafts", "quoted_image_id", "TEXT"),
        )
        for table, column, col_type in migrations:
            cols = {row["name"] for row in self.db.execute(f"PRAGMA table_info({table})")}
            if column not in cols:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
        self.db.execute("CREATE INDEX IF NOT EXISTS drafts_by_chat_message ON drafts (tg_chat_id, tg_message_id)")
        # Keep ownership independent of drafts, which are pruned along with their jobs.
        if not self.db.execute("PRAGMA table_info(issue_owners)").fetchone():
            with self.db:
                self.db.execute("BEGIN")
                self.db.execute("CREATE TABLE issue_owners (issue_url TEXT PRIMARY KEY NOT NULL, creator_id INTEGER NOT NULL)")
                self.db.execute(
                    "INSERT INTO issue_owners (issue_url, creator_id) "
                    "SELECT issue_url, creator_id FROM drafts "
                    "WHERE status = 'created' AND issue_url <> '' AND creator_id IS NOT NULL "
                    "ORDER BY id ON CONFLICT (issue_url) DO NOTHING"
                )

    def for_admin(self, user_id: int) -> Store:
        """Private inbox, jobs and drafts. The original account keeps its existing database."""
        if self.path == ":memory:":
            return Store(":memory:")
        return Store(f"{self.path}.admin-{user_id}.db")

    def close(self) -> None:
        self.db.close()

    def command_menu(self, owner_id: int) -> list[str] | None:
        row = self.db.execute("SELECT commands FROM command_menus WHERE owner_id = ?", (owner_id,)).fetchone()
        return json.loads(row["commands"]) if row else None

    def set_command_menu(self, owner_id: int, commands: list[str] | None) -> None:
        if commands is None:
            self.db.execute("DELETE FROM command_menus WHERE owner_id = ?", (owner_id,))
        else:
            self.db.execute(
                "INSERT OR REPLACE INTO command_menus VALUES (?, ?)", (owner_id, json.dumps(commands))
            )

    # chats

    def enable_chat(self, chat_id: int, title: str) -> None:
        self.db.execute(
            "INSERT INTO chats (chat_id, title, enabled, added_at) VALUES (?, ?, 1, ?) "
            "ON CONFLICT (chat_id) DO UPDATE SET title = excluded.title, enabled = 1",
            (chat_id, title, int(time.time())),
        )

    def disable_chat(self, chat_id: int) -> None:
        self.db.execute("UPDATE chats SET enabled = 0 WHERE chat_id = ?", (chat_id,))

    def is_enabled(self, chat_id: int) -> bool:
        row = self.db.execute("SELECT enabled FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return bool(row and row["enabled"])

    def set_title(self, chat_id: int, title: str) -> None:
        self.db.execute("UPDATE chats SET title = ? WHERE chat_id = ?", (title, chat_id))

    def chat_title(self, chat_id: int) -> str | None:
        row = self.db.execute("SELECT title FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        return row["title"] if row else None

    def enabled_chats(self) -> list[ChatInfo]:
        rows = self.db.execute(
            "SELECT c.chat_id, c.title, COUNT(m.message_id) AS count, MIN(m.date) AS oldest "
            "FROM chats c LEFT JOIN messages m ON m.chat_id = c.chat_id "
            "WHERE c.enabled = 1 GROUP BY c.chat_id ORDER BY c.added_at"
        ).fetchall()
        return [ChatInfo(r["chat_id"], r["title"], r["count"], r["oldest"]) for r in rows]

    def migrate_chat(self, old_id: int, new_id: int) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("DELETE FROM chats WHERE chat_id = ?", (new_id,))
            self.db.execute("UPDATE chats SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
            self.db.execute("UPDATE OR IGNORE messages SET chat_id = ? WHERE chat_id = ?", (new_id, old_id))
            self.db.execute("DELETE FROM messages WHERE chat_id = ?", (old_id,))
            self.db.execute("UPDATE drafts SET tg_chat_id = ? WHERE tg_chat_id = ?", (new_id, old_id))

    # group messages

    def add_message(self, chat_id: int, line: ChatLine, thread_id: int | None = None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO messages (chat_id, message_id, thread_id, date, sender_key, reply_to, text, image_file_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, line.message_id, thread_id, line.date, line.sender_key, line.reply_to, line.text, line.image_file_id),
        )

    def fetch_messages(self, chat_id: int, rng: Range, thread_id: int | None = None) -> list[ChatLine]:
        where = ["chat_id = ?"]
        args: list[object] = [chat_id]
        if rng.since is not None:
            where.append("date >= ?")
            args.append(rng.since)
        if rng.from_message_id is not None:
            where.append("message_id >= ?")
            args.append(rng.from_message_id)
        if thread_id is not None:
            where.append("thread_id = ?")
            args.append(thread_id)
        args.append(rng.count)
        rows = self.db.execute(
            f"SELECT message_id, date, sender_key, reply_to, text, image_file_id FROM messages WHERE {' AND '.join(where)} "
            "ORDER BY date DESC, message_id DESC LIMIT ?",
            args,
        ).fetchall()
        return [
            ChatLine(r["message_id"], r["date"], r["sender_key"], r["reply_to"], r["text"], r["image_file_id"])
            for r in reversed(rows)
        ]

    # inbox (messages forwarded to the bot in private)

    def add_inbox(self, date: int, sender_key: str, text: str, image_file_id: str | None = None) -> int:
        cur = self.db.execute(
            "INSERT INTO inbox (date, sender_key, text, image_file_id) VALUES (?, ?, ?, ?)",
            (date, sender_key, text, image_file_id),
        )
        return cur.lastrowid

    def inbox(self) -> list[ChatLine]:
        rows = self.db.execute(
            "SELECT id, date, sender_key, text, image_file_id FROM inbox ORDER BY date, id"
        ).fetchall()
        return [ChatLine(r["id"], r["date"], r["sender_key"], None, r["text"], r["image_file_id"]) for r in rows]

    def inbox_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0]

    def clear_inbox(self, up_to_id: int | None = None) -> int:
        if up_to_id is None:
            return self.db.execute("DELETE FROM inbox").rowcount
        return self.db.execute("DELETE FROM inbox WHERE id <= ?", (up_to_id,)).rowcount

    # jobs and drafts

    def add_job(self, source: str, material: str, images: list[tuple[int, str]] | None = None) -> int:
        encoded = json.dumps([[mid, fid] for mid, fid in images]) if images else None
        cur = self.db.execute(
            "INSERT INTO jobs (created_at, source, material, images) VALUES (?, ?, ?, ?)",
            (int(time.time()), source, material, encoded),
        )
        return cur.lastrowid

    def job_material(self, job_id: int) -> str:
        row = self.db.execute("SELECT material FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return row["material"] if row else ""

    def job_images(self, job_id: int) -> list[tuple[int, str]]:
        row = self.db.execute("SELECT images FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row or not row["images"]:
            return []
        return [(int(mid), str(fid)) for mid, fid in json.loads(row["images"])]

    def add_draft(
        self,
        job_id: int,
        title: str,
        body: str,
        labels: list[str],
        *,
        tg_chat_id: int | None = None,
        tg_thread_id: int | None = None,
        creator_id: int | None = None,
        quoted_image_id: str | None = None,
    ) -> Draft:
        cur = self.db.execute(
            "INSERT INTO drafts (job_id, created_at, title, body, labels, tg_chat_id, tg_thread_id, creator_id, "
            "quoted_image_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (job_id, int(time.time()), title, body, json.dumps(labels), tg_chat_id, tg_thread_id, creator_id,
             quoted_image_id),
        )
        return self.get_draft(cur.lastrowid)

    def _draft(self, row: sqlite3.Row | None) -> Draft | None:
        if row is None:
            return None
        return Draft(
            row["id"], row["job_id"], row["title"], row["body"], json.loads(row["labels"]),
            row["status"], row["issue_url"], row["tg_message_id"],
            row["tg_chat_id"], row["tg_thread_id"], row["creator_id"], row["quoted_image_id"],
        )

    def get_draft(self, draft_id: int) -> Draft | None:
        return self._draft(self.db.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone())

    def draft_by_message(
        self,
        tg_message_id: int,
        *,
        tg_chat_id: int | None = None,
        include_legacy: bool = False,
    ) -> Draft | None:
        if tg_chat_id is None:
            row = self.db.execute("SELECT * FROM drafts WHERE tg_message_id = ?", (tg_message_id,)).fetchone()
        elif include_legacy:
            row = self.db.execute(
                "SELECT * FROM drafts WHERE tg_message_id = ? AND (tg_chat_id = ? OR tg_chat_id IS NULL)",
                (tg_message_id, tg_chat_id),
            ).fetchone()
        else:
            row = self.db.execute(
                "SELECT * FROM drafts WHERE tg_message_id = ? AND tg_chat_id = ?",
                (tg_message_id, tg_chat_id),
            ).fetchone()
        return self._draft(row)

    def set_draft_message(self, draft_id: int, tg_message_id: int) -> None:
        self.db.execute("UPDATE drafts SET tg_message_id = ? WHERE id = ?", (tg_message_id, draft_id))

    def transition(self, draft_id: int, old: str, new: str) -> bool:
        """Moves a draft from one status to another; False if it was not in `old` (someone got there first)."""
        cur = self.db.execute("UPDATE drafts SET status = ? WHERE id = ? AND status = ?", (new, draft_id, old))
        return cur.rowcount == 1

    def update_draft(
        self, draft_id: int, title: str, body: str, labels: list[str], *, remove_image: bool = False,
    ) -> Draft:
        self.db.execute(
            "UPDATE drafts SET title = ?, body = ?, labels = ?, status = 'pending', "
            "quoted_image_id = CASE WHEN ? THEN NULL ELSE quoted_image_id END WHERE id = ?",
            (title, body, json.dumps(labels), remove_image, draft_id),
        )
        return self.get_draft(draft_id)

    def mark_created(self, draft_id: int, url: str) -> None:
        with self.db:
            self.db.execute("BEGIN")
            self.db.execute("UPDATE drafts SET status = 'created', issue_url = ? WHERE id = ?", (url, draft_id))
            self.db.execute(
                "INSERT INTO issue_owners (issue_url, creator_id) "
                "SELECT issue_url, creator_id FROM drafts WHERE id = ? AND creator_id IS NOT NULL AND issue_url <> '' "
                "ON CONFLICT (issue_url) DO NOTHING",
                (draft_id,),
            )

    def issue_owners(self, repo: str, user_id: int | None = None) -> Iterator[tuple[int, int]]:
        """Newest first, excluding old repositories and non-canonical issue URLs."""
        prefix = f"https://github.com/{repo}/issues/"
        sql = (
            "SELECT number, creator_id FROM ("
            "SELECT issue_url, creator_id, CAST(substr(issue_url, length(:prefix) + 1) AS INTEGER) AS number "
            "FROM issue_owners WHERE :user IS NULL OR creator_id = :user"
            ") WHERE number > 0 AND issue_url = :prefix || number ORDER BY number DESC"
        )
        for row in self.db.execute(sql, {"prefix": prefix, "user": user_id}):
            yield row["number"], row["creator_id"]

    def issue_numbers(self, repo: str, user_id: int | None) -> Iterator[int]:
        for number, _ in self.issue_owners(repo, user_id):
            yield number

    def subscription(self, repo: str, number: int, user_id: int) -> bool | None:
        """Missing means follow ownership; a NULL state is an explicit opt-out."""
        row = self.db.execute(
            "SELECT state IS NOT NULL FROM issue_subscriptions WHERE repo = ? AND number = ? AND user_id = ?",
            (repo, number, user_id),
        ).fetchone()
        return None if row is None else bool(row[0])

    def subscriptions(self, repo: str) -> Iterator[tuple[int, int, IssueCursor | None]]:
        rows = self.db.execute(
            "SELECT number, user_id, state, updated_at, comments, last_comment FROM issue_subscriptions WHERE repo = ?",
            (repo,),
        )
        for number, user, state, updated, comments, last in rows:
            yield number, user, IssueCursor(state, updated, comments, last) if state else None

    def set_subscription(self, repo: str, number: int, user_id: int, cursor: IssueCursor | None) -> None:
        values = (cursor.state, cursor.updated_at, cursor.comments, cursor.last_comment) if cursor else (None,) * 4
        self.db.execute(
            "INSERT OR REPLACE INTO issue_subscriptions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (repo, number, user_id, *values),
        )

    def owns_issue(self, user_id: int, url: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM issue_owners WHERE issue_url = ? AND creator_id = ?", (url, user_id)
        ).fetchone() is not None

    def reset_stuck_drafts(self) -> int:
        return self.db.execute("UPDATE drafts SET status = 'pending' WHERE status IN ('creating', 'revising')").rowcount

    # housekeeping

    def prune(self, before: int) -> int:
        removed = self.db.execute("DELETE FROM messages WHERE date < ?", (before,)).rowcount
        removed += self.db.execute("DELETE FROM inbox WHERE date < ?", (before,)).rowcount
        removed += self.db.execute("DELETE FROM jobs WHERE created_at < ?", (before,)).rowcount
        return removed
