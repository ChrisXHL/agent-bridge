"""Messages a Feishu bot received but could not hand to Bridge.

Each bot keeps its inbound messages in feishu-apps/<app>/inbox.sqlite3. A row with
no task_id and at least one recorded submit failure is stuck: the worker keeps
retrying it, and the panel lists it so the owner can see why or cancel it.
"""
import sqlite3
from pathlib import Path

CANCELLED = 'cancelled'


def _inboxes(state_dir):
    folder = Path(state_dir) / 'feishu-apps'
    return sorted(folder.glob('*/inbox.sqlite3')) if folder.is_dir() else []


def _has_columns(db):
    names = {row[1] for row in db.execute('PRAGMA table_info(inbound)')}
    return 'submit_failures' in names


def list_stuck(state_dir, connection_names=None):
    names = connection_names or {}
    items = []
    for path in _inboxes(state_dir):
        try:
            db = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)
            db.row_factory = sqlite3.Row
            if not _has_columns(db):
                continue
            rows = db.execute("""SELECT message_id, connection_id, chat_type, text, submit_failures,
                    submit_error, submit_first_failed, submit_notice_id, created_at
                FROM inbound WHERE task_id IS NULL AND COALESCE(submit_failures,0) > 0
                ORDER BY created_at""").fetchall()
        except sqlite3.Error:
            continue
        finally:
            try:
                db.close()
            except Exception:
                pass
        for row in rows:
            item = dict(row)
            item['app'] = path.parent.name
            item['assistant'] = names.get(item.get('connection_id')) or path.parent.name
            item['text'] = (item.get('text') or '')[:200]
            item['notified'] = bool(item.pop('submit_notice_id'))
            items.append(item)
    return items


def cancel(state_dir, app, message_id):
    """Stop retrying a stuck message. Returns True when one was cancelled."""
    if not app or '/' in app or app.startswith('.'):
        return False
    path = Path(state_dir) / 'feishu-apps' / app / 'inbox.sqlite3'
    if not path.is_file():
        return False
    with sqlite3.connect(path, timeout=10) as db:
        changed = db.execute("""UPDATE inbound SET task_id=?, notified_status='已停止'
            WHERE message_id=? AND task_id IS NULL""", (CANCELLED, message_id)).rowcount
    return changed == 1
