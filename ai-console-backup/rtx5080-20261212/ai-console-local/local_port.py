import json
import os
import socket
import tempfile
from pathlib import Path


DEFAULT_PORT = 31237
FALLBACK_PORTS = (32237, 34237, 36237, 38237, 40237, 42237, 44237, 46237)


def configured_port(model_path):
    return int(json.loads(model_path.read_text(encoding='utf-8-sig'))['port']) if model_path.exists() else DEFAULT_PORT


def can_listen(port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(('127.0.0.1', port))
            listener.listen(1)
        return True
    except OSError as exc:
        if exc.winerror in (10013, 10048):
            return False
        raise


def replace_bytes(path, expected, updated):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        handle.write(updated)
    try:
        if path.read_bytes() != expected:
            raise RuntimeError(f'{path.name} 已由其他程序修改，請重試。')
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def select_port(model_path, hermes_home, excluded=()):
    current = configured_port(model_path)
    if current in excluded:
        raise RuntimeError('兩個模型不能共用相同的設定埠。')
    if can_listen(current):
        return current
    selected = next((p for p in (DEFAULT_PORT, *FALLBACK_PORTS)
                     if p != current and p not in excluded and can_listen(p)), None)
    if selected is None:
        raise RuntimeError('Windows 無可用的本機模型連接埠，請檢查保留埠與使用中的服務。')
    old_url = f'http://127.0.0.1:{current}/v1'.encode()
    new_url = f'http://127.0.0.1:{selected}/v1'.encode()
    changes = []
    for name in ('config.yaml', 'auth.json', 'provider_models_cache.json'):
        path = hermes_home / name
        if name != 'config.yaml' and not path.exists():
            continue
        before = path.read_bytes()
        after = before.replace(old_url, new_url)
        if after != before:
            changes.append((path, before, after))
    original = model_path.read_bytes()
    config = json.loads(original)
    config['port'] = selected
    changes.append((model_path, original, (json.dumps(config, ensure_ascii=False, indent=2)+'\n').encode()))
    applied = []
    try:
        for path, before, after in changes:
            replace_bytes(path, before, after)
            applied.append((path, before, after))
    except Exception:
        for path, before, after in reversed(applied):
            replace_bytes(path, after, before)
        raise
    return selected
