"""Stuck Feishu messages: listed from every bot inbox and cancellable from the panel."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

import stuck_messages
from feishu_worker import Inbox


class StuckMessagesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name)
        folder = self.state / 'feishu-apps' / 'app_1'
        folder.mkdir(parents=True)
        self.inbox = Inbox(folder / 'inbox.sqlite3')
        with sqlite3.connect(self.inbox.path) as db:
            for mid, task in (('om_stuck', None), ('om_ok', 'task_1'), ('om_new', None)):
                db.execute("INSERT INTO inbound (message_id,chat_id,sender_id,text,task_id,created_at,updated_at,connection_id,chat_type)"
                           " VALUES (?,?,?,?,?,?,?,?,?)", (mid, 'oc', 'ou', '文字 ' + mid, task, time.time(), time.time(), 'conn_1', 'p2p'))
        self.inbox.record_submit_failure('om_stuck', 'Bridge 返回 HTTP 404')
        self.inbox.record_submit_failure('om_stuck', 'Bridge 返回 HTTP 404')

    def tearDown(self):
        self.tmp.cleanup()

    def test_lists_only_messages_that_failed_to_submit(self):
        items = stuck_messages.list_stuck(self.state, {'conn_1': '战略助手'})
        self.assertEqual([i['message_id'] for i in items], ['om_stuck'])
        self.assertEqual(items[0]['assistant'], '战略助手')
        self.assertEqual(items[0]['submit_failures'], 2)
        self.assertEqual(items[0]['submit_error'], 'Bridge 返回 HTTP 404')
        self.assertFalse(items[0]['notified'])

    def test_cancel_stops_retries(self):
        self.assertTrue(stuck_messages.cancel(self.state, 'app_1', 'om_stuck'))
        self.assertEqual(stuck_messages.list_stuck(self.state), [])
        self.assertNotIn('om_stuck', [r['message_id'] for r in self.inbox.pending()])
        self.assertFalse(stuck_messages.cancel(self.state, 'app_1', 'om_stuck'))
        self.assertFalse(stuck_messages.cancel(self.state, '../x', 'om_stuck'))


if __name__ == '__main__':
    unittest.main()
