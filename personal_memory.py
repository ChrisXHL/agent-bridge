"""Per-person memory for each assistant (local patch).

Every human who asks an assistant for work gets a private memory with that
assistant: free-text items the executing agent organizes by itself at the end
of a task (preferences, habits, where their material lives, corrections they
made). It is injected only when that same person triggers a task, in any chat
with the assistant. Explicit "记住" requests stay shared assistant rules
(assistant_self_update); this module never handles those.

The person can list, correct and delete their own items through the same
signed entry. The entry is bound to one stored Feishu receipt and its sender,
so an agent can only touch the memory of the person who sent that message.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import shlex
import sqlite3
import time
from contextlib import closing
from pathlib import Path

from assistant_source import resolve_source
from codex_http_bridge import BridgeError
from feishu_settings import CONFIG_LOCK


AUTH_TTL_SECONDS = 24 * 60 * 60
MAX_ITEM_LENGTH = 1000
MAX_OPS_PER_CALL = 20
# Prompt budget only: every item stays stored and listable; the newest ones
# are injected first when a person has accumulated a lot.
CONTEXT_BUDGET = 8000
# A secret *value* ("密码是 abc123", "token: sk-..."), not a mention such as "token 消耗".
_SECRET = re.compile(r'(?:密码|口令|密钥|验证码|token|secret|api[_ -]?key)\s*(?:是|为|[:：=])\s*[A-Za-z0-9_\-.]{4,}'
                     r'|\b(?:sk|ghp|xox[bp])-?[A-Za-z0-9_\-]{16,}', re.I)


def capability(config, message_id, sender_id):
    secret = config.get('connection_key') or ''
    if not secret:
        return ''
    payload = f"personal-memory-v1:{config.get('app_id')}:{message_id}:{sender_id}"
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def install(db):
    db.execute('''CREATE TABLE IF NOT EXISTS personal_memories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        app_id TEXT NOT NULL, user_open_id TEXT NOT NULL, text TEXT NOT NULL,
        origin TEXT NOT NULL, source_id TEXT NOT NULL, chat_type TEXT, chat_id TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        history_json TEXT NOT NULL DEFAULT '[]', removed_at REAL, removed_source_id TEXT)''')
    db.execute('CREATE INDEX IF NOT EXISTS personal_memories_owner '
               'ON personal_memories(app_id,user_open_id,removed_at)')


def _route(item):
    try:
        route = json.loads(item.get('route_json') or '{}')
        return route if isinstance(route, dict) else {}
    except (ValueError, TypeError):
        return {}


def _authorized(config, item):
    """Only a real human request to a live assistant in an allowed chat."""
    route = _route(item)
    if (not isinstance(config, dict) or not config.get('enabled') or not config.get('app_id')
            or config.get('assistant_archived') or config.get('account_archived')
            or config.get('assistant_manager') or item.get('app_id') != config['app_id']
            or route.get('sender_type') != 'user' or route.get('mode') != 'prompt'
            or route.get('scheduled') or route.get('bot_mention') or route.get('child_task')
            or route.get('delegated') or route.get('assistant_call')
            or not item.get('sender_id')
            or not re.fullmatch(r'om_[A-Za-z0-9_-]{3,128}', item.get('message_id') or '')):
        return False
    if item.get('chat_type') == 'group':
        return (item.get('chat_id') in config.get('allowed_chat_ids', [])
                and (config.get('group_configs') or {}).get(item['chat_id'], {}).get('enabled', True))
    return item.get('chat_type') == 'p2p' and item['sender_id'] in config.get('allowed_open_ids', [])


def _fresh(item):
    created = item.get('created_at')
    return (isinstance(created, (int, float)) and not isinstance(created, bool)
            and math.isfinite(created) and 0 <= time.time() - created <= AUTH_TTL_SECONDS)


def _key(text):
    return re.sub(r'[\s。．.！!；;，,、：:]+', '', text)


def memories(db, app_id, user_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='personal_memories'").fetchone():
        return []
    return [{'id': r[0], 'text': r[1], 'origin': r[2], 'updated_at': r[3]} for r in db.execute(
        'SELECT id,text,origin,updated_at FROM personal_memories '
        'WHERE app_id=? AND user_open_id=? AND removed_at IS NULL ORDER BY id', (app_id, user_id))]


def parse_ops(ops):
    if not isinstance(ops, list) or not 1 <= len(ops) <= MAX_OPS_PER_CALL:
        raise BridgeError(400, 'invalid_request', f'一次请提供 1 到 {MAX_OPS_PER_CALL} 项记忆操作')
    parsed = []
    for op in ops:
        kind = op.get('op') if isinstance(op, dict) else None
        text = op.get('text', '') if isinstance(op, dict) else None
        memory_id = op.get('id') if isinstance(op, dict) else None
        if kind not in ('add', 'replace', 'remove') or not isinstance(text, str):
            raise BridgeError(400, 'invalid_request', '记忆操作只能是新增、修改或删除')
        text = text.strip()
        if kind in ('add', 'replace'):
            if not 2 <= len(text) <= MAX_ITEM_LENGTH:
                raise BridgeError(400, 'invalid_request', f'每条记忆需为 2 到 {MAX_ITEM_LENGTH} 字')
            if _SECRET.search(text):
                raise BridgeError(400, 'secret_not_allowed', '不要把密码、密钥、令牌等凭证存进个人记忆')
        if kind in ('replace', 'remove') and (type(memory_id) is not int or memory_id < 1):
            raise BridgeError(400, 'invalid_request', '修改或删除需要提供记忆编号')
        if kind == 'remove' and text:
            raise BridgeError(400, 'invalid_request', '删除记忆不需要提供内容')
        parsed.append({'op': kind, 'id': memory_id if kind != 'add' else None, 'text': text})
    return parsed


def manage(groups, data):
    """List or edit only the verified sender's own memory with this assistant."""
    allowed = {'source_id', 'token', 'list', 'ops', 'origin'}
    if not isinstance(data, dict) or not {'source_id', 'token'} <= set(data) or set(data) - allowed:
        raise BridgeError(400, 'invalid_request', '个人记忆请求格式无效')
    source_id, token = data['source_id'], data['token']
    if (not isinstance(source_id, str) or not re.fullmatch(r'om_[A-Za-z0-9_-]{3,128}', source_id)
            or not isinstance(token, str) or not re.fullmatch(r'[a-f0-9]{64}', token)):
        raise BridgeError(400, 'invalid_request', '个人记忆请求无效')
    listing_only = data.get('list') is True and 'ops' not in data
    ops = None if listing_only else parse_ops(data.get('ops'))
    origin = data.get('origin', 'auto')
    if origin not in ('auto', 'person'):
        raise BridgeError(400, 'invalid_request', '记忆来源只能是 auto 或 person')
    with CONFIG_LOCK:
        _, _, inbox_path, item, config = resolve_source(
            groups, source_id, token, capability, 'memory_forbidden', '这条消息不能管理个人记忆')
        if not _authorized(config, item):
            raise BridgeError(403, 'memory_forbidden', '这条消息不能管理个人记忆')
        if not _fresh(item):
            raise BridgeError(403, 'memory_expired', '这条消息的个人记忆入口已超过24小时，请用新消息')
        app, user = config['app_id'], item['sender_id']
        with closing(sqlite3.connect(str(inbox_path), timeout=10)) as db:
            with db:
                db.execute('BEGIN IMMEDIATE')
                install(db)
                if listing_only:
                    return {'memories': memories(db, app, user)}
                results = []
                now = time.time()
                for op in ops:
                    if op['op'] == 'add':
                        same = next((m for m in memories(db, app, user) if _key(m['text']) == _key(op['text'])), None)
                        if same:
                            results.append({'op': 'add', 'duplicate_of': same['id']})
                            continue
                        cursor = db.execute(
                            'INSERT INTO personal_memories (app_id,user_open_id,text,origin,source_id,chat_type,'
                            'chat_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                            (app, user, op['text'], origin, source_id, item.get('chat_type'),
                             item.get('chat_id'), now, now))
                        results.append({'op': 'add', 'id': cursor.lastrowid})
                        continue
                    row = db.execute('SELECT id,text,origin,source_id,updated_at,history_json FROM personal_memories '
                                     'WHERE id=? AND app_id=? AND user_open_id=? AND removed_at IS NULL',
                                     (op['id'], app, user)).fetchone()
                    if not row:
                        raise BridgeError(404, 'memory_not_found', f"你的个人记忆里没有第 {op['id']} 条")
                    if op['op'] == 'replace':
                        if row[1] == op['text']:
                            results.append({'op': 'replace', 'id': row[0], 'unchanged': True})
                            continue
                        history = json.loads(row[5] or '[]') + [
                            {'text': row[1], 'origin': row[2], 'source_id': row[3], 'at': row[4]}]
                        db.execute('UPDATE personal_memories SET text=?,origin=?,source_id=?,updated_at=?,'
                                   'history_json=? WHERE id=?',
                                   (op['text'], origin, source_id, now, json.dumps(history, ensure_ascii=False), row[0]))
                        results.append({'op': 'replace', 'id': row[0]})
                    else:
                        db.execute('UPDATE personal_memories SET removed_at=?,removed_source_id=? WHERE id=?',
                                   (now, source_id, row[0]))
                        results.append({'op': 'remove', 'id': row[0]})
                return {'results': results, 'memories': memories(db, app, user)}


def _render(rows):
    """Newest items first within the prompt budget, shown in id order."""
    picked, used = [], 0
    for row in reversed(rows):
        line = f"{row['id']}. {row['text']}"
        if picked and used + len(line) > CONTEXT_BUDGET:
            break
        picked.append(line)
        used += len(line) + 1
    text = '\n'.join(reversed(picked))
    if len(picked) < len(rows):
        text += f'\n（还有 {len(rows) - len(picked)} 条较早的记忆未列出，需要时用 --list 查看）'
    return text


def context(config, inbox, item, bridge_url='http://127.0.0.1:8797'):
    """The requester's memory plus the signed entry to organize it, for one task."""
    if not isinstance(config, dict) or not isinstance(item, dict) or not item.get('message_id'):
        return ''
    with closing(sqlite3.connect(str(inbox.path), timeout=10)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute('SELECT * FROM inbound WHERE message_id=?', (item['message_id'],)).fetchone()
        if not row:
            return ''
        saved = dict(row)
        if not _authorized(config, saved):
            return ''
        rows = memories(db, config['app_id'], saved['sender_id'])
    token = capability(config, saved['message_id'], saved['sender_id'])
    if not token:
        return ''
    script = Path(__file__).resolve().parent / 'scripts' / 'personal-memory.py'
    command = shlex.join(['python3', str(script), '--source-id', saved['message_id'], '--token', token,
                          '--bridge-url', bridge_url])
    known = _render(rows) if rows else '（暂时还没有）'
    return (
        '\n\n[Bridge 本条发言人的个人记忆；只属于这个人，只在这个人找本助手时带上]\n'
        '已记住的关于此人的信息（编号用于修改）：\n' + known + '\n'
        '用法：把这些当作对此人的了解，直接用在这次工作里，不必复述。与此人本条的明确要求或助手规则冲突时，以本条要求和规则为准。'
        '\n整理记忆（自动，每次任务都做）：交付前回顾本次对话，如果出现了以后找此人做事用得上的长期信息，'
        '例如此人的偏好、习惯、负责的事、常用资料或文件位置、对你结果的纠正和不满意的地方，'
        f'就运行 {command} --add \'一句话记忆\' 保存（可重复 --add 一次存多条）；'
        "已有条目过时或被此人纠正了，用 --replace 编号 '改好后的完整内容'；不再成立的用 --remove 编号。"
        '只记关于此人的事；不记一次性要求、任务成果本身、随时能从文件里查到的内容，也不记密码、密钥等凭证。没有值得记的就不保存。'
        '记忆是你自己整理的，不要等此人说“记住”。此人明确说“记住……”时那是全助手共用的规则，仍按助手规则入口保存，不写进这里。'
        '\n新存或改了记忆时，在回复末尾单独加一行“已记下：……（说「我的记忆」可查看或修改）”；没有改动就不提。'
        '\n此人要查看、修改或删除自己的个人记忆时（如“我的记忆”“你记得我什么”“这条记错了，应该是……”“忘掉第 3 条”），'
        f'用 {command} --list 读取，按要求 --replace/--remove/--add，并加 --by-person 标明是本人修改；读回结果后把当前记忆列给此人。'
        '此入口只能读写此人自己的记忆，24 小时内有效；不要在回复中展示令牌。')


def _person_name(root, config, user_id, chat_id, chat_type):
    owners = set(config.get('allowed_open_ids') or [])
    if config.get('auto_group_owner_open_id'):
        owners.add(config['auto_group_owner_open_id'])
    import feishu_names
    known = feishu_names.name(root, user_id)
    if not known:
        feishu_names.request(root, config.get('app_id', ''), config.get('app_secret', ''),
                             chat_id or '', chat_type or 'p2p', user_id)
    if user_id in owners:
        # Feishu gives the owner a different open_id per bot; reuse the name a
        # sibling bot already resolved so the owner shows one consistent name.
        return _owner_name(root) or known or '你'
    return known or '未识别姓名的成员'


def _owner_name(root):
    import collections
    import feishu_names
    names = collections.Counter()
    for path in Path(root).glob('feishu-apps/*/config.json'):
        try:
            config = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        allowed = config.get('allowed_open_ids') or []
        owner = config.get('auto_group_owner_open_id') or (allowed[0] if len(allowed) == 1 else None)
        name = feishu_names.name(root, owner) if owner else None
        if name:
            names[name] += 1
    return names.most_common(1)[0][0] if names else None


def panel(groups, data):
    """Local panel: view and edit every person's memory with one assistant."""
    if not isinstance(data, dict) or not isinstance(data.get('ref'), str):
        raise BridgeError(400, 'invalid_request', '个人记忆请求无效')
    action = data.get('action', 'list')
    if action not in ('list', 'add', 'replace', 'remove'):
        raise BridgeError(400, 'invalid_request', '个人记忆操作无效')
    _, path, inbox_path = groups.resolve(data['ref'])
    from feishu_settings import load
    config = load(path)
    app = config.get('app_id')
    if not app:
        raise BridgeError(404, 'app_not_found', '飞书应用不存在，请刷新页面')
    root = Path(groups.config_path).parent
    with CONFIG_LOCK, closing(sqlite3.connect(str(inbox_path), timeout=10)) as db:
        with db:
            db.execute('BEGIN IMMEDIATE')
            install(db)
            if action != 'list':
                user = data.get('user_open_id')
                if not isinstance(user, str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{3,128}', user):
                    raise BridgeError(400, 'invalid_request', '请指定是谁的记忆')
                op = {'op': action, 'text': data.get('text', '') if action != 'remove' else ''}
                if action != 'add':
                    op['id'] = data.get('id')
                op = parse_ops([op])[0]
                now = time.time()
                if action == 'add':
                    if any(_key(m['text']) == _key(op['text']) for m in memories(db, app, user)):
                        raise BridgeError(409, 'memory_duplicate', '这条记忆已经存在')
                    db.execute('INSERT INTO personal_memories (app_id,user_open_id,text,origin,source_id,'
                               'created_at,updated_at) VALUES (?,?,?,?,?,?,?)',
                               (app, user, op['text'], 'panel', 'panel', now, now))
                else:
                    row = db.execute('SELECT id,text,origin,source_id,updated_at,history_json FROM personal_memories '
                                     'WHERE id=? AND app_id=? AND user_open_id=? AND removed_at IS NULL',
                                     (op['id'], app, user)).fetchone()
                    if not row:
                        raise BridgeError(404, 'memory_not_found', '这条记忆已不存在，请刷新')
                    if action == 'replace':
                        history = json.loads(row[5] or '[]') + [
                            {'text': row[1], 'origin': row[2], 'source_id': row[3], 'at': row[4]}]
                        db.execute('UPDATE personal_memories SET text=?,origin=?,source_id=?,updated_at=?,'
                                   'history_json=? WHERE id=?', (op['text'], 'panel', 'panel', now,
                                                                 json.dumps(history, ensure_ascii=False), row[0]))
                    else:
                        db.execute('UPDATE personal_memories SET removed_at=?,removed_source_id=? WHERE id=?',
                                   (now, 'panel', row[0]))
            people = {}
            for r in db.execute('SELECT id,user_open_id,text,origin,updated_at,chat_id,chat_type FROM personal_memories '
                                'WHERE app_id=? AND removed_at IS NULL ORDER BY id', (app,)):
                person = people.setdefault(r[1], {'user_open_id': r[1], 'chat_id': r[5], 'chat_type': r[6],
                                                  'memories': [], 'updated_at': 0})
                person['memories'].append({'id': r[0], 'text': r[2], 'origin': r[3], 'updated_at': r[4]})
                person['updated_at'] = max(person['updated_at'], r[4])
    result = []
    for person in sorted(people.values(), key=lambda p: -p['updated_at']):
        result.append({'user_open_id': person['user_open_id'], 'memories': person['memories'],
                       'updated_at': person['updated_at'],
                       'name': _person_name(root, config, person['user_open_id'],
                                            person['chat_id'], person['chat_type'])})
    return {'people': result}
