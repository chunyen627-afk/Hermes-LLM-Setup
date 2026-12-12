"""User-facing modes, power policy, boot checks and the idle VRAM guard."""
from pathlib import Path
import re
import subprocess
import time
import threading

import requests
from PIL import Image, ImageDraw
import pystray

ROOT = Path(__file__).resolve().parent
POWER_BACKUP = ROOT / 'quiet-previous-scheme.txt'
SAVER = 'a1841308-3541-4fab-bc81-f71556f20b4a'
MODES = {
    'daily': ('日常', '挖礦＋35B，Hermes 優先'),
    'light': ('小型遊戲', '遊戲優先，挖礦讓出算力'),
    'game': ('大型遊戲／設計', '釋放模型與挖礦資源'),
    'ai35': ('AI 專用', '僅載入 35B'),
    'mining': ('挖礦專用', '只挖礦，卸載 35B'),
    'quiet': ('省電靜音', '全關並使用省電方案'),
}


def check_boot(mining_root):
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(mining_root / 'console_boot.ps1')],
        capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW)
    return result.stdout.decode('ascii', 'replace').strip() if result.returncode == 0 else 'unknown'


def power_plan(quiet):
    if not quiet and not POWER_BACKUP.exists():
        return
    def powercfg(*args):
        return subprocess.run(['powercfg.exe', *args], check=True, capture_output=True,
                              creationflags=subprocess.CREATE_NO_WINDOW, timeout=10).stdout
    active = re.search(rb'[a-fA-F0-9-]{36}', powercfg('/getactivescheme'))
    if not active:
        raise RuntimeError('無法讀取目前的 Windows 電源方案')
    current = active[0].decode('ascii').lower()
    if quiet:
        if current != SAVER:
            POWER_BACKUP.write_text(current, encoding='ascii')
            powercfg('/setactive', SAVER)
    else:
        if current == SAVER:
            powercfg('/setactive', POWER_BACKUP.read_text(encoding='ascii').strip())
        POWER_BACKUP.unlink(missing_ok=True)


def is_idle(status, live):
    return bool(status and status.get('loaded') and live.get('state') == 'idle'
                and not (status.get('activity') or {}).get('in_flight')
                and not live.get('queued') and not live.get('queue')
                and not (live.get('slots') or {}).get('active')
                and not (live.get('slots') or {}).get('queue_depth'))


class VramGuard:
    def __init__(self):
        self.since = None
        self.previous = None
        self.invalid = 0

    def observe(self, level, idle):
        now = time.monotonic()
        if self.previous is not None and now - self.previous > 6:
            self.since = None
            self.invalid = 0
        self.previous = now
        self.invalid = self.invalid + 1 if level == '異常' else 0
        if level != '過高' or not idle:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        return now - self.since >= 10

    def unload(self, port, model):
        # Basalt checks its queue and holds the engine lock when unloading. The
        # API stays alive and will reload the engine on the next Hermes request.
        self.since = None
        with requests.Session() as client:
            client.trust_env = False
            response = client.post(f'http://127.0.0.1:{port}/v1/unload',
                                   json={'model': model}, timeout=30)
            if response.status_code == 409:
                return False
            response.raise_for_status()
            return response.json().get('status') == 'unloaded'


def create_tray(events):
    image = Image.new('RGB', (64, 64), '#155c5a')
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((9, 13, 55, 48), radius=5, outline='white', width=5)
    draw.line((21, 55, 43, 55), fill='white', width=4)
    draw.line((16, 34, 24, 34, 30, 24, 36, 39, 41, 31, 48, 31), fill='#a2ffdb', width=4)
    def show(icon, item):
        events.put(('show', None))
    def quit_panel(icon, item):
        events.put(('quit', None))
    menu = pystray.Menu(pystray.MenuItem('開啟控制台', show, default=True),
                        pystray.MenuItem('結束控制台並卸載模型', quit_panel))
    tray = pystray.Icon('LocalAI', image, '本機 AI 控制台', menu)
    threading.Thread(target=tray.run, daemon=True).start()
    return tray
