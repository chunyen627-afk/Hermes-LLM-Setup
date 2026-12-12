"""Durable history and read status for Basalt's RAM guard."""
from contextlib import closing
import os
import re
import sqlite3


class RamWarnings:
    def __init__(self, path):
        self.path = path
        self.database = path.with_name('ram-warnings.sqlite3')
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS warnings (
                    id INTEGER PRIMARY KEY, stamp TEXT, message TEXT, stopped INTEGER, raw TEXT
                );
                CREATE TABLE IF NOT EXISTS progress (
                    id INTEGER PRIMARY KEY, source TEXT, offset INTEGER, seen INTEGER
                );
                INSERT OR IGNORE INTO progress VALUES (1, '', 0, 0);
            """)

    def _ingest(self, db):
        # Commit the cursor and its rows together so restarting cannot lose or replay a batch.
        try:
            stream = self.path.open('rb')
        except FileNotFoundError:
            return
        with stream:
            stat = os.fstat(stream.fileno())
            source = f'{stat.st_dev}:{stat.st_ino}'
            old_source, previous = db.execute('SELECT source, offset FROM progress').fetchone()
            offset = previous if source == old_source and stat.st_size >= previous else 0
            stream.seek(offset)
            for raw in stream:
                if not raw.endswith(b'\n'):
                    break
                offset += len(raw)
                line = raw.decode('utf-8', 'replace').strip()
                if not re.search(r'\bRAM (?:low|critical|still low)\b', line, re.I):
                    continue
                stamp = re.match(r'\d\d-\d\d \d\d:\d\d:\d\d', line)
                free = re.search(r'(\d+) MiB free', line)
                stopped = 'request stopped' in line
                message = '請求已因 RAM 不足中止' if stopped else '可用 RAM 低於保護門檻'
                if free:
                    message += f'（可用 {int(free[1]) / 1024:.2f} GiB）'
                db.execute('INSERT INTO warnings(stamp,message,stopped,raw) VALUES (?,?,?,?)',
                           (stamp[0] if stamp else '原紀錄無時間', message, stopped, line))
            if (old_source, previous) != (source, offset):
                db.execute('UPDATE progress SET source=?, offset=?', (source, offset))

    def poll(self):
        try:
            with closing(sqlite3.connect(self.database)) as db, db:
                self._ingest(db)
                last = db.execute('SELECT stamp, message, stopped FROM warnings ORDER BY id DESC LIMIT 1').fetchone()
                unread = db.execute('SELECT count(*) FROM warnings WHERE id > (SELECT seen FROM progress)').fetchone()[0]
        except (OSError, sqlite3.Error):
            return 'RAM 警告紀錄暫時無法讀取或儲存', '#925400'
        if not last:
            return 'RAM 警告　尚無紀錄', '#425466'
        stamp, message, stopped = last
        status = f'未讀 {unread} 筆' if unread else '已讀'
        color = ('#b42318' if stopped else '#925400') if unread else '#425466'
        return f'RAM 警告　{status}　最近 {stamp}　{message}', color

    def history(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute('SELECT id, stamp, message, raw FROM warnings ORDER BY id DESC').fetchall()

    def mark_read(self, through):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE progress SET seen=max(seen, ?)', (through,))
