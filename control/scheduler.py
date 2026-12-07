import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import requests
from control.api_client import command

DB = os.getenv("LIVOS_DB") or str(Path(__file__).resolve().parents[1] / "livos.sqlite3")


@contextmanager
def connection():
    with closing(sqlite3.connect(DB, timeout=15)) as db, db:
        yield db


class Scheduler:
    """One worker per Streamlit server, independent of browser sessions."""
    def __init__(self, token):
        self.token = token
        self.lock = threading.RLock()
        with connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS devices(serial TEXT PRIMARY KEY, phase TEXT, deadline REAL, error TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS queue(serial TEXT UNIQUE, duration INTEGER)")
        threading.Thread(target=self.run, daemon=True).start()

    def save(self, serial, phase, deadline=None, error=None):
        with connection() as db:
            db.execute("INSERT OR REPLACE INTO devices VALUES(?,?,?,?)", (serial, phase, deadline, error))

    def start(self, serial, duration):
        with self.lock:
            # Persist recovery intent before sending ON, including uncertain delivery.
            self.save(serial, "종료 대기")
            try:
                command(serial, "on", self.token)
            except (requests.RequestException, ValueError) as exc:
                self.save(serial, "종료 대기", None, str(exc))
                return
            self.save(serial, "수동 급수 명령", time.time() + duration if duration else None)

    def stop(self, serial):
        with self.lock:
            self.save(serial, "종료 대기")
            try:
                command(serial, "off", self.token)
                time.sleep(0.3)
                command(serial, "auto", self.token)
            except (requests.RequestException, ValueError) as exc:
                self.save(serial, "종료 대기", time.time() + 10, str(exc))
                return
            with connection() as db:
                db.execute("INSERT OR REPLACE INTO devices VALUES(?,?,NULL,NULL)", (serial, "NFT 복귀 명령"))
                db.execute("DELETE FROM queue WHERE serial=?", (serial,))

    def enqueue(self, serials, duration):
        with self.lock, connection() as db:
            if db.execute("SELECT 1 FROM queue LIMIT 1").fetchone():
                return False
            db.executemany("INSERT INTO queue VALUES(?,?)", [(s, duration) for s in serials])
            return True

    def snapshot(self):
        with self.lock, connection() as db:
            states = {s: (p, d, e) for s, p, d, e in db.execute("SELECT * FROM devices")}
            queue = db.execute("SELECT serial, duration FROM queue ORDER BY rowid").fetchall()
            return states, queue

    def tick(self):
        with self.lock:
            states, queue = self.snapshot()
            now = time.time()
            for serial, (phase, deadline, _) in states.items():
                if (phase == "종료 대기" and not deadline) or (deadline and deadline <= now):
                    self.stop(serial)
            if queue:
                serial, duration = queue[0]
                phase = states.get(serial, (None,))[0]
                if phase not in ("수동 급수 명령", "종료 대기"):
                    self.start(serial, duration)

    def run(self):
        while True:
            try:
                self.tick()
            except sqlite3.Error:
                import logging
                logging.exception("급수 일정 DB 접근 실패")
            time.sleep(0.5)
