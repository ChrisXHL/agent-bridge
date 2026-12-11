"""Local patch: per-assistant model and reasoning effort.

Each connection may name a model and a reasoning effort for its execution tool; empty
means the tool's own default (CLAUDE_MODEL / AGY_MODEL / Codex config). The lists shown
in the panel come from the tools themselves where they can report them, so a new model
appears without a code change."""
import re
import subprocess
import threading
import time

EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
EFFORT_LABELS = {'low': '低', 'medium': '中', 'high': '高', 'xhigh': '很高', 'max': '最高'}
MODEL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,79}$')
# Backends whose turns accept a separate effort setting; agy encodes effort in the model name.
EFFORT_BACKENDS = ('codex', 'claude')

CLAUDE_MODELS = [
    {'id': 'opus', 'label': 'Opus（最强）'},
    {'id': 'sonnet', 'label': 'Sonnet（均衡）'},
    {'id': 'haiku', 'label': 'Haiku（省钱、快）'},
    {'id': 'fable', 'label': 'Fable'},
]

_cache = {}
_lock = threading.Lock()
TTL = 3600


def valid_model(model):
    return model == '' or bool(MODEL_RE.match(model))


def valid_effort(effort):
    return effort == '' or effort in EFFORTS


def _cached(key, loader):
    with _lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < TTL:
            return hit[1]
    try:
        value = loader()
    except Exception:
        value = None
    if value:
        with _lock:
            _cache[key] = (time.time(), value)
        return value
    return hit[1] if hit else []


def _codex_models(client):
    data = client.request('model/list', {}).get('data') or []
    out = []
    for m in data:
        mid = m.get('model') or m.get('id')
        if not mid:
            continue
        label = m.get('displayName') or mid
        out.append({'id': mid, 'label': label + ('（默认）' if m.get('isDefault') else '')})
    return out


def _agy_models():
    from gemini_runtime import resolve_gemini_binary, child_env
    binary = resolve_gemini_binary()
    r = subprocess.run([binary, 'models'], capture_output=True, text=True, timeout=60, env=child_env(binary))
    out = []
    for line in r.stdout.splitlines():
        parts = line.split('\t')
        if len(parts) == 2 and MODEL_RE.match(parts[0].strip()):
            out.append({'id': parts[0].strip(), 'label': parts[1].strip()})
    return out


def choices(backend, codex_client=None):
    if backend == 'claude':
        models = CLAUDE_MODELS
    elif backend == 'gemini':
        models = _cached('gemini', _agy_models)
    else:
        models = _cached('codex', lambda: _codex_models(codex_client)) if codex_client else []
    return {'backend': backend, 'models': models,
            'efforts': [{'id': e, 'label': EFFORT_LABELS[e]} for e in EFFORTS] if backend in EFFORT_BACKENDS else []}


def label(backend, model, effort):
    """Short text for cards and task details, e.g. 'Haiku · 低'."""
    parts = []
    if model:
        names = {m['id']: m['label'] for m in (CLAUDE_MODELS if backend == 'claude' else [])}
        parts.append(re.sub(r'（.*?）', '', names.get(model, model)))
    if effort and backend in EFFORT_BACKENDS:
        parts.append('推理' + EFFORT_LABELS.get(effort, effort))
    return ' · '.join(parts) or '默认模型'


def default_run(backend, codex_client=None, codex_effort='medium'):
    """The tool's own default model / effort (what an assistant with no setting runs), or None
    when the tool's subagents cannot be given a model (agy)."""
    import os
    if backend == 'claude':
        return {'model': os.getenv('CLAUDE_MODEL') or 'opus', 'effort': ''}
    if backend == 'codex':
        model = next((m['id'] for m in choices('codex', codex_client)['models'] if '（默认）' in m['label']), '')
        if not model:
            try:
                import tomllib
                from pathlib import Path
                model = tomllib.loads((Path.home() / '.codex/config.toml').read_text()).get('model', '')
            except Exception:
                model = ''
        return {'model': model, 'effort': codex_effort} if model else None
    return None


def supervisor_note(backend, run, codex_client=None, codex_effort='medium'):
    """Local patch: an assistant on a cheaper model still gets its 严格监督 reviewer on the
    tool's default model. Returned text is appended to the turn sent to the agent."""
    if not run or backend not in EFFORT_BACKENDS:
        return ''
    default = default_run(backend, codex_client, codex_effort)
    if not default:
        return ''
    if (run.get('model') or default['model']) == default['model'] and \
            (run.get('effort') or default['effort']) == default['effort']:
        return ''
    how = ('spawn_agent 的 model / reasoning_effort 字段' if backend == 'codex'
           else 'Agent（子代理）工具的 model 参数')
    target = default['model'] + (f'（推理强度 {default["effort"]}）' if default['effort'] else '')
    return ('\n\n[Bridge 模型设置] 本任务按助手设置使用较省的模型执行。调用「严格监督」派出独立监督员时，'
            f'监督员改用本执行工具的默认模型 {target}：创建监督员时用{how}明确指定，'
            '这是用户的明确要求，优先于技能里“沿用当前模型”的说法。其他子代理照常沿用本任务的设置。')
