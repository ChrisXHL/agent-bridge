"""Local patch 2026-12-06: Gemini quota hold and batch pacing."""
import json, sqlite3, tempfile, time, types, unittest
from contextlib import contextmanager
from pathlib import Path
import service


class Stub:
    _setting = service.Engine._setting if hasattr(service, 'Engine') else None


def make(tmp):
    db_path = Path(tmp) / 'bridge.sqlite3'
    con = sqlite3.connect(db_path); con.row_factory = sqlite3.Row
    con.execute('CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)')
    con.execute('CREATE TABLE tasks(id TEXT, connection_id TEXT, status TEXT, execution_backend TEXT)')
    con.commit()
    @contextmanager
    def db():
        yield con
        con.commit()
    eng_cls = next(v for v in vars(service).values() if isinstance(v, type) and hasattr(v, '_gemini_gate'))
    eng = eng_cls.__new__(eng_cls)
    eng.store = types.SimpleNamespace(db_path=str(db_path), db=db)
    return eng, con, Path(tmp)


class GeminiPacingTests(unittest.TestCase):
    def test_quota_text_parsed(self):
        t = time.time()
        until = service.gemini_quota_failure('Individual quota reached. Please upgrade. Resets in 12m28s.')
        self.assertAlmostEqual(until - t, 12 * 60 + 28 + 60, delta=3)
        self.assertIsNone(service.gemini_quota_failure('agy CLI 执行超时'))
        self.assertAlmostEqual(service.gemini_quota_failure('Individual quota reached') - t, 1860, delta=3)

    def test_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, con, d = make(tmp)
            set_ = lambda k, v: con.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, json.dumps(v)))
            set_(service.GEMINI_PACING_KEY, {'enabled': True, 'connections': ['c1'], 'max_active': 1,
                                             'min_interval_sec': 300, 'min_weekly_pct': 50, 'min_5h_pct': 40})
            with eng.store.db() as db:
                held, pace = eng._gemini_gate(db)
            self.assertFalse(held); self.assertEqual(pace['reason'], 'usage_unknown')
            usage = d / service.GEMINI_USAGE_FILE
            usage.write_text(json.dumps({'at': time.time(), 'weekly': 90, 'five_hour': 80}))
            with eng.store.db() as db:
                self.assertTrue(eng._gemini_gate(db)[1]['open'])
            usage.write_text(json.dumps({'at': time.time(), 'weekly': 40, 'five_hour': 80}))
            with eng.store.db() as db:
                self.assertEqual(eng._gemini_gate(db)[1]['reason'], 'weekly_reserve')
            usage.write_text(json.dumps({'at': time.time(), 'weekly': 90, 'five_hour': 30}))
            with eng.store.db() as db:
                self.assertEqual(eng._gemini_gate(db)[1]['reason'], 'five_hour_reserve')
            usage.write_text(json.dumps({'at': time.time(), 'weekly': 90, 'five_hour': 80}))
            con.execute("INSERT INTO tasks VALUES ('t','c1','执行中','gemini')")
            with eng.store.db() as db:
                self.assertEqual(eng._gemini_gate(db)[1]['reason'], 'busy')
            con.execute("DELETE FROM tasks"); set_(service.GEMINI_PACING_LAST_KEY, time.time())
            with eng.store.db() as db:
                self.assertEqual(eng._gemini_gate(db)[1]['reason'], 'interval')
            set_(service.GEMINI_PACING_LAST_KEY, 0)
            cfg = {'enabled': True, 'connections': ['c1'], 'min_weekly_pct': 50, 'min_5h_pct': 40,
                   'weekly_glide': {'start_at': time.time() - 50, 'end_at': time.time() + 50, 'start_pct': 100, 'end_pct': 60}}
            set_(service.GEMINI_PACING_KEY, cfg)
            with eng.store.db() as db:  # floor is now ~80, usage 90 -> open
                self.assertTrue(eng._gemini_gate(db)[1]['open'])
            usage.write_text(json.dumps({'at': time.time(), 'weekly': 75, 'five_hour': 80}))
            with eng.store.db() as db:  # 75 < ~80 -> held back
                self.assertEqual(eng._gemini_gate(db)[1]['reason'], 'weekly_reserve')
            set_(service.GEMINI_HOLD_KEY, {'until': time.time() + 100})
            with eng.store.db() as db:
                self.assertTrue(eng._gemini_gate(db)[0])

    def test_retry_note_carries_original_on_new_conversation(self):
        with tempfile.TemporaryDirectory() as tmp:
            eng, con, d = make(tmp)
            con.execute('CREATE TABLE messages(task_id TEXT, delivery TEXT, request_id TEXT, content TEXT, created_at REAL)')
            con.execute("INSERT INTO messages VALUES ('t1','delivered','fs_abc','原始请求内容',1)")
            con.execute("INSERT INTO messages VALUES ('t1','delivered','infra-retry-x','旧说明',2)")
            note = {'task_id': 't1', 'thread_id': None, 'request_id': 'auto-continue-1', 'content': '续跑说明'}
            out = eng._with_original_request(note)
            self.assertIn('【原任务消息】\n原始请求内容', out['content'])
            self.assertTrue(out['content'].startswith('续跑说明'))
            self.assertEqual(eng._with_original_request({**note, 'thread_id': 'th'})['content'], '续跑说明')
            fresh = {'task_id': 't1', 'thread_id': None, 'request_id': 'fs_new', 'content': '新消息'}
            self.assertEqual(eng._with_original_request(fresh)['content'], '新消息')


if __name__ == '__main__':
    unittest.main()
