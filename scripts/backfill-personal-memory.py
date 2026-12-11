#!/usr/bin/env python3
"""One-off: organize personal memories from each person's past messages (local patch).

  --preview OUT.json   run the model for every (assistant, person) pair and save proposals
  --apply OUT.json     insert the saved proposals (origin 'history'), skipping duplicates
"""
import argparse
import json
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import personal_memory  # noqa: E402
from claude_runtime import run_structured  # noqa: E402

DATA = Path.home() / 'Library/Application Support/CodexBridgeV2'
SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['items'],
          'properties': {'items': {'type': 'array', 'maxItems': 12, 'items': {'type': 'string'}}}}
PROMPT = """你在为飞书助手「{name}」整理它对一位使用者的「个人记忆」。下面是这位使用者过去发给这位助手的全部消息（按时间排列，只有此人的原话，没有助手的回复）。

请找出以后这位助手再为此人做事时用得上的、关于此人的长期信息，例如：
- 此人的偏好和习惯（格式、风格、详略、交付方式、沟通方式）
- 此人负责或关心的事、常做的工作类型
- 此人常用的资料、文件夹、文档或账号位置
- 此人多次纠正或不满意的地方

不要记：一次性的具体任务内容、只针对某一次的要求、已经完成的事、密码密钥等凭证。
此人明确说“记住……”的要求已经存成全助手共用规则，不要重复记。
信息不足就少写或返回空数组，不要编造或推测。每条一句中文、具体、可直接使用，最多 12 条。

已有记忆（不要重复）：
{existing}

此人的消息：
{messages}
"""


def pairs():
    for config_path in sorted(DATA.glob('feishu-apps/app_*/config.json')):
        config = json.loads(config_path.read_text())
        inbox = config_path.parent / 'inbox.sqlite3'
        if (not inbox.exists() or config.get('assistant_manager') or config.get('assistant_archived')
                or config.get('account_archived') or not config.get('app_id')):
            continue
        with closing(sqlite3.connect(inbox.as_uri() + '?mode=ro', uri=True)) as db:
            try:
                rows = db.execute('SELECT sender_id,text,route_json,created_at,chat_type FROM inbound '
                                  'ORDER BY created_at').fetchall()
            except sqlite3.Error:
                continue
            people = {}
            for sender, text, route, created, chat_type in rows:
                try:
                    route = json.loads(route or '{}')
                except ValueError:
                    route = {}
                if (route.get('sender_type') != 'user' or route.get('mode') != 'prompt' or route.get('scheduled')
                        or not (text or '').strip() or not str(sender).startswith('ou_')):
                    continue
                stamp = time.strftime('%m-%d %H:%M', time.localtime(created or 0))
                where = '群聊' if chat_type == 'group' else '私聊'
                people.setdefault(sender, []).append(f'[{stamp} {where}] {text.strip()[:800]}')
            existing = {}
            for sender in people:
                existing[sender] = [m['text'] for m in personal_memory.memories(db, config['app_id'], sender)]
        for sender, messages in people.items():
            if len(messages) >= 2:
                yield {'ref': config_path.parent.name, 'app_id': config['app_id'],
                       'name': config.get('name') or config_path.parent.name, 'user': sender,
                       'messages': messages, 'existing': existing[sender]}


def organize(pair, logs):
    prompt = PROMPT.format(name=pair['name'], existing='\n'.join(pair['existing']) or '（无）',
                           messages='\n'.join(pair['messages'])[-60000:])
    try:
        value = run_structured(prompt, SCHEMA, logs, logs / f"{pair['ref']}-{pair['user'][-8:]}.log", timeout=600)
        items = [str(i).strip() for i in (value or {}).get('items', []) if str(i).strip()]
        return {**pair, 'items': items, 'messages': len(pair['messages'])}
    except Exception as exc:
        return {**pair, 'items': [], 'messages': len(pair['messages']), 'error': str(exc)}


def preview(out):
    logs = Path(out).parent / 'backfill-logs'
    logs.mkdir(parents=True, exist_ok=True)
    todo = list(pairs())
    print(f'{len(todo)} pairs', flush=True)
    results = []
    with ThreadPoolExecutor(4) as pool:
        for n, result in enumerate(pool.map(lambda p: organize(p, logs), todo), 1):
            results.append(result)
            print(n, result['name'], result['user'][-6:], len(result['items']), result.get('error', ''), flush=True)
            Path(out).write_text(json.dumps(results, ensure_ascii=False, indent=1))


def apply(path):
    added = 0
    for result in json.loads(Path(path).read_text()):
        inbox = DATA / 'feishu-apps' / result['ref'] / 'inbox.sqlite3'
        with closing(sqlite3.connect(str(inbox), timeout=10)) as db, db:
            personal_memory.install(db)
            have = {personal_memory._key(m['text']) for m in
                    personal_memory.memories(db, result['app_id'], result['user'])}
            now = time.time()
            for text in result['items']:
                if (personal_memory._key(text) in have or personal_memory._SECRET.search(text)
                        or not 2 <= len(text) <= personal_memory.MAX_ITEM_LENGTH):
                    continue
                db.execute('INSERT INTO personal_memories (app_id,user_open_id,text,origin,source_id,'
                           'created_at,updated_at) VALUES (?,?,?,?,?,?,?)',
                           (result['app_id'], result['user'], text, 'history', 'history', now, now))
                have.add(personal_memory._key(text))
                added += 1
    print(f'added {added} memories')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--preview')
    group.add_argument('--apply')
    args = parser.parse_args()
    preview(args.preview) if args.preview else apply(args.apply)
