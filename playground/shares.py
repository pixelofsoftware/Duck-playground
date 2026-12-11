"""Share links. A shared program stores the exact compiler version it was written for, so a link
keeps reproducing the same result after newer compilers are installed."""
from __future__ import annotations

import contextlib
import json
import os
import secrets
import sqlite3
import string
import threading
import time
from typing import Optional

ALPHABET = string.ascii_letters + string.digits
MAX_SHARE_BYTES = 192 * 1024


class ShareStore:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        with contextlib.closing(self._connect()) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS shares (id TEXT PRIMARY KEY, created REAL NOT NULL, "
                       "version TEXT, payload TEXT NOT NULL)")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=10)

    def save(self, payload: dict) -> str:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(data.encode("utf-8")) > MAX_SHARE_BYTES:
            raise ValueError("Program too large to share.")
        with self._lock, contextlib.closing(self._connect()) as db, db:
            for _ in range(10):
                share_id = "".join(secrets.choice(ALPHABET) for _ in range(10))
                try:
                    db.execute("INSERT INTO shares VALUES (?, ?, ?, ?)",
                               (share_id, time.time(), payload.get("version"), data))
                    return share_id
                except sqlite3.IntegrityError:
                    continue
        raise RuntimeError("could not allocate a share id")

    def load(self, share_id: str) -> Optional[dict]:
        if not share_id.isalnum() or len(share_id) > 32:
            return None
        with contextlib.closing(self._connect()) as db:
            row = db.execute("SELECT created, payload FROM shares WHERE id = ?", (share_id,)).fetchone()
        if row is None:
            return None
        payload = json.loads(row[1])
        payload["id"] = share_id
        payload["created"] = row[0]
        return payload
