import json
import tempfile
import unittest
from pathlib import Path

from codex_http_bridge import BridgeError
from service import Store, Engine
from test_service import FakeTransport


class FakeClient:
    def __init__(self): self.calls = []
    def request(self, method, params): self.calls.append((method, params)); return {}
    def close(self): pass


class InterruptibleTransport(FakeTransport):
    def __init__(self):
        super().__init__(); self.client = FakeClient()
    def send(self, thread_id, message):
        turn = super().send(thread_id, message)
        self.turns[thread_id][-1]['id'] = turn
        return turn


class StopTaskTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); root = Path(self.tmp.name); project = root / 'project'; project.mkdir()
        mapping = root / 'projects.json'; mapping.write_text(json.dumps({'project-1': str(project)}))
        self.store = Store(root / 'test.sqlite3', mapping, root / 'state_5.sqlite')
        self.fake = InterruptibleTransport(); self.engine = Engine(self.store, self.fake)
        connection = self.store.create_connection('爬虫', 'project-1')
        self.auth = self.store.authenticate('Bearer ' + connection['api_key'])

    def tearDown(self): self.tmp.cleanup()

    def submit(self, text, rid):
        return self.store.submit(self.auth, {'message': text}, rid)[1]['task_id']

    def test_running_codex_task_is_interrupted_and_stays_stopped(self):
        task = self.submit('跑一个长任务', 'request-stop-01')
        self.engine.tick()
        self.assertEqual(self.store.task(task)['status'], '执行中')
        thread = self.store.task(task)['thread_id']
        stopped = self.engine.stop_task(task)
        self.assertEqual(stopped['status'], '已停止')
        self.assertEqual(self.fake.client.calls[-1], ('turn/interrupt', {'threadId': thread, 'turnId': 'turn-1'}))
        self.fake.complete(thread, '迟到的结果')
        self.engine.tick()
        self.assertEqual(self.store.task(task)['status'], '已停止')

    def test_waiting_task_is_never_sent(self):
        task = self.submit('还没开始', 'request-stop-02')
        self.engine.stop_task(task)
        self.engine.tick()
        self.assertEqual(self.store.task(task)['status'], '已停止')
        self.assertEqual(self.fake.created, 0)

    def test_finished_task_cannot_be_stopped(self):
        task = self.submit('完成的任务', 'request-stop-03')
        self.engine.tick()
        self.fake.complete(self.store.task(task)['thread_id'], '好了')
        self.engine.tick()
        with self.assertRaises(BridgeError) as ctx:
            self.engine.stop_task(task)
        self.assertEqual(ctx.exception.code, 'task_finished')


if __name__ == '__main__':
    unittest.main()
