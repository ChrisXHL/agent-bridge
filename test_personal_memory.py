"""Per-person memory: signed entry, sender isolation, injection only for that person."""
import http.client
import json
import subprocess
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

import test_assistant_onboarding as fixtures
from feishu_worker import Inbox, FeishuAdapter
from test_feishu import FakeBridge, FakeSender, event
from test_service import FakeTransport
from service import Engine, make_handler
from personal_memory import capability, manage


class PersonalMemoryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.AssistantTests();self.f.setUp()
        job = self.f.prepare();self.f.finish(job)
        self.groups = self.f.manager.groups
        self.job = self.f.manager.read(job['id'])
        _, self.path, inbox = self.groups.resolve(self.job['app_ref'])
        self.config = json.loads(self.path.read_text())
        self.config['allowed_open_ids'] = sorted(set(self.config.get('allowed_open_ids', [])) | {'ou_creator', 'ou_other'})
        self.path.write_text(json.dumps(self.config))
        self.inbox = Inbox(inbox)
        self.bridge = FakeBridge()
        self.adapter = FeishuAdapter(self.config, self.inbox, self.bridge, FakeSender())

    def tearDown(self):
        self.f.tearDown()

    def receive(self, mid, text, sender='ou_creator'):
        self.assertTrue(self.adapter.handle_event(event(mid, sender=sender, text=text)))
        return self.inbox.linked_source(mid)

    def call(self, item, sender='ou_creator', **data):
        return manage(self.groups, {'source_id': item['message_id'],
                                    'token': capability(self.config, item['message_id'], sender), **data})

    def finish_last(self, mid):
        task = self.inbox.linked_source(mid)['task_id']
        self.bridge.tasks[task] = {'status': '已完成', 'result': '好'}

    def test_auto_saved_memory_is_injected_only_for_that_person(self):
        first = self.receive('om_mem_1', '帮我整理这周的选题')
        self.adapter.pump_once()
        prompt = self.bridge.submissions[-1][0]
        self.assertIn('个人记忆', prompt)
        self.assertIn('personal-memory.py', prompt)
        self.assertIn('（暂时还没有）', prompt)
        result = self.call(first, ops=[{'op': 'add', 'text': '喜欢结论先行，用表格对比'}])
        self.assertEqual(result['results'][0]['op'], 'add')
        self.finish_last('om_mem_1')
        self.receive('om_mem_2', '再帮我看下周的')
        self.adapter.pump_once()
        self.assertIn('喜欢结论先行，用表格对比', self.bridge.submissions[-1][0])
        self.receive('om_mem_other', '帮我写个标题', sender='ou_other')
        self.adapter.pump_once()
        other_prompt = self.bridge.submissions[-1][0]
        self.assertNotIn('喜欢结论先行', other_prompt)
        self.assertIn('（暂时还没有）', other_prompt)

    def test_person_can_correct_and_delete_own_memory_but_not_others(self):
        item = self.receive('om_mem_edit', '我的记忆')
        added = self.call(item, ops=[{'op': 'add', 'text': '负责 A 项目'}, {'op': 'add', 'text': '负责 A 项目。'},
                                     {'op': 'add', 'text': '文件在桌面'}])
        self.assertEqual(added['results'][1]['duplicate_of'], added['results'][0]['id'])
        first, second = added['results'][0]['id'], added['results'][2]['id']
        fixed = self.call(item, origin='person', ops=[{'op': 'replace', 'id': first, 'text': '负责 B 项目'},
                                                      {'op': 'remove', 'id': second}])
        self.assertEqual([m['text'] for m in fixed['memories']], ['负责 B 项目'])
        self.assertEqual(fixed['memories'][0]['origin'], 'person')
        other = self.receive('om_mem_intruder', '删掉第一条', sender='ou_other')
        with self.assertRaises(Exception) as error:
            self.call(other, sender='ou_other', ops=[{'op': 'remove', 'id': first}])
        self.assertEqual(error.exception.code, 'memory_not_found')
        with self.assertRaises(Exception) as error:  # token of one sender cannot act as another
            manage(self.groups, {'source_id': other['message_id'],
                                 'token': capability(self.config, other['message_id'], 'ou_creator'), 'list': True})
        self.assertEqual(error.exception.code, 'memory_forbidden')
        self.assertEqual(self.call(other, sender='ou_other', list=True)['memories'], [])

    def test_secrets_are_refused(self):
        item = self.receive('om_mem_secret', '这是我的账号')
        with self.assertRaises(Exception) as error:
            self.call(item, ops=[{'op': 'add', 'text': '他的密码是 abc123'}])
        self.assertEqual(error.exception.code, 'secret_not_allowed')

    def test_cli_through_real_http_route(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.f.store, Engine(self.f.store, FakeTransport()),
            'http://127.0.0.1:0', feishu_settings_path=self.groups.config_path, feishu_inbox_path=self.groups.inbox_path))
        thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
        script = Path(__file__).parent / 'scripts/personal-memory.py'
        item = self.receive('om_mem_cli', '帮我做个图')
        def run(*args):
            process = subprocess.run([sys.executable, str(script), '--bridge-url',
                'http://127.0.0.1:' + str(server.server_port), '--source-id', item['message_id'],
                '--token', capability(self.config, item['message_id'], 'ou_creator'), *args],
                capture_output=True, text=True, timeout=10)
            self.assertEqual(process.returncode, 0, process.stderr)
            return json.loads(process.stdout)
        try:
            saved = run('--add', '图要竖版 9:16', '--add', '配色偏冷')
            self.assertEqual(len(saved['memories']), 2)
            first = saved['memories'][0]['id']
            run('--replace', str(first), '图要横版 16:9', '--by-person')
            listed = run('--list')['memories']
            self.assertEqual([m['text'] for m in listed], ['图要横版 16:9', '配色偏冷'])
            reopened = Inbox(self.inbox.path)
            with reopened.db() as db:
                history = db.execute('SELECT history_json FROM personal_memories WHERE id=?', (first,)).fetchone()[0]
            self.assertIn('图要竖版 9:16', history)
        finally:
            server.shutdown();server.server_close();thread.join()

    def test_panel_lists_people_and_edits_any_persons_memory(self):
        from personal_memory import panel
        mine = self.receive('om_mem_panel_a', '帮我做表')
        theirs = self.receive('om_mem_panel_b', '帮我写稿', sender='ou_other')
        self.call(mine, ops=[{'op': 'add', 'text': '喜欢表格'}])
        self.call(theirs, sender='ou_other', ops=[{'op': 'add', 'text': '稿子要短'}])
        ref = self.job['app_ref']
        people = {p['user_open_id']: p for p in panel(self.groups, {'ref': ref})['people']}
        self.assertEqual(set(people), {'ou_creator', 'ou_other'})
        target = people['ou_other']['memories'][0]['id']
        people = {p['user_open_id']: p for p in panel(self.groups, {'ref': ref, 'action': 'replace',
            'user_open_id': 'ou_other', 'id': target, 'text': '稿子要短，标题要长'})['people']}
        self.assertEqual(people['ou_other']['memories'][0]['text'], '稿子要短，标题要长')
        self.assertEqual(people['ou_other']['memories'][0]['origin'], 'panel')
        panel(self.groups, {'ref': ref, 'action': 'add', 'user_open_id': 'ou_creator', 'text': '文件放桌面'})
        with self.assertRaises(Exception) as error:  # id belongs to another person
            panel(self.groups, {'ref': ref, 'action': 'remove', 'user_open_id': 'ou_creator', 'id': target})
        self.assertEqual(error.exception.code, 'memory_not_found')
        people = {p['user_open_id']: p for p in panel(self.groups, {'ref': ref, 'action': 'remove',
            'user_open_id': 'ou_other', 'id': target})['people']}
        self.assertNotIn('ou_other', people)
        self.assertEqual([m['text'] for m in people['ou_creator']['memories']], ['喜欢表格', '文件放桌面'])
        # The edited memory is what the person's next task sees.
        self.adapter.pump_once()
        sent = next(m for m, *_ in self.bridge.submissions if 'om_mem_panel_a' in m)
        self.assertIn('文件放桌面', sent)
        self.assertNotIn('稿子要短', sent)


if __name__ == '__main__':
    unittest.main()
