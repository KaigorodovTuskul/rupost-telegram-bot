"""Durable notification outbox. All calls belong to the asyncio thread."""

import os
import sqlite3
from collections.abc import Sequence
from pathlib import Path


class InstanceLock:
    """Prevent two local instances from consuming the same outbox."""

    def __init__(self, path: Path):
        self.path = Path(str(path) + ".lock")
        self.file = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a+b")
        if self.file.seek(0, 2) == 0:
            self.file.write(b"\0")
            self.file.flush()
        self.file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.file.close()
            self.file = None
            raise RuntimeError("Другой экземпляр уже использует DATA_PATH") from None
        return self

    def __exit__(self, *args):
        if self.file is not None:
            self.file.close()
            self.file = None


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=5)
        if os.name != "nt":
            os.chmod(path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS mailbox (
                account TEXT PRIMARY KEY,
                epoch INTEGER NOT NULL,
                cursor INTEGER NOT NULL,
                paused INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL,
                epoch INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                text TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt REAL NOT NULL DEFAULT 0,
                telegram_id INTEGER,
                UNIQUE(account, epoch, uid)
            );
            CREATE INDEX IF NOT EXISTS ready_outbox
                ON outbox(account, state, next_attempt, id);
            CREATE TABLE IF NOT EXISTS message_links (
                account TEXT NOT NULL,
                telegram_id INTEGER NOT NULL,
                job_id INTEGER NOT NULL REFERENCES outbox(id) ON DELETE CASCADE,
                PRIMARY KEY(account, telegram_id)
            );
            CREATE TABLE IF NOT EXISTS outgoing_attempts (
                id TEXT PRIMARY KEY,
                account TEXT NOT NULL,
                state TEXT NOT NULL,
                message_id TEXT,
                updated REAL NOT NULL
            );
        """)

    def close(self) -> None:
        self.db.close()

    def state(self, account: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM mailbox WHERE account=?", (account,)).fetchone()

    def ensure_epoch(self, account: str, epoch: int, baseline: int) -> str:
        old = self.state(account)
        with self.db:
            if old is None:
                self.db.execute(
                    "INSERT INTO mailbox(account,epoch,cursor) VALUES(?,?,?)",
                    (account, epoch, baseline),
                )
                return "initial"
            if old["epoch"] != epoch:
                self.db.execute(
                    "UPDATE mailbox SET epoch=?,cursor=? WHERE account=?",
                    (epoch, baseline, account),
                )
                self.db.execute(
                    "UPDATE outbox SET state='obsolete' WHERE account=? AND state='pending'",
                    (account,),
                )
                return "reset"
        return "existing"

    def enqueue(
        self, account: str, epoch: int, cursor: int, messages: Sequence[tuple[int, str]]
    ) -> None:
        # A discovered UID is never checkpointed without its delivery job.
        with self.db:
            state = self.state(account)
            if state is None or state["epoch"] != epoch:
                raise ValueError("Mailbox epoch changed")
            for uid, text in messages:
                self.db.execute(
                    "INSERT OR IGNORE INTO outbox(account,epoch,uid,text) VALUES(?,?,?,?)",
                    (account, epoch, uid, text),
                )
            self.db.execute(
                "UPDATE mailbox SET cursor=MAX(cursor,?) WHERE account=?", (cursor, account)
            )

    def ready(self, account: str, now: float) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM outbox WHERE account=? AND state='pending' "
            "AND next_attempt<=? ORDER BY id LIMIT 1",
            (account, now),
        ).fetchone()

    def mail_job(self, account: str, job_id: int):
        return self.db.execute(
            "SELECT * FROM outbox WHERE account=? AND id=? AND state!='obsolete'", (account, job_id)
        ).fetchone()

    def job_for_message(self, account: str, telegram_id: int):
        return self.db.execute(
            "SELECT o.* FROM outbox o WHERE o.account=? AND o.state!='obsolete' AND "
            "(o.telegram_id=? OR o.id IN (SELECT job_id FROM message_links "
            "WHERE account=? AND telegram_id=?)) ORDER BY o.id DESC LIMIT 1",
            (account, telegram_id, account, telegram_id),
        ).fetchone()

    def link_message(self, account: str, telegram_id: int, job_id: int):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO message_links VALUES(?,?,?)", (account, telegram_id, job_id)
            )

    def recent(self, account: str, limit: int = 5):
        return self.db.execute(
            "SELECT * FROM outbox WHERE account=? AND state!='obsolete' ORDER BY id DESC LIMIT ?",
            (account, limit),
        ).fetchall()

    def recover_sends(self, account: str):
        with self.db:
            self.db.execute(
                "UPDATE outgoing_attempts SET state='unknown' WHERE account=? AND state='sending'",
                (account,),
            )

    def send_state(self, account: str, draft_id: str):
        return self.db.execute(
            "SELECT * FROM outgoing_attempts WHERE account=? AND id=?", (account, draft_id)
        ).fetchone()

    def claim_send(self, account: str, draft_id: str) -> bool:
        import time

        with self.db:
            old = self.send_state(account, draft_id)
            if old is None:
                self.db.execute(
                    "INSERT INTO outgoing_attempts VALUES(?,?,?,NULL,?)",
                    (draft_id, account, "sending", time.time()),
                )
                return True
            if old["state"] == "failed":
                self.db.execute(
                    "UPDATE outgoing_attempts SET state='sending',updated=? WHERE id=?",
                    (time.time(), draft_id),
                )
                return True
        return False

    def finish_send(self, account: str, draft_id: str, state: str, message_id: str | None = None):
        import time

        with self.db:
            self.db.execute(
                "UPDATE outgoing_attempts SET state=?,message_id=?,updated=? "
                "WHERE account=? AND id=?",
                (state, message_id, time.time(), account, draft_id),
            )

    def delivered(self, job: int, telegram_id: int) -> None:
        with self.db:
            self.db.execute(
                "UPDATE outbox SET state='sent',telegram_id=? WHERE id=?", (telegram_id, job)
            )

    def retry(self, job: int, at: float) -> None:
        with self.db:
            self.db.execute(
                "UPDATE outbox SET attempts=attempts+1,next_attempt=? WHERE id=?", (at, job)
            )

    def pending(self, account: str) -> int:
        return self.db.execute(
            "SELECT COUNT(*) FROM outbox WHERE account=? AND state='pending'", (account,)
        ).fetchone()[0]

    def paused(self, account: str) -> bool:
        state = self.state(account)
        return bool(state and state["paused"])

    def pause(self, account: str, value: bool) -> bool:
        if self.state(account) is None:
            return False
        with self.db:
            self.db.execute("UPDATE mailbox SET paused=? WHERE account=?", (int(value), account))
        return True

    def prune(self, account: str, keep: int = 2000) -> None:
        # Keep recent reply mappings; pending deliveries are never pruned.
        with self.db:
            self.db.execute(
                "DELETE FROM outbox WHERE account=? AND state!='pending' "
                "AND id NOT IN (SELECT id FROM outbox WHERE account=? "
                "AND state!='pending' ORDER BY id DESC LIMIT ?)",
                (account, account, keep),
            )
