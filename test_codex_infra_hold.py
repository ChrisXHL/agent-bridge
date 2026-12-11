import json
import tempfile
import time
import unittest
from pathlib import Path

from service import Store, Engine, CODEX_INFRA_NOTE, CODEX_INFRA_HOLD_KEY, codex_infra_failure
from test_service import FakeTransport


class CodexInfraHoldTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); root = Path(self.tmp.name); project = root / 'project'; project.mkdir()
        mapping = root / 'projects.json'; mapping.write_text(json.dumps({'project-1': str(project)}))
        self.store = Store(root / 'test.sqlite3', mapping, root / 'state_5.sqlite')
        self.fake = FakeTransport(); self.engine = Engine(self.store, self.fake)
        self.connection = self.store.create_connection('爬虫', 'project-1')
        self.auth = self.store.authenticate('Bearer ' + self.connection['api_key'])

    def tearDown(self): self.tmp.cleanup()

    def submit(self, text, rid):
        return self.store.submit(self.auth, {'message': text}, rid)[1]['task_id']

    def fail_turn(self, task_id, error):
        thread = self.store.task(task_id)['thread_id']
        self.fake.turns[thread][-1]['status'] = 'failed'
        self.fake.turns[thread][-1]['error'] = error

    def test_unauthorized_failure_requeues_and_holds_codex(self):
        first = self.submit('任务一', 'request-0001'); second = self.submit('任务二', 'request-0002')
        self.engine.tick()
        self.assertEqual(self.store.task(first)['status'], '执行中')
        self.fail_turn(first, {'message': 'Your access token could not be refreshed because you have since logged out '
                                     'or signed in to another account. Please sign in again.',
                          'codexErrorInfo': 'unauthorized'})
        self.engine.tick()
        task = self.store.task(first)
        self.assertEqual(task['status'], '等待 Codex')
        self.assertEqual(task['error_code'], 'codex_infra_hold')
        self.assertIsNotNone(self.engine.codex_infra_hold())
        self.assertEqual(self.store.task(second)['status'], '等待 Codex')  # held, not delivered
        self.engine.tick()
        self.assertEqual(self.store.task(second)['status'], '等待 Codex')
        # Hold expires -> the re-queued note is delivered to the same thread.
        with self.store.db() as db:
            db.execute('UPDATE settings SET value=? WHERE key=?',
                       (json.dumps({'until': time.time() - 1}), CODEX_INFRA_HOLD_KEY))
        self.engine.tick()
        thread = self.store.task(first)['thread_id']
        self.assertEqual(self.fake.messages[thread][-1], CODEX_INFRA_NOTE)
        self.assertEqual(self.store.task(first)['status'], '执行中')
        self.assertIsNone(self.store.task(first)['error_code'])

    def test_ordinary_failure_still_fails(self):
        task = self.submit('任务', 'request-0003'); self.engine.tick()
        self.fail_turn(task, {'message': 'tool crashed', 'codexErrorInfo': 'other'})
        self.engine.tick()
        self.assertEqual(self.store.task(task)['status'], '失败')
        self.assertIsNone(self.engine.codex_infra_hold())

    def test_usage_limit_holds_until_reported_reset(self):
        label, until = codex_infra_failure("{'message': 'You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage "
                                           "to purchase more credits or try again at Dec 3rd, 2099 11:16 AM.', "
                                           "'codexErrorInfo': 'usageLimitExceeded'}")
        self.assertEqual(label, '额度用尽')
        self.assertEqual(time.strftime('%Y-%m-%d %H:%M', time.localtime(until - 120)), '2099-12-03 11:16')
        self.assertIsNone(codex_infra_failure('some other error'))


if __name__ == '__main__':
    unittest.main()
