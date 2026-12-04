"""Persist completed transfers separately from the pending queue."""

import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class TransferRecord:
    name: str
    upload: bool
    started: datetime
    ended: datetime
    duration: float
    size: int | None
    verification: str
    row_id: int | None = field(default=None, repr=False, compare=False)

    @property
    def average_rate(self) -> float | None:
        if self.size is None or self.duration <= 0:
            return None
        return self.size / self.duration


def transfer_log_path() -> Path:
    if os.name == "nt":
        folder = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    else:
        folder = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(folder) / "zing" / "transfers.sqlite3"


class TransferLog:
    def __init__(self, path: Path | None):
        self.entries: list[TransferRecord] = []
        self.database: sqlite3.Connection | None = None
        self.storage_error = False
        if path is None:
            return
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.database = sqlite3.connect(path, timeout=0.25)
            self.database.execute("""
                CREATE TABLE IF NOT EXISTS transfers (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    upload INTEGER NOT NULL,
                    started TEXT NOT NULL,
                    ended TEXT NOT NULL,
                    duration REAL NOT NULL,
                    size INTEGER,
                    verification TEXT NOT NULL
                )
            """)
            for name, upload, started, ended, duration, size, verification in self.database.execute(
                "SELECT name, upload, started, ended, duration, size, verification FROM transfers ORDER BY id"
            ):
                self.entries.append(TransferRecord(
                    name, bool(upload), datetime.fromisoformat(started), datetime.fromisoformat(ended),
                    duration, size, verification,
                ))
        except (OSError, sqlite3.Error, ValueError):
            self.storage_error = True
            self.close()

    def append(self, record: TransferRecord) -> None:
        self.entries.append(record)
        if self.database is None:
            return
        try:
            with self.database:
                cursor = self.database.execute(
                    """
                    INSERT INTO transfers (name, upload, started, ended, duration, size, verification)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        # Unix filenames can contain undecodable bytes.
                        record.name.encode("utf-8", "backslashreplace").decode("utf-8"),
                        record.upload, record.started.isoformat(), record.ended.isoformat(),
                        record.duration, record.size, record.verification,
                    ),
                )
            record.row_id = cursor.lastrowid
        except sqlite3.Error:
            self.storage_error = True

    def set_verification(self, record: TransferRecord, result: str) -> None:
        if record.verification == result:
            return
        record.verification = result
        if self.database is None or record.row_id is None:
            return
        try:
            with self.database:
                self.database.execute(
                    "UPDATE transfers SET verification = ? WHERE id = ?", (result, record.row_id)
                )
        except sqlite3.Error:
            self.storage_error = True

    def close(self) -> None:
        if self.database is not None:
            self.database.close()
            self.database = None
