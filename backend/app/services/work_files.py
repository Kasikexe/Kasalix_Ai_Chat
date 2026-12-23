"""Private conversation files. Each import or validated revision is immutable."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, closing
from hashlib import sha256
import re
import sqlite3
import time
from uuid import uuid4

from ..config import get_data_dir
from ..storage import get_conversation, update_conversation
from .work_office import MAX_FILE_BYTES, MIME_TYPES

MAX_SESSION_BYTES = 100 * 1024 * 1024
MAX_SESSION_FILES = 80
_write_lock = asyncio.Lock()
_columns = "id, name, format, size, source, parentId, createdAt"


class WorkSessionMissing(ValueError):
    pass


def filename(value: str, kind: str | None = None) -> tuple[str, str]:
    name = value.strip()
    if kind is not None:
        name = f"{name}.{kind}"
    if not name or len(name) > 160 or re.search(r'[\x00-\x1f\x7f/\\<>:"|?*]', name) or "." not in name:
        raise ValueError("Use a file name without folder separators or special characters.")
    extension = name.rsplit(".", 1)[-1].lower()
    if extension not in MIME_TYPES:
        raise ValueError("Work supports .pptx, .docx, and .xlsx files.")
    return name, extension


@contextmanager
def _db():
    root = get_data_dir()
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "work-files.sqlite3", timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS work_files (
            id TEXT PRIMARY KEY, conversation TEXT NOT NULL, owner TEXT NOT NULL,
            name TEXT NOT NULL, format TEXT NOT NULL, size INTEGER NOT NULL,
            source TEXT NOT NULL, parentId TEXT, createdAt INTEGER NOT NULL,
            digest TEXT NOT NULL, content BLOB NOT NULL,
            UNIQUE(conversation, owner, digest)
        )""")
        yield db


async def require_work_session(conversation: str, owner: str) -> None:
    record = await get_conversation(conversation, owner)
    if not record or record.get("mode") != "work":
        raise WorkSessionMissing("Work session not found.")


def list_files(conversation: str, owner: str) -> list[dict]:
    with _db() as db:
        return [dict(row) for row in db.execute(
            f"SELECT {_columns} FROM work_files WHERE conversation = ? AND owner = ? ORDER BY createdAt, rowid",
            (conversation, owner),
        )]


def read_file(conversation: str, owner: str, file_id: str) -> tuple[dict, bytes]:
    with _db() as db:
        row = db.execute(
            f"SELECT {_columns}, content FROM work_files WHERE conversation = ? AND owner = ? AND id = ?",
            (conversation, owner, file_id),
        ).fetchone()
    if row is None:
        raise WorkSessionMissing("File not found in this Work session.")
    result = dict(row)
    content = result.pop("content")
    return result, content


def _insert(conversation, owner, name, kind, data, source, parent, digest):
    with _db() as db:
        old = db.execute(
            f"SELECT {_columns} FROM work_files WHERE conversation = ? AND owner = ? AND digest = ?",
            (conversation, owner, digest),
        ).fetchone()
        if old is not None:
            return dict(old)
        count, total = db.execute(
            "SELECT count(*), coalesce(sum(size), 0) FROM work_files WHERE conversation = ? AND owner = ?",
            (conversation, owner),
        ).fetchone()
        if count >= MAX_SESSION_FILES or total + len(data) > MAX_SESSION_BYTES:
            raise ValueError("This Work session is full. Start a new session to add more files.")
        file_id = uuid4().hex
        created = int(time.time() * 1000)
        db.execute("INSERT INTO work_files VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (file_id, conversation, owner, name, kind, len(data), source, parent, created, digest, data))
        return dict(id=file_id, name=name, format=kind, size=len(data), source=source, parentId=parent, createdAt=created)


async def save_file(
    conversation: str, owner: str, name: str, kind: str, data: bytes, *,
    source: str, parent: str | None = None, operation: str | None = None, signal: asyncio.Event | None = None,
) -> dict:
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("Work files can be up to 20 MB.")
    digest = sha256(f"{source}\0{parent}\0{name}\0".encode() + (operation.encode() if operation else data)).hexdigest()
    async with _write_lock:
        await require_work_session(conversation, owner)
        if signal and signal.is_set():
            raise asyncio.CancelledError
        task = asyncio.create_task(asyncio.to_thread(_insert, conversation, owner, name, kind, data, source, parent, digest))
        try:
            file = await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise
        await update_conversation(conversation, owner, {})
        return file


def _delete(conversation: str, owner: str) -> None:
    with _db() as db:
        db.execute("DELETE FROM work_files WHERE conversation = ? AND owner = ?", (conversation, owner))


async def delete_files(conversation: str, owner: str) -> None:
    async with _write_lock:
        await asyncio.to_thread(_delete, conversation, owner)
