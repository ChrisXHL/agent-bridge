"""Local patch: per-assistant model and reasoning effort."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_http_bridge import BridgeError
from service import Engine, LocalCodexTransport
import model_choices
import test_service
from test_service import FakeTransport


class RecordingTransport(FakeTransport):
    def __init__(self):
        super().__init__(); self.runs = []

    def send(self, thread_id, message, **run):
        self.runs.append(run)
        return super().send(thread_id, message)


class ModelChoiceTests(unittest.TestCase):
    setUp = test_service.BridgeMVPTests.setUp
    tearDown = test_service.BridgeMVPTests.tearDown

    def deliver(self, text, request_id):
        self.engine = Engine(self.store, self.transport)
        key = self.store.authenticate('Bearer ' + self.connection['api_key'])
        self.store.submit(key, {'message': text}, request_id)
        self.engine.tick()
        return self.transport.runs[-1]

    def test_default_passes_nothing_and_setting_applies_to_next_turn(self):
        self.transport = RecordingTransport()
        self.assertEqual(self.deliver('第一条', 'model-test-001'), {})
        self.store.set_run_settings([self.connection['id']], 'gpt-6-luna', 'low')
        self.assertEqual(self.deliver('第二条', 'model-test-002'), {'model': 'gpt-6-luna', 'effort': 'low'})

    def test_invalid_values_rejected(self):
        cid = self.connection['id']
        with self.assertRaises(BridgeError):
            self.store.set_run_settings([cid], 'bad model; rm', '')
        with self.assertRaises(BridgeError):
            self.store.set_run_settings([cid], '', 'turbo')

    def test_backend_switch_drops_model_keeps_supported_effort(self):
        cid = self.connection['id']
        self.store.set_run_settings([cid], 'gpt-6-luna', 'low')
        self.store.set_execution_backend([cid], 'claude')
        c = self.store.connection(cid)
        self.assertEqual((c['model'], c['reasoning_effort']), ('', 'low'))
        self.store.set_run_settings([cid], 'haiku', 'low')
        self.store.set_execution_backend([cid], 'claude')
        self.assertEqual(self.store.connection(cid)['model'], 'haiku')
        self.store.set_execution_backend([cid], 'gemini')
        c = self.store.connection(cid)
        self.assertEqual((c['model'], c['reasoning_effort']), ('', ''))

    def test_codex_turn_start_carries_model_and_effort(self):
        sent = []

        class Client:
            def request(self, method, params):
                sent.append(params); return {'turn': {'id': 't1'}}
        transport = LocalCodexTransport(Client(), verify_seconds=0)
        with patch.object(LocalCodexTransport, 'read', return_value={'turns': [{'id': 't1'}]}, create=True):
            try:
                transport.send_with_receipt('th', 'hi', 'r1', None, model='gpt-6-luna', effort='low')
            except Exception:
                pass
            try:
                transport.send_with_receipt('th', 'hi', 'r2', None)
            except Exception:
                pass
        self.assertEqual((sent[0]['model'], sent[0]['effort']), ('gpt-6-luna', 'low'))
        self.assertNotIn('model', sent[1])
        self.assertEqual(sent[1]['effort'], 'medium')


class ClaudeCommandTests(unittest.TestCase):
    def test_turn_keeps_its_model_for_relaunch(self):
        from claude_runtime import ClaudeTransport
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(ClaudeTransport, 'refresh_mcp'), patch.object(ClaudeTransport, '_run'):
            t = ClaudeTransport(tmp, claude_bin='/bin/true')
            thread = t.start_thread(tmp)
            turn = t.send(thread, 'hi', model='haiku', effort='low')
            info = {'id': thread, 'cwd': tmp, 'session_started': 0}
            cmd = t._command(info, t._turn_run(turn))
            self.assertEqual(cmd[cmd.index('--model') + 1], 'haiku')
            self.assertEqual(cmd[cmd.index('--effort') + 1], 'low')
            t._finish(turn, 'completed', 'ok', None)
            plain = t.send(thread, 'again')
            cmd = t._command(info, t._turn_run(plain))
            self.assertNotIn('--effort', cmd)


class ChoicesTests(unittest.TestCase):
    def test_claude_list_and_label(self):
        c = model_choices.choices('claude')
        self.assertIn('haiku', [m['id'] for m in c['models']])
        self.assertTrue(c['efforts'])
        self.assertEqual(model_choices.label('claude', 'haiku', 'low'), 'Haiku · 推理低')


class SupervisorNoteTests(unittest.TestCase):
    def test_cheap_model_gets_default_supervisor(self):
        with patch.dict('os.environ', {'CLAUDE_MODEL': ''}):
            note = model_choices.supervisor_note('claude', {'model': 'haiku'})
        self.assertIn('[Bridge 模型设置]', note)
        self.assertIn('opus', note)

    def test_codex_names_default_model_and_effort(self):
        class Client:
            def request(self, method, params):
                return {'data': [{'model': 'gpt-big', 'isDefault': True}, {'model': 'gpt-small'}]}
        model_choices._cache.pop('codex', None)
        try:
            note = model_choices.supervisor_note('codex', {'model': 'gpt-small', 'effort': 'low'}, Client(), 'medium')
        finally:
            model_choices._cache.pop('codex', None)
        self.assertIn('gpt-big（推理强度 medium）', note)

    def test_no_note_for_default_or_agy(self):
        self.assertEqual(model_choices.supervisor_note('claude', {}), '')
        with patch.dict('os.environ', {'CLAUDE_MODEL': ''}):
            self.assertEqual(model_choices.supervisor_note('claude', {'model': 'opus'}), '')
        self.assertEqual(model_choices.supervisor_note('gemini', {'model': 'gemini-4-neon-low'}), '')


class NoteDeliveryTests(unittest.TestCase):
    setUp = test_service.BridgeMVPTests.setUp
    tearDown = test_service.BridgeMVPTests.tearDown

    def test_note_is_saved_with_payload_once(self):
        self.store.set_execution_backend([self.connection['id']], 'claude')
        self.store.set_run_settings([self.connection['id']], 'haiku', 'low')
        transport = RecordingTransport()
        engine = Engine(self.store, FakeTransport(), claude_transport=transport)
        key = self.store.authenticate('Bearer ' + self.connection['api_key'])
        _, task = self.store.submit(key, {'message': '采集一个产品'}, 'note-test-001')
        with patch.dict('os.environ', {'CLAUDE_MODEL': ''}):
            engine.tick()
        sent = next(iter(transport.messages.values()))[0]
        self.assertEqual(sent.count('[Bridge 模型设置]'), 1)
        with self.store.db() as db:
            saved = db.execute('SELECT content FROM delivery_payloads').fetchone()[0]
        self.assertEqual(saved, sent)
        self.assertEqual(transport.runs[-1], {'model': 'haiku', 'effort': 'low'})


if __name__ == '__main__':
    unittest.main()
