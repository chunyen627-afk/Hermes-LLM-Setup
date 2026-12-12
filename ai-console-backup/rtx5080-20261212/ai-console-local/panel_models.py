"""The two local runtimes and the route new Hermes chats use while a model is loaded."""
import json
import os
from pathlib import Path

import yaml

from local_port import replace_bytes

ROOT = Path(__file__).resolve().parent
HERMES_HOME = Path(os.environ['LOCALAPPDATA']) / 'hermes'
QWEN = 'ai35'
SWIFT = 'ai'
PROFILES = {
    QWEN: ('Qwen4 35B', 'model-35b.json', 'qwen4-local-5080', 65536),
    SWIFT: ('Swift 125B', 'model.json', 'strata-local-5080', 262144),
}


def config_path(profile):
    return ROOT / PROFILES[profile][1]


def model_config(profile):
    return json.loads(config_path(profile).read_bytes())


def hermes_route(profile, *, install=False):
    path = HERMES_HOME / 'config.yaml'
    original = path.read_bytes()
    config = yaml.safe_load(original)
    model = config['model']
    providers = config['providers']
    managed = {entry[2] for entry in PROFILES.values()}
    if not install and model.get('provider') not in managed:
        return
    label, _, provider, context = PROFILES[profile]
    backend = model_config(profile)
    name = backend['model_name']
    url = f"http://127.0.0.1:{backend['port']}/v1"
    record = providers.setdefault(provider, {})
    key = record.get('api_key') or 'local'
    record.update(name=f'本機 {label}（解限版）', base_url=url, api_key=key,
                  model=name, discover_models=True, context_length=context)
    record.setdefault('models', {}).setdefault(name, {})['context_length'] = context
    model.update(provider=provider, default=name, base_url=url, api_key=key,
                 context_length=context, max_tokens=8192)
    vision = config['auxiliary']['vision']
    vision.update(provider='custom', model=name, base_url=url, api_key=key)
    if install:
        config['agent']['reasoning_effort'] = 'low'
    if config != yaml.safe_load(original):
        replace_bytes(path, original, yaml.safe_dump(config, allow_unicode=True, sort_keys=False).encode('utf-8'))
