"""Foreground child owned by the console's Windows Job Object."""
from pathlib import Path
import json
import os
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from panel_models import QWEN, SWIFT, config_path, model_config
profile = sys.argv[1] if len(sys.argv) > 1 else SWIFT
cfg = model_config(profile)
path = config_path(profile)
if 'basalt' in cfg:
    backend = cfg['basalt']
    runtime = Path(backend['runtime'])
    context = cfg['args'][cfg['args'].index('--max-context') + 1]
    command = [
        backend['python'], '-X', 'utf8', '-u', '-m', 'serve.server',
        '--model', backend['model'], '--engine-bin', str(runtime / 'bin/basalt.exe'),
        '--alias', cfg['model_name'], '--host', '127.0.0.1', '--port', str(cfg['port']),
        '--max-context', context, '--kv', 'int8', '--drafter', 'dflash2', '--spec', '8',
        '--vision', 'dynamic', '--vision-exe', str(runtime / 'bin/basalt-vision.exe'),
        '--resident-experts', '--resident-budget-gib', '10', '--ram-reserve-mib', '4096',
        '--vram-reserve-mib', '2560', '--min-free-vram-mib', '10240',
        '--reasoning-effort', 'low',
        '--fit-max-tokens',
    ]
    with (ROOT / 'basalt-35b.log').open('a', encoding='utf-8') as log:
        status = subprocess.run(command, cwd=runtime, stdout=log, stderr=subprocess.STDOUT)
    raise SystemExit(status.returncode)
if profile == SWIFT and '--small-cache' in sys.argv[2:]:
    args = cfg['args']
    args[args.index('--resident-budget-gib') + 1] = '20'
    path = ROOT / 'model-125b-small.json'
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
    path.with_suffix('.shared-settings.json').write_bytes((ROOT / 'model.shared-settings.json').read_bytes())
runtime = Path(cfg['cwd'])
os.chdir(runtime)
os.environ['PYTHONUTF8'] = '1'
os.environ['PYTHONIOENCODING'] = 'utf-8'
for stream in (sys.stdout, sys.stderr):
    if stream is not None and hasattr(stream, 'reconfigure'):
        stream.reconfigure(encoding='utf-8', errors='replace')
os.environ['STRATA_COMPONENTS_DIR'] = str(ROOT / 'components')
if profile == QWEN:
    os.environ['PATH'] = os.pathsep.join([*cfg['lib_dirs'], os.environ['PATH']])
sys.path.insert(0, str(runtime))
sys.argv = ['serve.server', '--engine', 'strata', '--config', str(path),
            '--host', '127.0.0.1', '--port', str(cfg['port'])]
runpy.run_module('serve.server', run_name='__main__')
