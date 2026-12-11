"""Display names for Feishu senders shown in the task panel.

Names are looked up in the background with the receiving bot's own identity
(group member list first, then contact info) and cached on disk, so the panel
never waits on Feishu and never guesses a name.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from urllib.parse import quote

RETRY_AFTER = 3600  # a chat/user that failed is not retried for an hour

_lock = threading.Lock()
_queue: dict[tuple, dict] = {}
_tried: dict[tuple, float] = {}
_worker: threading.Thread | None = None
_cache: dict[str, dict] = {}
_cache_mtime: float | None = None


def cache_path(root) -> Path:
    return Path(root) / 'feishu-user-names.json'


def _load(path: Path) -> dict:
    global _cache, _cache_mtime
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _cache
    if mtime != _cache_mtime:
        try:
            data = json.loads(path.read_text())
            _cache = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _cache = {}
        _cache_mtime = mtime
    return _cache


def name(root, open_id: str) -> str | None:
    with _lock:
        entry = _load(cache_path(root)).get(open_id)
    return (entry or {}).get('name') or None


def _save(root, names: dict[str, str]):
    path = cache_path(root)
    with _lock:
        data = dict(_load(path))
        stamp = time.time()
        for oid, value in names.items():
            if value:
                data[oid] = {'name': value[:40], 'at': stamp}
        tmp = path.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        tmp.chmod(0o600)
        tmp.replace(path)
        _load(path)


def request(root, app_id: str, app_secret: str, chat_id: str, chat_type: str, open_id: str):
    """Queue a background lookup; returns immediately."""
    global _worker
    if not (app_id and app_secret and open_id.startswith('ou_')):
        return
    key = (app_id, chat_id if chat_type == 'group' else open_id)
    with _lock:
        if key in _queue or time.time() - _tried.get(key, 0) < RETRY_AFTER:
            return
        _queue[key] = {'root': str(root), 'app_id': app_id, 'app_secret': app_secret,
                       'chat_id': chat_id, 'chat_type': chat_type, 'open_id': open_id}
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, name='feishu-names', daemon=True)
            _worker.start()


def _run():
    from feishu_probe import _call
    tokens: dict[str, str] = {}
    while True:
        with _lock:
            if not _queue:
                return
            key, job = _queue.popitem()
            _tried[key] = time.time()
        try:
            token = tokens.get(job['app_id'])
            if not token:
                auth = _call('/auth/v3/tenant_access_token/internal',
                             body={'app_id': job['app_id'], 'app_secret': job['app_secret']})
                token = tokens[job['app_id']] = auth.get('tenant_access_token') or ''
            if not token:
                continue
            found: dict[str, str] = {}
            if job['chat_type'] == 'group':
                page = ''
                for _ in range(20):
                    path = (f"/im/v1/chats/{quote(job['chat_id'])}/members?member_id_type=open_id&page_size=100"
                            + (f'&page_token={quote(page)}' if page else ''))
                    result = _call(path, token=token)
                    if result.get('code') != 0:
                        break
                    data = result.get('data') or {}
                    for item in data.get('items') or []:
                        if item.get('member_id') and item.get('name'):
                            found[item['member_id']] = item['name']
                    page = data.get('page_token') or ''
                    if not data.get('has_more') or not page:
                        break
            if job['open_id'] not in found:
                result = _call(f"/contact/v3/users/{quote(job['open_id'])}?user_id_type=open_id", token=token)
                user = ((result.get('data') or {}).get('user') or {}) if result.get('code') == 0 else {}
                if user.get('name'):
                    found[job['open_id']] = user['name']
            if found:
                _save(job['root'], found)
        except Exception:
            # Best effort only: the panel falls back to a neutral label.
            continue
