"""Render the same five-second snapshot as Pearl's standalone watch window."""
import json
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import ttk


def read_snapshot(script, best, miner):
    process = subprocess.run(
        ['powershell.exe', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
         '-File', str(script), '-PanelSnapshot', '-PreviousBest', str(best), '-PreviousMiner', str(miner)],
        capture_output=True, encoding='utf-8', errors='replace', timeout=12,
        creationflags=subprocess.CREATE_NO_WINDOW)
    if process.returncode:
        raise RuntimeError(process.stderr.strip() or '監看腳本讀取失敗')
    return json.loads(process.stdout)


class PearlWatchTab(ttk.Frame):
    def __init__(self, notebook, script):
        super().__init__(notebook, padding=12)
        notebook.add(self, text='  本機挖礦監看  ')
        self.script = script
        self.notebook = notebook
        self.results = queue.Queue()
        self.best = 0.0
        self.miner = 0
        self.pending = False
        self.next_read = 0
        self.body = tk.Text(self, wrap='word', font=('Microsoft JhengHei UI', 11),
                            background='#ffffff', foreground='#20252a', relief='flat',
                            padx=14, pady=12, spacing1=2, state='disabled')
        scroll = ttk.Scrollbar(self, command=self.body.yview)
        self.body.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.body.pack(fill='both', expand=True)
        for name, color in {'Cyan':'#075674', 'Green':'#176a3d', 'DarkGray':'#555e65',
                            'DarkYellow':'#855206', 'Yellow':'#855206'}.items():
            self.body.tag_configure(name, foreground=color)
        self.display([{'text':'讀取本機挖礦資訊中…'}])
        self.after(100, self.poll)

    def display(self, rows):
        top = self.body.yview()[0]
        self.body.configure(state='normal')
        self.body.delete('1.0', 'end')
        for row in rows:
            self.body.insert('end', row['text'] + '\n', row.get('color') or 'Gray')
        self.body.yview_moveto(top)
        self.body.configure(state='disabled')

    def fetch(self):
        try:
            self.results.put(read_snapshot(self.script, self.best, self.miner))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
            self.results.put({'rows':[{'text':f'本機監看暫時無法更新：{exc}', 'color':'Yellow'}]})

    def poll(self):
        try:
            frame = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.pending = False
            self.best = frame.get('best', self.best)
            self.miner = frame.get('miner', self.miner)
            self.display(frame['rows'])
        now = time.monotonic()
        if self.notebook.select() == str(self) and not self.pending and now >= self.next_read:
            self.pending = True
            self.next_read = now + 5
            threading.Thread(target=self.fetch, daemon=True).start()
        self.after(250, self.poll)
