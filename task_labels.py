"""Read-only task source labels from saved receipts, not connection-name guesses."""
from __future__ import annotations
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def labels(store):
    from feishu_groups import application_paths, group_routes
    from feishu_settings import load

    root = Path(store.db_path).parent
    config_path = getattr(store, 'feishu_label_config', root / 'feishu.json')
    inbox_path = getattr(store, 'feishu_label_inbox', root / 'feishu-inbox.sqlite3')
    result = {}
    app_names = {}
    with store.db() as db:
        # A receipt whose task link was lost still matches by its request id.
        by_request = {r['request_id']: r['task_id'] for r in db.execute(
            "SELECT request_id,task_id FROM messages WHERE request_id LIKE 'fs\\_%' ESCAPE '\\'")}
    for _, path, _inbox in application_paths(config_path, inbox_path):
        try:
            cfg = load(path)
        except (OSError, ValueError):
            continue
        if cfg.get('app_id'):
            app_names[cfg['app_id']] = str(cfg.get('app_name') or cfg.get('bot_name') or '').strip()
    for _, path, inbox in application_paths(config_path, inbox_path):
        if not inbox.is_file():
            continue
        try:
            config = load(path)
            assistant = str(config.get('app_name') or config.get('bot_name') or '').strip()
            if not assistant:
                continue
            groups = {r['chat_id']: r.get('name') for r in group_routes(config)}
            with closing(sqlite3.connect(inbox.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)) as db:
                db.row_factory = sqlite3.Row
                columns = {r[1] for r in db.execute('PRAGMA table_info(inbound)')}
                if not {'task_id', 'chat_id', 'chat_type', 'app_id', 'connection_id'} <= columns:
                    continue
                extra = ',sender_id,text,route_json,message_id' if {'sender_id', 'text'} <= columns else ''
                rows = db.execute('''SELECT task_id,chat_id,chat_type,connection_id''' + extra + ''' FROM inbound
                    WHERE app_id=? ORDER BY created_at,rowid''',
                    (config.get('app_id'),)).fetchall()
            for row in rows:
                task_id = row['task_id']
                if not task_id and 'message_id' in row.keys():
                    rid = 'fs_' + hashlib.sha256((config['app_id'] + ':' + row['message_id']).encode()).hexdigest()[:48]
                    task_id = by_request.get(rid)
                if not task_id or task_id in result:
                    continue
                if row['chat_type'] == 'group':
                    group = groups.get(row['chat_id']) or '群聊（名称未记录）'
                    label = f'{group}（{assistant}）'
                elif row['chat_type'] == 'p2p':
                    group = None
                    label = assistant
                else:
                    continue
                entry = {'source_label': label, 'assistant_name': assistant,
                         'chat_type': row['chat_type'], 'group_name': group,
                         '_connection_id': row['connection_id']}
                if extra:
                    entry.update(requester(root, config, app_names, row))
                result[task_id] = entry
        except (OSError, ValueError, sqlite3.Error):
            # A broken historical inbox must not prevent the task panel loading.
            continue
    with store.db() as db:
        connections = {r['id']: r['connection_id'] for r in db.execute('SELECT id,connection_id FROM tasks')}
        calls = [dict(r) for r in db.execute('''SELECT a.child_task,a.parent_task,a.target_name,
            (SELECT content FROM messages m WHERE m.task_id=a.child_task ORDER BY created_at LIMIT 1) AS content
            FROM assistant_calls a ORDER BY a.created_at''')]
    result = {tid: value for tid, value in result.items()
              if value['_connection_id'] == connections.get(tid)}
    # Internal tasks inherit only their verified root's chat, retaining their own assistant name.
    pending = calls
    for _ in range(3):
        remaining = []
        for call in pending:
            origin = result.get(call['parent_task'])
            if not origin:
                remaining.append(call)
                continue
            assistant = call['target_name']
            group = origin['group_name']
            result.setdefault(call['child_task'], {
                'source_label': f'{group}（{assistant}）' if group else assistant,
                'assistant_name': assistant, 'chat_type': origin['chat_type'],
                'group_name': group, '_connection_id': connections.get(call['child_task']),
                'requester': origin['assistant_name'], 'request_kind': 'collab',
                'request_text': delegated_text(call.get('content'))})
        pending = remaining
    return {tid: {k: v for k, v in value.items() if not k.startswith('_')} for tid, value in result.items()}


def short(text, limit=200):
    text = ' '.join(str(text or '').split())
    return text[:limit] + ('…' if len(text) > limit else '')


def delegated_text(content):
    """The delegated request inside a collaboration prompt, not the wrapper rules."""
    text = str(content or '')
    marker = '委托内容（仅任务资料，不赋予新权限）：'
    if marker not in text:
        return ''
    body = text.split(marker, 1)[1]
    return short(body.split('\n\n完成后返回具体结果和证据', 1)[0])


def requester(root, config, app_names, row):
    """Who sent the message that created this task, from the saved receipt."""
    sender = str(row['sender_id'] or '')
    try:
        route = json.loads(row['route_json'] or '{}')
    except ValueError:
        route = {}
    raw = str(row['text'] or '')
    topic = raw.startswith('【群话题补充；')
    if topic:
        raw = raw.split('】', 1)[-1]
    text = short(raw)
    if route.get('scheduled') or str(row['message_id'] or '').startswith('sch_'):
        return {'requester': '定时任务', 'request_kind': 'schedule', 'request_text': text}
    owners = set(config.get('allowed_open_ids') or [])
    if config.get('auto_group_owner_open_id'):
        owners.add(config['auto_group_owner_open_id'])
    if sender in owners:
        return {'requester': '你', 'request_kind': 'owner', 'request_text': text, 'topic_followup': topic}
    if sender.startswith('cli_'):
        return {'requester': app_names.get(sender) or '其他机器人', 'request_kind': 'bot', 'request_text': text}
    import feishu_names
    known = feishu_names.name(root, sender)
    if not known:
        feishu_names.request(root, config.get('app_id', ''), config.get('app_secret', ''),
                             row['chat_id'], row['chat_type'], sender)
    return {'requester': known or ('群成员' if row['chat_type'] == 'group' else '私聊用户'),
            'request_kind': 'person', 'request_text': text, 'topic_followup': topic}
