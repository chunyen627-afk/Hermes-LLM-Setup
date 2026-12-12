"""Local-only AI/mining switch. Reuses the existing miner's guarded lifecycle."""
from pathlib import Path
import json
import argparse
import msvcrt
import os
import queue
import sqlite3
import socket
import subprocess
import sys
import threading
import time
import uuid
import tkinter as tk
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import psutil
import requests
from win_job import ServiceJob
from gpu_priority import prefer_model
from local_port import configured_port, select_port
from pearl_watch_tab import PearlWatchTab
from ram_warnings import RamWarnings
from vram_warnings import COLORS, VramHistory, gpu_reading, mode_text, stamp
from usage_modes import MODES, VramGuard, check_boot, create_tray, is_idle, power_plan
from panel_models import QWEN, SWIFT, PROFILES, HERMES_HOME, config_path, model_config, hermes_route

ROOT = Path(__file__).resolve().parent
MINING = ROOT.parent / 'Pearl-mining'
PORT = configured_port(config_path(QWEN))
MODEL = 'swift-1.5-qwen3.8-flash-next-abliterated-iq3_xxs'
CREATE_NO_WINDOW = 0x08000000
ALBUM_CONTROL = ROOT / 'Control-Immich.ps1'
SETTINGS = ROOT / 'mode-settings.json'
AUTOSTART_OFF = MINING / 'console-autostart.disabled'
MODE_HOLD = MINING / 'console-mode-hold'
ACTIONS = (*MODES, SWIFT, 'shared35', 'stop', 'album_start', 'album_pause', 'show', 'exit')


def album_online():
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get('http://127.0.0.1:2283/api/server/ping', timeout=.8)
            return response.ok and response.json().get('res') == 'pong'
    except (requests.RequestException, ValueError):
        return False


def control_album(action):
    result = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'RemoteSigned',
         '-File', str(ALBUM_CONTROL), '-Action', action, '-FromPanel'],
        capture_output=True, text=True, encoding='utf-8', errors='replace', creationflags=CREATE_NO_WINDOW)
    if result.returncode:
        messages = result.stdout.strip().splitlines()
        raise RuntimeError(messages[-1] if messages else '相簿操作失敗，請檢查相簿控制指令。')


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except (OSError, ValueError):
        return default


def write_json(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)


def port_open(port=None):
    try:
        with socket.create_connection(('127.0.0.1', PORT if port is None else port), timeout=.3):
            return True
    except OSError:
        return False


def miners():
    return [p.pid for p in psutil.process_iter(['name'])
            if (p.info['name'] or '').lower() in ('srbminer-multi.exe', 'krig-miner.exe')]


def session_active():
    # The guard holds this lock for its entire session, including GPU restoration.
    with (MINING / 'session.lock').open('a+b') as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return True
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        return False


def shell(command, timeout=20):
    return subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', command],
                          capture_output=True, text=True, encoding='utf-8', errors='replace',
                          creationflags=CREATE_NO_WINDOW, timeout=timeout)


def supervisor_active():
    result = shell("$t = Get-ScheduledTask -ErrorAction Stop | Where-Object TaskName -eq 'PearlAutoStart'; [int]($t.State -eq 'Running')")
    if result.returncode:
        raise RuntimeError('無法核對挖礦看守狀態；為避免同時佔用顯卡，暫不啟動模型。')
    return result.stdout.strip() == '1'


def api_status():
    with requests.Session() as session:
        session.trust_env = False
        result = session.get(f'http://127.0.0.1:{PORT}/v1/status', timeout=1.5)
        result.raise_for_status()
        return result.json()


def api_live():
    with requests.Session() as session:
        session.trust_env = False
        result = session.get(f'http://127.0.0.1:{PORT}/metrics', timeout=1.5)
        result.raise_for_status()
        return result.json().get('live', {})


def mining_rate_text(running):
    if not running:
        return '挖礦：未執行'
    try:
        with requests.Session() as session:
            session.trust_env = False
            response = session.get('http://127.0.0.1:21550', timeout=1)
            response.raise_for_status()
            algorithm = response.json()['algorithms'][0]
            if algorithm['name'].lower() not in ('pearl', 'pearlhash'):
                return '挖礦：非 Pearl 演算法'
            rate = float(algorithm['hashrate']['gpu']['total']) / 1e12
            return f"挖礦：{rate:.2f} TH/s（接受 {algorithm['shares']['accepted']}）"
    except (requests.RequestException, ValueError, TypeError, KeyError, IndexError):
        return '挖礦：等待算力資料'


def model_rate_text(current, live, starting):
    if not current or not current.get('loaded'):
        return '35B：等待模型狀態' if starting else '35B：未載入'
    state = live.get('state')
    if state == 'generating':
        rate = live.get('tok_s')
        return f'35B：{rate:.1f} TPS（含推理）' if isinstance(rate, (int, float)) else '35B：生成中'
    if state == 'reading':
        read, total = live.get('prompt_read'), live.get('prompt_total')
        return f'35B：讀取輸入 {read}／{total} tokens' if total and read is not None else '35B：讀取輸入中'
    if not state:
        return '35B：等待速度資料'
    if state != 'idle':
        return '35B：處理中'
    previous = (current.get('last_timings') or {}).get('predicted_per_second')
    return f'35B：待命（上次 {previous:.1f} TPS）' if previous else '35B：待命'


class Machine:
    def __init__(self):
        self.job = None
        self.cancel = threading.Event()
        self.profile = SWIFT
        self.small_cache = False
        self.shared = False
        self.prioritized = set()

    def prioritize_workers(self):
        # Only touch the Basalt executables inside this console's own Windows job.
        workers = set()
        for process in self.job.processes():
            try:
                if process.name().lower() not in ('basalt.exe', 'basalt-vision.exe'):
                    continue
                key = (process.pid, process.create_time())
                if key not in self.prioritized:
                    prefer_model(process.pid)
                workers.add(key)
            except psutil.NoSuchProcess:
                continue
        self.prioritized = workers
        return bool(workers)

    def model_ready(self):
        global PORT
        cfg = model_config(self.profile)
        if 'basalt' in cfg:
            backend = cfg['basalt']
            runtime = Path(backend['runtime'])
            files = [backend['python'], backend['model'], runtime / 'serve/server.py',
                     runtime / 'bin/basalt.exe', runtime / 'bin/basalt-vision.exe']
        elif self.profile == QWEN:
            args = cfg['args']
            first = args[args.index('--model') + 1]
            files = [cfg['exe'], cfg['vision']['exe'], cfg['vision']['mmproj'], first,
                     first.replace('-00001-of-00002.', '-00002-of-00002.'), args[args.index('--draft-model') + 1],
                     Path(cfg['tokenizer']) / 'vocab.json', Path(cfg['cwd']) / 'serve/server.py']
        else:
            prepared = read_json(ROOT / 'prepared.json', {})
            if prepared.get('state') != 'complete':
                raise RuntimeError('125B 模型尚在下載／準備，完成並驗證後才能啟動。')
            files = prepared['required_files']
        for name in files:
            if not (ROOT / name).is_file():
                raise RuntimeError(f'模型必要檔案不存在：{name}')
        other = configured_port(config_path(SWIFT if self.profile == QWEN else QWEN))
        for port in (cfg['port'], other):
            if port_open(port):
                raise RuntimeError(f'本機 {port} 埠已有其他服務；未停止或取代它。')
        PORT = select_port(config_path(self.profile), HERMES_HOME, excluded=(other,))

    def prepare_model_memory(self, say):
        self.small_cache = False
        if self.profile == QWEN:
            return
        minimum = 40 * 1024**3
        if album_online():
            say('正在暫停 Immich 家庭相簿，釋放模型所需的記憶體…')
            control_album('Pause')
            deadline = time.monotonic() + 20
            while psutil.virtual_memory().available < minimum and time.monotonic() < deadline:
                if self.cancel.wait(.5):
                    raise RuntimeError('模型啟動已取消。')
        available = psutil.virtual_memory().available
        if available < 28 * 1024**3:
            raise RuntimeError(f'目前可用記憶體 {available / 1024**3:.1f} GiB。125B 的小快取模式需要 28 GiB。')
        self.small_cache = available < minimum
        if self.small_cache:
            say('125B 使用已驗證的 20 GiB 專家快取。')

    def stop_mining(self, say):
        (ROOT / 'mining-permit.json').unlink(missing_ok=True)
        say('正在停止挖礦，等待顯卡設定還原…')
        (MINING / 'HOLD').touch()
        if not miners() and not session_active() and not supervisor_active():
            return
        (MINING / 'STOP_REQUEST').touch()
        deadline = time.monotonic() + 120
        quiet_since = None
        while time.monotonic() < deadline:
            if miners():
                (MINING / 'STOP_REQUEST').touch()
            clear = not miners() and not session_active() and not supervisor_active()
            if clear:
                quiet_since = quiet_since or time.monotonic()
                if time.monotonic() - quiet_since >= 3:
                    states = sorted((MINING / 'logs').glob('power-*.json'), key=lambda p: p.stat().st_mtime)
                    if states:
                        state = states[-1]
                        if not Path(str(state) + '.restored').exists():
                            raise RuntimeError('礦工已停，但尚未確認顯卡設定還原；模型保持停止。')
                    return
            else:
                quiet_since = None
            time.sleep(1)
        raise RuntimeError('挖礦停止或顯卡還原逾時；模型未啟動，請查看挖礦紀錄。')

    def start_model(self, say):
        say(f'正在載入 {PROFILES[self.profile][0]} 解限模型…')
        self.job = ServiceJob()
        command = [str(Path(sys.executable).with_name('python.exe')), '-u',
                   str(ROOT / 'run_model.py'), self.profile]
        if self.small_cache:
            command.append('--small-cache')
        try:
            self.job.launch(command)
            deadline = time.monotonic() + 600
            while time.monotonic() < deadline:
                if self.cancel.is_set():
                    raise RuntimeError('模型啟動已取消。')
                if not self.shared and miners():
                    raise RuntimeError('偵測到其他入口重新啟動挖礦，已停止模型以避免衝突。')
                if self.job.exit_code() != 259:
                    raise RuntimeError('模型程序已結束；請開啟執行紀錄查看原因。')
                try:
                    status = api_status()
                    if status.get('loaded') and status.get('model') == model_config(self.profile)['model_name']:
                        if self.shared and not self.prioritize_workers():
                            time.sleep(.25)
                            continue
                        hermes_route(self.profile)
                        return
                except requests.RequestException:
                    pass
                time.sleep(1)
            raise RuntimeError('模型載入超過 10 分鐘；已停止，請查看執行紀錄。')
        except Exception:
            self.stop_model(say)
            raise

    def stop_model(self, say):
        global PORT
        self.shared = False
        self.prioritized.clear()
        if not self.job:
            return
        say('正在停止本控制台啟動的模型…')
        owned = self.job.processes()
        self.job.close()
        self.job = None
        _, alive = psutil.wait_procs(owned, timeout=3)
        for process in alive:
            try:
                process.terminate()
            except psutil.NoSuchProcess:
                pass
        _, alive = psutil.wait_procs(alive, timeout=15)
        if alive or port_open():
            raise RuntimeError('模型尚未完全退出；不會啟動挖礦。')
        if self.profile == SWIFT:
            hermes_route(QWEN)
        PORT = configured_port(config_path(QWEN))

    def start_mining(self, say):
        if self.job or any(port_open(configured_port(config_path(key))) for key in PROFILES):
            raise RuntimeError('模型或其他服務仍佔用模型埠；挖礦未啟動。')
        if miners():
            return
        say('透過 elevate 啟動挖礦看守；顯卡可能先等待降溫…')
        env = dict(os.environ, PEARL_QUIET='1')
        request_id = uuid.uuid4().hex
        write_json(ROOT / 'mining-permit.json', {'id': request_id, 'expires': time.time() + 660})
        with (ROOT / 'mining-start.log').open('ab') as log:
            launcher = ROOT / 'resume_mining.ps1'
            command = "& '" + str(launcher).replace("'", "''") + "' -RequestId '" + request_id + "'"
            process = subprocess.Popen(['powershell.exe', '-NoProfile', '-Command',
                                        'elevate -c ' + "'" + command.replace("'", "''") + "'"], env=env,
                                       stdout=log, stderr=log, creationflags=CREATE_NO_WINDOW)
        deadline = time.monotonic() + 660
        while time.monotonic() < deadline:
            if miners():
                return
            if self.cancel.is_set():
                (ROOT / 'mining-permit.json').unlink(missing_ok=True)
                raise RuntimeError('挖礦啟動已取消。')
            time.sleep(2)
        (ROOT / 'mining-permit.json').unlink(missing_ok=True)
        raise RuntimeError('尚未偵測到礦工；請檢查 elevate 核准狀態與挖礦紀錄。未使用 UAC 備援。')


class Switch:
    """Order is deliberate: preflight before stopping mining; AI must exit before mining starts."""
    def __init__(self, machine):
        self.machine = machine
        self.lock = threading.Lock()

    def run(self, action, say, *, allow_start=False):
        if not self.lock.acquire(blocking=False):
            raise RuntimeError('正在切換中，請等待目前步驟完成。')
        try:
            self.machine.cancel.clear()
            if action in ('daily', 'shared35'):
                if not miners():
                    if action == 'shared35' or not allow_start:
                        raise RuntimeError('請先確認並啟動本機挖礦，再選「挖礦中載入 35B」。')
                    self.machine.stop_model(say)
                    self.machine.start_mining(say)
                    if not miners():
                        raise RuntimeError('礦工尚未就緒。')
                if self.machine.job:
                    if self.machine.shared:
                        say('35B 已常駐，Hermes 使用顯卡時模型優先。')
                        return
                    raise RuntimeError('請先切換至本機挖礦，再載入共用模式。')
                self.machine.profile = QWEN
                self.machine.model_ready()
                self.machine.prepare_model_memory(say)
                self.machine.shared = True
                try:
                    self.machine.start_model(say)
                except Exception:
                    self.machine.shared = False
                    raise
                say('35B 已常駐 · 本機挖礦中')
            elif action in PROFILES:
                if self.machine.job:
                    if self.machine.profile == action and not getattr(self.machine, 'shared', False):
                        say('模型已啟動。')
                        return
                    self.machine.stop_model(say)
                self.machine.profile = action
                self.machine.model_ready()
                self.machine.prepare_model_memory(say)
                self.machine.stop_mining(say)
                self.machine.start_model(say)
                say(f'{PROFILES[action][0]} 解限模型已就緒，可在 Hermes 使用。')
            elif action in ('mining', 'light'):
                self.machine.stop_model(say)
                if not miners():
                    if not allow_start:
                        raise RuntimeError('礦工已停止，請重新選擇模式確認啟動。')
                    self.machine.start_mining(say)
                say('小型遊戲優先，挖礦使用剩餘算力。' if action == 'light' else '本機挖礦中。')
            elif action in ('stop', 'game', 'quiet'):
                self.machine.stop_model(say)
                self.machine.stop_mining(say)
                say('模型與本機挖礦均已停止。')
            elif action in ('album_start', 'album_pause'):
                starting = action == 'album_start'
                if starting and self.machine.job and self.machine.profile == SWIFT:
                    raise RuntimeError('請先停止 125B 或切換到 35B，再啟動家庭相簿。')
                say('正在啟動家庭相簿…' if starting else '正在暫停家庭相簿…')
                control_album('Start' if starting else 'Pause')
                say('家庭相簿已啟動。' if starting else '家庭相簿已暫停。')
            else:
                raise ValueError(action)
        finally:
            self.lock.release()


class Panel:
    def __init__(self, login=False):
        global PORT
        PORT = configured_port(config_path(QWEN))
        hermes_route(QWEN)
        self.machine = Machine()
        self.machine.profile = QWEN
        cfg = model_config(QWEN)
        self.prepared = Path(cfg.get('basalt', {}).get('model', cfg['args'][1])).is_file()
        self.switch = Switch(self.machine)
        self.events = queue.Queue()
        self.status = '檢查狀態中…'
        self.error = ''
        self.closed = False
        self.last_request = None
        self.changing = False
        self.mode = ('mining' if (MINING / 'console-dedicated').exists() else 'light') if miners() else 'stop'
        self.guard = VramGuard()
        self.released = False
        self.pending_login = login
        self.settings = read_json(SETTINGS, {})
        self.guard_enabled = self.settings.get('guard', True)
        self.window = tk.Tk()
        self.window.title('本機 AI 控制台 · RTX 5080')
        self.window.geometry('960x790')
        self.window.minsize(790, 650)
        style = ttk.Style()
        style.theme_use('vista')
        style.configure('TButton', font=('Microsoft JhengHei UI', 12), padding=(15, 10))
        self.root, self.wrap, self.wrapped = self.window, 800, []
        self.tabs = ttk.Notebook(self.window)
        self.tabs.pack(fill='both', expand=True)
        base = ttk.Frame(self.tabs, padding=(22, 15))
        self.tabs.add(base, text='  AI／挖礦  ')
        self.mode_title = ttk.Label(base, font=('Microsoft JhengHei UI', 19, 'bold'))
        self.mode_title.pack(anchor='w', pady=(0, 5))
        style.configure('Mode.TButton', font=('Microsoft JhengHei UI', 11), padding=(6, 6))
        controls = ttk.Frame(base)
        controls.pack(fill='x', pady=(0, 10))
        self.buttons = []
        self.mode_buttons = {}
        for i, (key, (title, hint)) in enumerate(MODES.items()):
            controls.columnconfigure(i % 3, weight=1, uniform='modes')
            button = ttk.Button(controls, text=title + '\n' + hint, style='Mode.TButton',
                                command=lambda action=key: self.action(action))
            button.grid(row=i // 3, column=i % 3, padx=3, pady=3, sticky='nsew')
            self.mode_buttons[key] = button
            self.buttons.append(button)
        self.status_var = tk.StringVar(value=self.status)
        ttk.Label(base, textvariable=self.status_var, font=('Microsoft JhengHei UI', 13, 'bold'),
                  wraplength=740).pack(anchor='w', pady=(0, 10))
        self.detail_var = tk.StringVar()
        ttk.Label(base, textvariable=self.detail_var, font=('Microsoft JhengHei UI', 11),
                  wraplength=740).pack(anchor='w', pady=(0, 3))
        self.vram_history = VramHistory(ROOT / 'vram-history.sqlite3')
        vram_row = ttk.Frame(base)
        vram_row.pack(fill='x', pady=(0, 4))
        self.vram_button = ttk.Button(vram_row, text='查看 VRAM 紀錄', command=self.show_vram_history)
        self.vram_button.pack(side='right')
        self.vram_label = ttk.Label(vram_row, text='VRAM　讀取中', font=('Microsoft JhengHei UI', 11, 'bold'),
                                    wraplength=540)
        self.vram_label.pack(side='left', fill='x', expand=True)
        self.ram_warnings = RamWarnings(ROOT / 'basalt-35b.log')
        ram_row = ttk.Frame(base)
        ram_row.pack(fill='x', pady=(0, 12))
        ttk.Button(ram_row, text='查看 RAM 警告紀錄', command=self.show_ram_history).pack(side='right')
        self.ram_label = ttk.Label(ram_row, text='RAM 警告　讀取中', font=('Microsoft JhengHei UI', 11),
                                   wraplength=540)
        self.ram_label.pack(side='left', fill='x', expand=True)
        prefs = ttk.Frame(base)
        prefs.pack(fill='x')
        self.auto_var = tk.BooleanVar(value=not AUTOSTART_OFF.exists())
        self.protect_var = tk.BooleanVar(value=self.guard_enabled)
        self.tray_var = tk.BooleanVar(value=self.settings.get('tray', True))
        for title, var in [('正常開機進入日常', self.auto_var), ('VRAM 待命保護', self.protect_var),
                           ('關閉時縮到系統匣', self.tray_var)]:
            ttk.Checkbutton(prefs, text=title, variable=var, command=self.save_options).pack(side='left', padx=(0, 14))
        self.stop_button = ttk.Button(prefs, text='全部停止', command=lambda: self.action('stop'))
        self.stop_button.pack(side='right')
        album_row = ttk.Frame(base)
        album_row.pack(fill='x', pady=(12, 0))
        self.album_status = tk.StringVar(value='Immich 家庭相簿 · 檢查中')
        ttk.Label(album_row, textvariable=self.album_status, font=('Microsoft JhengHei UI', 11)).pack(side='left', padx=(0, 14))
        self.album_buttons = []
        for label, action in [('啟動相簿', 'album_start'), ('暫停相簿', 'album_pause')]:
            button = ttk.Button(album_row, text=label, command=lambda a=action: self.action(a))
            button.pack(side='left', padx=(0, 10))
            self.album_buttons.append(button)
        self.endpoint_var = tk.StringVar(value=f'Hermes 連線：http://127.0.0.1:{PORT}/v1')
        ttk.Label(base, textvariable=self.endpoint_var,
                  font=('Microsoft JhengHei UI', 11)).pack(anchor='w', pady=(10, 4))
        ttk.Label(base, text='顯存達 95% 且模型連續待命 10 秒時卸載，下次請求自動載入。異常開機時暫停自動啟動。',
                  font=('Microsoft JhengHei UI', 10), wraplength=740).pack(anchor='w')
        footer = ttk.Frame(base)
        footer.pack(fill='x', pady=(8, 0))
        ttk.Button(footer, text='開啟執行紀錄資料夾', command=lambda: os.startfile(ROOT)).pack(side='left')
        ttk.Button(footer, text='結束控制台並卸載模型', command=self.close).pack(side='right')
        self.pearl_watch = PearlWatchTab(self.tabs, MINING / 'watch_pearl.ps1')
        if (ROOT / 'view_tabs' / 'viewer_panel.py').is_file():
            self.mount_view_tabs()
        self.tray = create_tray(self.events)
        self.window.protocol('WM_DELETE_WINDOW', self.hide_or_close)
        if login:
            threading.Thread(target=self.on_login, daemon=True).start()
        threading.Thread(target=self.monitor, daemon=True).start()
        self.window.after(150, self.tick)

    def show_vram_history(self):
        try:
            rows = self.vram_history.events()
            sessions = self.vram_history.sessions()
        except sqlite3.Error as exc:
            messagebox.showerror('無法讀取 VRAM 紀錄', str(exc), parent=self.window)
            return
        view = tk.Toplevel(self.window)
        view.title('VRAM 警告與顯卡取樣 · RTX 5080')
        view.geometry('900x540')
        tabs = ttk.Notebook(view)
        tabs.pack(fill='both', expand=True, padx=10, pady=10)
        events = ttk.Frame(tabs, padding=8)
        samples = ttk.Frame(tabs, padding=8)
        tabs.add(events, text=' 警告與異常 ')
        tabs.add(samples, text=' 每次監看最後 10 分鐘 ')
        ttk.Label(events, text='90% 偏高　95% 過高　同等級連續取樣合併顯示，保留峰值與當時溫度、功耗。').pack(anchor='w')

        def acknowledge():
            try:
                self.vram_history.mark_read(rows[0][0])
            except sqlite3.Error as exc:
                messagebox.showerror('無法標記已讀', str(exc), parent=view)
                return
            view.destroy()

        if rows:
            ttk.Button(events, text='將本次顯示的紀錄標為已讀', command=acknowledge).pack(side='bottom', anchor='e')
        history = ScrolledText(events, wrap='word', font=('Microsoft JhengHei UI', 10))
        history.pack(fill='both', expand=True, pady=6)
        for level, color in COLORS.items():
            history.tag_configure(level, foreground=color)
        for _, start, last, level, mode, detail, raw, count, seen in rows:
            period = stamp(start) if count == 1 else f'{stamp(start)} ～ {stamp(last)}'
            history.insert('end', f'{"已讀" if seen else "未讀"}　{period}　{mode}　{count} 次取樣\n')
            history.insert('end', f'{level}　{detail}\n', level)
            if level == '異常' and raw:
                history.insert('end', f'原始讀值　{raw}\n')
            history.insert('end', '\n')
        if not rows:
            history.insert('end', '尚無 VRAM 警告或異常')
        history.configure(state='disabled')
        ttk.Label(samples, text='保留最近 7 天的顯卡取樣。選擇監看時段，查看結束或中斷前的最後 10 分鐘。').pack(anchor='w')
        options = [f'{stamp(start)} ～ {stamp(end)}' for start, end in sessions]
        picker = ttk.Combobox(samples, state='readonly', values=options, width=54)
        picker.pack(anchor='w', pady=6)
        body = ScrolledText(samples, wrap='word', font=('Microsoft JhengHei UI', 10))
        body.pack(fill='both', expand=True)

        def select_session(event=None):
            try:
                readings = self.vram_history.samples(*sessions[picker.current()])
            except sqlite3.Error as exc:
                messagebox.showerror('無法讀取顯卡取樣', str(exc), parent=view)
                return
            body.configure(state='normal')
            body.delete('1.0', 'end')
            for when, level, mode, detail, raw in readings:
                body.insert('end', f'{stamp(when)}　{mode}　{level}　{detail}\n')
                if level == '異常' and raw:
                    body.insert('end', f'原始讀值　{raw}\n')
            body.configure(state='disabled')

        if sessions:
            picker.current(1 if len(sessions) > 1 else 0)
            picker.bind('<<ComboboxSelected>>', select_session)
            select_session()
        else:
            body.configure(state='disabled')

    def show_ram_history(self):
        try:
            rows = self.ram_warnings.history()
        except sqlite3.Error as exc:
            messagebox.showerror('無法讀取 RAM 警告紀錄', str(exc), parent=self.window)
            return
        view = tk.Toplevel(self.window)
        view.title('RAM 警告紀錄（最新在上）')
        view.geometry('800x460')
        body = ScrolledText(view, wrap='word', font=('Microsoft JhengHei UI', 10))
        body.pack(fill='both', expand=True)
        body.insert('1.0', '\n\n'.join(f'{stamp}　{message}\n{raw}' for _, stamp, message, raw in rows) or '尚無紀錄')
        body.configure(state='disabled')

        def acknowledge():
            try:
                self.ram_warnings.mark_read(rows[0][0])
            except sqlite3.Error as exc:
                messagebox.showerror('無法標記已讀', str(exc), parent=view)
                return
            view.destroy()

        if rows:
            ttk.Button(view, text='將本次顯示的紀錄標為已讀', command=acknowledge).pack(anchor='e', padx=8, pady=6)

    def mount_view_tabs(self):
        """The three view-only tabs; the console works as before if they cannot load."""
        try:
            sys.path.insert(0, str(ROOT / 'view_tabs'))
            from viewer_panel import add_view_tabs
            self.view_rigs, self.view_thermo = add_view_tabs(self)
        except Exception as exc:
            page = ttk.Frame(self.tabs, padding=28)
            self.tabs.add(page, text='  礦機／溫濕度  ')
            ttk.Label(page, text=f'查看分頁無法載入：{exc}', foreground='#b42318', wraplength=740).pack(anchor='w')

    def wrapping(self, label):
        """A label that wraps to the window width (used by the view-only tabs)."""
        label.configure(wraplength=self.wrap)
        self.wrapped.append(label)
        return label

    def resized(self, width):
        wrap = max(360, width - 70)
        if abs(wrap - self.wrap) < 20:
            return
        self.wrap = wrap
        for label in self.wrapped:
            label.configure(wraplength=wrap)

    def say(self, text):
        self.events.put(('message', text))

    def hide_or_close(self):
        if self.tray_var.get() and self.tray.visible:
            self.window.withdraw()
        elif self.tray_var.get():
            self.window.iconify()
        else:
            self.close()

    def save_options(self):
        try:
            if self.auto_var.get():
                AUTOSTART_OFF.unlink(missing_ok=True)
            else:
                AUTOSTART_OFF.touch()
                self.pending_login = False
            self.guard_enabled = self.protect_var.get()
            write_json(SETTINGS, {'guard': self.guard_enabled, 'tray': self.tray_var.get()})
        except OSError as exc:
            messagebox.showerror('無法儲存偏好', str(exc), parent=self.window)

    def on_login(self):
        try:
            decision = check_boot(MINING)
            if decision != 'clean':
                self.events.put(('boot', decision))
                return
            power_plan(False)
            self.say('正常開機，等待挖礦看守及顯示卡就緒…')
            for _ in range(300):
                if not self.pending_login or self.closed or AUTOSTART_OFF.exists():
                    return
                if miners() and not (MINING / 'HOLD').exists():
                    self.events.put(('boot', 'ready'))
                    return
                time.sleep(2)
            self.events.put(('boot', 'timeout'))
        except Exception as exc:
            self.events.put(('boot', f'檢查失敗 {exc}'))

    def check_vram(self, level, current, live):
        idle = self.guard_enabled and self.machine.job and is_idle(current, live)
        release = self.guard.observe(level, idle)
        if self.guard.invalid == 2:
            self.events.put(('gpu_alert', '顯卡連續讀取異常，請查看 VRAM 紀錄。'))
        if not release or not self.switch.lock.acquire(blocking=False):
            return
        try:
            cfg = model_config(QWEN)
            if self.machine.job and current.get('model') == cfg['model_name'] and self.guard.unload(PORT, cfg['model_name']):
                self.released = True
                self.events.put(('gpu_alert', '顯存保護已卸載待命模型，下次請求會重新載入。'))
        except requests.RequestException as exc:
            self.say(f'顯存保護暫時無法卸載模型：{exc}')
        finally:
            self.switch.lock.release()

    def change_mode(self, action, allow_start=False):
        if action in ('album_start', 'album_pause'):
            self.switch.run(action, self.say)
            return
        if self.machine.job and action != 'stop':
            status = api_status()
            if status.get('loaded') and not is_idle(status, api_live()):
                raise RuntimeError('Hermes 正在執行或排隊，請等本輪完成再切換。')
        if action == 'stop':
            MODE_HOLD.unlink(missing_ok=True)
        if action != 'quiet':
            power_plan(False)
        dedicated = MINING / 'console-dedicated'
        if action != 'mining':
            dedicated.unlink(missing_ok=True)
        self.switch.run(action, self.say, allow_start=allow_start)
        if action in ('quiet', 'game', QWEN):
            MODE_HOLD.touch()
        if action == 'mining':
            dedicated.touch()
        if action == 'quiet':
            power_plan(True)
        if action in ('daily', 'shared35', QWEN) and self.released and not api_status().get('loaded'):
            with requests.Session() as client:
                client.trust_env = False
                client.post(f'http://127.0.0.1:{PORT}/v1/load', json={}, timeout=180).raise_for_status()
        self.released = False
        self.events.put(('mode', 'daily' if action == 'shared35' else action))

    def action(self, action):
        if action == 'show':
            self.window.deiconify()
            self.window.lift()
            return
        if action == 'exit':
            self.close()
            return
        if self.switch.lock.locked() or self.changing:
            if action == 'stop':
                self.switch.machine.cancel.set()
                self.window.after(500, lambda: self.action('stop'))
            return
        allow_start = action in ('daily', 'light', 'mining') and not miners()
        if allow_start and not messagebox.askyesno(
            '開始本機挖礦', '這個模式需要啟動挖礦，是否開始？', parent=self.window, default='no'
        ):
            return
        if action not in ('album_start', 'album_pause'):
            self.pending_login = False
        self.error = ''
        self.changing = True
        def run():
            try:
                self.change_mode(action, allow_start)
            except Exception as exc:
                self.events.put(('error', str(exc)))
            finally:
                self.events.put(('changed', None))
        threading.Thread(target=run, daemon=True).start()

    def monitor(self):
        while not self.closed:
            try:
                mining = miners()
                current = None
                live = {}
                if self.machine.job:
                    if mining and not self.machine.shared and not self.switch.lock.locked():
                        self.machine.stop_model(self.say)
                        self.events.put(('error', '其他入口已啟動挖礦，模型已停止以避免搶用顯卡。'))
                    else:
                        try:
                            current = api_status()
                            if self.machine.shared and current.get('loaded') and self.switch.lock.acquire(blocking=False):
                                try:
                                    if self.machine.job and self.machine.shared:
                                        self.machine.prioritize_workers()
                                finally:
                                    self.switch.lock.release()
                        except requests.RequestException:
                            pass
                detail = f'可用記憶體 {psutil.virtual_memory().available / 1024**3:.1f} GiB'
                if current and current.get('loaded'):
                    try:
                        live = api_live()
                    except requests.RequestException:
                        pass
                mode = mode_text(mining, self.machine.job, current, live)
                raw, error = gpu_reading()
                try:
                    vram = self.vram_history.record(mode, raw, error)
                except sqlite3.Error as exc:
                    vram = ('異常', f'無法儲存紀錄　{exc}', None)
                if current and current.get('loaded'):
                    self.released = False
                self.check_vram(vram[0], current, live)
                rates = mining_rate_text(mining) + '　｜　' + model_rate_text(current, live, self.machine.job)
                detail += '\n' + rates
                self.events.put(('snapshot', {'mining': bool(mining), 'model': current, 'live': live, 'detail': detail,
                                              'vram': vram, 'ram_warning': self.ram_warnings.poll(), 'album_online': album_online()}))
            except Exception as exc:
                self.events.put(('detail', f'狀態讀取暫時失敗：{exc}'))
            time.sleep(2)

    def tick(self):
        self.endpoint_var.set(f'Hermes 連線：http://127.0.0.1:{PORT}/v1')
        request_path = ROOT / 'console-request.json'
        if request_path.exists() and not self.switch.lock.locked():
            request = read_json(request_path, {})
            request_path.unlink(missing_ok=True)
            if time.time() - request.get('at', 0) < 30 and request.get('action') in ACTIONS:
                self.last_request = request.get('id')
                self.action(QWEN if request['action'] == SWIFT else request['action'])
                if self.closed:
                    return
        while not self.events.empty():
            kind, data = self.events.get()
            if kind == 'show':
                self.action('show')
            elif kind == 'quit':
                self.close()
                if self.closed:
                    return
            elif kind == 'boot' and self.pending_login:
                self.pending_login = False
                if data == 'ready':
                    self.action('shared35')
                elif data in ('hold', 'disabled'):
                    self.mode = 'stop'
                else:
                    self.mode = 'protected'
                    self.status = '等待礦工逾時，請檢查挖礦紀錄。' if data == 'timeout' else '上次異常關機或無法確認開機狀態，請手動選擇模式。'
            elif kind == 'mode':
                self.mode = data
            elif kind == 'changed':
                self.changing = False
            elif kind == 'gpu_alert':
                self.status = data
                if self.tray.visible and self.tray.HAS_NOTIFICATION:
                    try:
                        self.tray.notify(data, '本機 AI 控制台')
                    except OSError:
                        pass
            elif kind in ('message', 'error'):
                self.status = data
                if kind == 'error':
                    self.error = data
            elif kind == 'detail':
                self.detail_var.set(data)
            elif kind == 'snapshot':
                self.album_status.set('Immich 家庭相簿 · ' + ('線上' if data['album_online'] else '離線'))
                self.detail_var.set(data['detail'])
                warning, color = data['ram_warning']
                self.ram_label.configure(text=warning, foreground=color)
                level, detail, unread = data['vram']
                self.vram_label.configure(text=f'VRAM {level}　{detail}', foreground=COLORS[level])
                self.vram_button.configure(text='查看 VRAM 紀錄' + (f'（未讀 {unread}）' if unread else ''))
                if not self.changing and not self.pending_login and self.mode != 'protected' and not self.error:
                    if data['model'] and data['model'].get('loaded'):
                        self.status = PROFILES[self.machine.profile][0] + ' 解限模型已就緒' + (' · 回覆中' if (data['model'].get('activity') or {}).get('in_flight') else '')
                        if self.machine.shared and data['mining']:
                            self.status += ' · 挖礦中（Hermes 優先）'
                    elif self.machine.job and self.released:
                        self.status = '顯存保護已卸載 35B，Hermes 下次請求會重新載入。'
                    elif data['mining']:
                        self.status = '本機挖礦中'
                    elif self.machine.job:
                        self.status = '模型未回應；請查看執行紀錄'
                    else:
                        self.status = '模型與挖礦均未運行'
        title = MODES.get(self.mode, ('保護模式' if self.mode == 'protected' else '全部停止',))[0]
        self.mode_title.configure(text='本機 AI 控制台　·　' + ('開機檢查中' if self.pending_login else title))
        self.status_var.set(self.status)
        for key, button in self.mode_buttons.items():
            button.state(['pressed' if key == self.mode else '!pressed'])
        for button in self.buttons:
            button['state'] = 'disabled' if self.changing else 'normal'
        for index, button in enumerate(self.album_buttons):
            exclusive = self.machine.job and self.machine.profile == SWIFT
            button['state'] = 'disabled' if self.switch.lock.locked() or (index == 0 and exclusive) else 'normal'
        job = self.machine.job
        try:
            owned_pids = job.pids() if job else []
        except OSError:
            owned_pids = []
        state = {'pid': os.getpid(), 'status': self.status, 'error': self.error, 'last_request': self.last_request,
                 'busy': self.switch.lock.locked() or self.changing, 'prepared': self.prepared, 'closed': False,
                 'mode': self.mode, 'pending_login': self.pending_login, 'vram_protection': self.guard_enabled,
                 'released': self.released, 'tray': self.tray.visible, 'window': self.window.state(),
                'owned_pids': owned_pids, 'mining_confirmation_enabled': True, 'shared35': self.machine.shared,
                 'detail': self.detail_var.get(), 'ram_warning': self.ram_label.cget('text'),
                 'vram': self.vram_label.cget('text'), 'vram_history': self.vram_button.cget('text'), 'updated': time.time()}
        write_json(ROOT / 'console-state.json', state)
        self.window.after(250, self.tick)

    def close(self):
        if self.switch.lock.locked() or self.changing:
            self.machine.cancel.set()
            self.say('正在結束目前切換步驟，完成後可關閉視窗。')
            return
        self.closed = True
        self.tray.stop()
        try:
            self.machine.stop_model(lambda text: None)
        except Exception as exc:
            self.error = str(exc)
        write_json(ROOT / 'console-state.json', {'pid': os.getpid(), 'closed': True, 'error': self.error})
        self.window.destroy()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--action', choices=ACTIONS)
    parser.add_argument('--login', action='store_true')
    args = parser.parse_args()
    if args.action:
        state = read_json(ROOT / 'console-state.json', {})
        if state.get('closed', True) or time.time() - state.get('updated', 0) > 10:
            raise RuntimeError('請先開啟本機 AI 控制台。')
        if args.action == 'mining' and not state.get('mining_confirmation_enabled'):
            raise RuntimeError('本機模型優先。現行控制台沒有確認視窗，請先取得使用者同意，再以控制台手動切換。')
        request = {'id': uuid.uuid4().hex, 'action': args.action, 'at': time.time()}
        write_json(ROOT / 'console-request.json', request)
        print(json.dumps(request))
        return
    lock = (ROOT / 'console.lock').open('a+b')
    lock.seek(0)
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        if not args.login:
            write_json(ROOT / 'console-request.json', {'id': uuid.uuid4().hex, 'action': 'show', 'at': time.time()})
        return
    Panel(login=args.login).window.mainloop()


if __name__ == '__main__':
    main()
