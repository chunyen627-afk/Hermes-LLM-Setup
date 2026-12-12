"""RTX 5080 monitoring. Only the panel's monitoring thread writes samples."""
from contextlib import closing
from datetime import datetime
import math
import sqlite3
import subprocess
import time


COLORS = {'正常': '#425466', '偏高': '#946000', '過高': '#b42318', '異常': '#b42318'}


def gpu_reading():
    try:
        result = subprocess.run(
            ['nvidia-smi', '-i', '0', '--query-gpu=temperature.gpu,power.draw,memory.used,memory.total',
             '--format=csv,noheader,nounits'], capture_output=True, text=True, errors='replace',
            timeout=5, creationflags=subprocess.CREATE_NO_WINDOW)
    except subprocess.TimeoutExpired:
        return '', 'nvidia-smi 逾時'
    except OSError as exc:
        return '', str(exc)
    if result.returncode:
        return '', (result.stderr or result.stdout).strip()[:160] or f'nvidia-smi 錯誤 {result.returncode}'
    return result.stdout.strip(), ''


def classify(raw, error=''):
    if error:
        return '異常', None, error
    fields = [field.strip() for field in raw.split(',')]
    if len(fields) != 4:
        return '異常', None, '顯卡資料不完整'
    temp, power, used, total = fields
    try:
        used, total = int(used), int(total)
    except ValueError:
        return '異常', None, '無法讀取顯存'
    if not 0 <= used <= total or total == 0:
        return '異常', None, f'顯存讀值異常 {used} / {total} MiB'
    percent = 100 * used / total
    level = '過高' if percent >= 95 else '偏高' if percent >= 90 else '正常'
    detail = f'{used:,} / {total:,} MiB（{percent:.1f}%）'
    try:
        valid = all(math.isfinite(float(x)) and float(x) >= 0 for x in (temp, power))
    except ValueError:
        valid = False
    if not valid:
        return '異常', percent, detail + '　溫度或功耗讀取異常'
    return level, percent, detail


def mode_text(mining, job, current, live):
    modes = ['挖礦'] if mining else []
    if job:
        if not current or not current.get('loaded'):
            modes.append('35B 狀態待確認')
        elif live.get('state') == 'reading':
            modes.append('35B 讀取輸入')
        elif (live.get('state') == 'generating' or (current.get('activity') or {}).get('in_flight')
              or (live.get('slots') or {}).get('active')):
            modes.append('35B 回覆中')
        elif live.get('state') == 'idle':
            modes.append('35B 待命')
        else:
            modes.append('35B 已載入')
    return '＋'.join(modes) or '閒置'


def stamp(seconds):
    return datetime.fromtimestamp(seconds).strftime('%Y-%m-%d %H:%M:%S')


class VramHistory:
    def __init__(self, database, session=None):
        self.database = database
        self.session = time.time() if session is None else session
        self.last_cleanup = 0
        with closing(sqlite3.connect(database)) as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS samples (
                    stamp REAL PRIMARY KEY, session REAL, level TEXT, mode TEXT, detail TEXT, raw TEXT
                );
                CREATE INDEX IF NOT EXISTS session_time ON samples(session,stamp);
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY, start REAL, last REAL, level TEXT, mode TEXT,
                    peak REAL, detail TEXT, raw TEXT, count INTEGER, seen INTEGER DEFAULT 0
                );
            """)

    def record(self, mode, raw, error='', now=None):
        now = time.time() if now is None else now
        level, percent, detail = classify(raw, error)
        fields = raw.split(',')
        if len(fields) == 4:
            detail += f'　{fields[0].strip()}°C／{fields[1].strip()} W'
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('PRAGMA synchronous=FULL')
            previous = db.execute('SELECT stamp, session, level, mode FROM samples ORDER BY stamp DESC LIMIT 1').fetchone()
            db.execute('INSERT INTO samples VALUES (?,?,?,?,?,?)', (now, self.session, level, mode, detail, raw))
            if level != '正常':
                # Merge successive readings of the same severity, keeping the worst observation.
                if previous and previous[1:] == (self.session, level, mode) and 0 <= now - previous[0] < 15:
                    db.execute("""UPDATE events SET last=?, count=count+1,
                                  detail=CASE WHEN peak IS NULL OR ? > peak THEN ? ELSE detail END,
                                  raw=CASE WHEN peak IS NULL OR ? > peak THEN ? ELSE raw END,
                                  peak=CASE WHEN peak IS NULL OR ? > peak THEN ? ELSE peak END
                                  WHERE id=(SELECT max(id) FROM events)""",
                               (now, percent, detail, percent, raw, percent, percent))
                else:
                    db.execute("""INSERT INTO events(start,last,level,mode,peak,detail,raw,count)
                                  VALUES (?,?,?,?,?,?,?,1)""", (now, now, level, mode, percent, detail, raw))
            if now - self.last_cleanup >= 3600:
                db.execute('DELETE FROM samples WHERE stamp < ?', (now - 7 * 86400,))
                self.last_cleanup = now
            unread = db.execute('SELECT count(*) FROM events WHERE seen=0').fetchone()[0]
        return level, detail, unread

    def events(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute('SELECT id,start,last,level,mode,detail,raw,count,seen FROM events ORDER BY id DESC').fetchall()

    def mark_read(self, through):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute('UPDATE events SET seen=1 WHERE id<=? AND seen=0', (through,))

    def sessions(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute('SELECT session,max(stamp) FROM samples GROUP BY session ORDER BY session DESC').fetchall()

    def samples(self, session, end):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("""SELECT stamp,level,mode,detail,raw FROM samples
                                 WHERE session=? AND stamp BETWEEN ? AND ? ORDER BY stamp DESC""",
                              (session, end - 600, end)).fetchall()
