"""agy backend (id `gemini`): stream-json parsing, conversation resume and failures, with a fake CLI.

The event shapes follow a real `agy -p ... --output-format stream-json` run (agy 1.5.24).
"""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import gemini_runtime
from gemini_runtime import GeminiTransport

FAKE = r'''#!/usr/bin/env python3
import json, sys, os, uuid
args = sys.argv[1:]
prompt = args[args.index("-p") + 1]
log = os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.jsonl")
open(log, "a").write(json.dumps(args) + "\n")
cid = args[args.index("--conversation") + 1] if "--conversation" in args else "conv-" + uuid.uuid4().hex[:8]
def emit(kind, **body): print(json.dumps({"event": kind, **body}), flush=True)
def step(**s): emit("step_update", step_update={"conversation_id": cid, **s})
if "FAIL" in prompt:
    emit("result", result={"conversation_id": cid, "status": "ERROR", "response": "", "error": "quota exhausted"})
    sys.exit(1)
emit("init", conversation_id=cid, init={"cwd": os.getcwd()})
import time as _t
_sleep = float(os.environ.get("FAKE_AGY_SLEEP", "0"))
if _sleep:
    _t.sleep(_sleep)
for _i in range(int(os.environ.get("FAKE_AGY_TICKS", "0"))):
    _t.sleep(float(os.environ.get("FAKE_AGY_TICK_SLEEP", "0.4")))
    step(step_index=_i + 1, state="ACTIVE", step_type="agent_response", text_delta=".")
step(step_index=0, state="DONE", step_type="user_input")
step(step_index=1, state="ACTIVE", step_type="agent_response", text_delta="我先看一下")
step(step_index=2, state="DONE", step_type="tool", tool_name="run_command")
step(step_index=3, state="ACTIVE", step_type="agent_response", text_delta="最终")
step(step_index=3, state="DONE", step_type="agent_response", text_delta="答案")
emit("result", result={"conversation_id": cid, "status": "SUCCESS", "response": "最终答案\n", "num_turns": 1})
'''


class AgyRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "agy"
        self.bin.write_text(FAKE)
        self.bin.chmod(0o755)
        self.t = GeminiTransport(self.dir, gemini_bin=str(self.bin))

    def tearDown(self):
        self.t.close()
        self.tmp.cleanup()

    def wait(self, thread):
        for _ in range(100):
            value = self.t.read(thread)
            if value["status"]["type"] == "idle":
                return value["turns"][-1]
            time.sleep(0.1)
        self.fail("turn did not finish")

    def calls(self):
        return [json.loads(line) for line in (self.dir / "calls.jsonl").read_text().splitlines()]

    def test_final_answer_and_second_turn_resumes_same_conversation(self):
        thread = self.t.start_thread(str(self.dir))
        self.t.send(thread, "你好")
        turn = self.wait(thread)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["items"][-1]["text"], "最终答案")
        conversation = self.t.conversation_id(thread)
        self.assertTrue(conversation.startswith("conv-"))
        self.t.send(thread, "继续")
        self.assertEqual(self.wait(thread)["status"], "completed")
        first, second = self.calls()
        self.assertNotIn("--conversation", first)
        self.assertEqual(second[second.index("--conversation") + 1], conversation)
        self.assertIn("--dangerously-skip-permissions", first)
        self.assertIn("你好", first[first.index("-p") + 1])
        # The Bridge thread id is in the command line so a restarted Bridge can recognise the process.
        self.assertIn(thread, first[first.index("--log-file") + 1])
        # No extra folders: agy would treat one as its working folder and write files there.
        self.assertNotIn("--add-dir", first)

    def test_error_result_fails_with_message(self):
        thread = self.t.start_thread(str(self.dir))
        self.t.send(thread, "FAIL")
        turn = self.wait(thread)
        self.assertEqual(turn["status"], "failed")
        self.assertIn("quota exhausted", turn["error"])

    def test_old_gemini_sessions_start_fresh(self):
        self.t.close()
        other = self.dir / "old"
        other.mkdir()
        with sqlite3.connect(other / "gemini-threads.sqlite3") as db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, cwd TEXT NOT NULL,"
                       " session_started INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL)")
            db.execute("INSERT INTO threads VALUES ('old-thread', ?, 1, 0)", (str(self.dir),))
        self.t = GeminiTransport(other, gemini_bin=str(self.bin))
        with sqlite3.connect(other / "gemini-threads.sqlite3") as db:
            self.assertEqual(db.execute("SELECT session_started,conversation_id FROM threads").fetchone(), (0, None))

    def test_active_output_survives_past_idle_timeout(self):
        os.environ["FAKE_AGY_TICKS"] = "5"; self.addCleanup(os.environ.pop, "FAKE_AGY_TICKS", None)
        os.environ["FAKE_AGY_TICK_SLEEP"] = "0.5"; self.addCleanup(os.environ.pop, "FAKE_AGY_TICK_SLEEP", None)
        with patch.object(gemini_runtime, "IDLE_TIMEOUT", 1.5), patch.object(gemini_runtime, "TURN_TIMEOUT", 20):
            thread = self.t.start_thread(str(self.dir))
            self.t.send(thread, "steady")
            turn = self.wait(thread)
            self.assertEqual(turn["status"], "completed")

    def test_silent_hang_triggers_idle_timeout(self):
        os.environ["FAKE_AGY_SLEEP"] = "30"; self.addCleanup(os.environ.pop, "FAKE_AGY_SLEEP", None)
        with patch.object(gemini_runtime, "IDLE_TIMEOUT", 1.5), patch.object(gemini_runtime, "TURN_TIMEOUT", 60):
            thread = self.t.start_thread(str(self.dir))
            self.t.send(thread, "hung")
            turn = self.wait(thread)
            self.assertEqual(turn["status"], "failed")
            self.assertIn("agy CLI 执行超时", turn["error"])
            self.assertIn("长时间无输出", turn["error"])


if __name__ == "__main__":
    unittest.main()
