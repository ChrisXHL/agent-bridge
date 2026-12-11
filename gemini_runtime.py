"""agy (Google Antigravity CLI) execution backend for robots assigned to the `gemini` backend.

Local patch 2026-12-04: Google replaced the Gemini CLI with `agy`; the backend id
stays `gemini` so saved robots, settings and migration files keep working.

Same transport surface as ClaudeTransport (start_thread, send, read, interrupt,
resume_thread, release_idle, close) on top of `agy -p <prompt> --output-format
stream-json`. agy picks its own conversation id, so a Bridge thread stores the
id from the first `init` event and later turns pass `--conversation <id>`.
Turns run detached and write to files, so they survive a Bridge restart; the
durable turn bookkeeping is inherited from ClaudeTransport.
"""
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path

import claude_runtime
from claude_runtime import (ClaudeTransport, REPLY_FORMAT, MAX_RESUMES, TIMEOUT_KILL_GRACE,
                            _alive, _killpg, _initial_activity, _file_sizes)

LOG = logging.getLogger("codex_bridge.gemini")
CLI_NAME = "agy CLI"
TURN_TIMEOUT = int(os.getenv("AGY_TURN_TIMEOUT", os.getenv("GEMINI_TURN_TIMEOUT", str(12 * 3600))))
IDLE_TIMEOUT = int(os.getenv("AGY_IDLE_TIMEOUT", os.getenv("GEMINI_IDLE_TIMEOUT", str(2 * 3600))))
_STRIP_ENV = claude_runtime._STRIP_ENV + ("GEMINI_CLI", "GEMINI_CLI_IDE_SERVER_PORT")
TURN_PREFIX = "[回复格式要求] " + REPLY_FORMAT + "\n\n"


def resolve_gemini_binary(explicit=None):
    """Path of the agy binary (name kept for existing callers)."""
    explicit = explicit or os.getenv("AGY_BIN")
    if explicit:
        return explicit
    for candidate in (Path.home() / ".local/bin/agy", Path("/opt/homebrew/bin/agy"), Path("/usr/local/bin/agy")):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return shutil.which("agy") or "agy"


resolve_agy_binary = resolve_gemini_binary


def child_env(binary=None):
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.setdefault("HOME", str(Path.home()))
    resolved = Path(binary or resolve_gemini_binary()).resolve()
    env["PATH"] = os.pathsep.join([str(resolved.parent), env.get("PATH") or "/usr/bin:/bin"])
    env.setdefault("NO_COLOR", "1")
    return env


def signed_in(timeout=30):
    """True when agy is installed and signed in (`agy usage` fails when signed out)."""
    binary = resolve_gemini_binary()
    try:
        return subprocess.run([binary, "usage"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, env=child_env(binary), timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _result(stdout):
    """The final `result` payload of an agy stream-json run, or {}."""
    found = {}
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            found = event.get("result") or {}
    return found


def check_ready(directory, timeout=120):
    """One tiny headless run: True when the CLI starts, is signed in and answers."""
    binary = resolve_gemini_binary()
    cmd = [binary, "-p", "仅用于检查 agy CLI 是否可执行，只回复 ready", "--output-format", "stream-json",
           "--mode", "plan"]
    model = os.getenv("AGY_MODEL")
    if model:
        cmd += ["--model", model]
    log = Path(directory) / "gemini-backend-check.log"
    with log.open("ab") as err:
        p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, cwd=str(directory),
                           env=child_env(binary), timeout=timeout)
        err.write(p.stdout[-4000:])
    value = _result(p.stdout)
    return (p.returncode == 0 and str(value.get("status", "")).upper() == "SUCCESS"
            and bool(str(value.get("response", "")).strip()))


class GeminiTransport(ClaudeTransport):
    def __init__(self, state_dir, gemini_bin=None, approval_mode=None, model=None):
        self.gemini_bin = resolve_gemini_binary(gemini_bin)
        self.model = model or os.getenv("AGY_MODEL")
        self.path = str(Path(state_dir) / "gemini-threads.sqlite3")
        self.lock = threading.Lock()
        self.procs = {}
        self.interrupting = set()
        self.auth_retried = set()
        self.closed = False
        with self._db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS threads (id TEXT PRIMARY KEY, cwd TEXT NOT NULL,
              session_started INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, seq INTEGER NOT NULL,
              status TEXT NOT NULL, user_text TEXT NOT NULL, agent_text TEXT, error TEXT,
              started_at REAL NOT NULL, finished_at REAL, model TEXT, pid INTEGER, out_path TEXT,
              resumes INTEGER NOT NULL DEFAULT 0);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            if "conversation_id" not in columns:
                db.execute("ALTER TABLE threads ADD COLUMN conversation_id TEXT")
                # Sessions from the retired Gemini CLI cannot be resumed by agy.
                db.execute("UPDATE threads SET session_started=0")
            claude_runtime.ensure_run_columns(db)
        self.turn_dir = Path(state_dir) / "gemini-turns"
        self.turn_dir.mkdir(mode=0o700, exist_ok=True)
        self.recover()

    def refresh_mcp(self, cwd=None):
        # agy reads its own MCP configuration; permissions are skipped for unattended turns.
        pass

    def start_thread(self, cwd):
        thread_id = str(uuid.uuid4())
        with self._db() as db:
            db.execute("INSERT INTO threads (id,cwd,session_started,created_at) VALUES (?,?,0,?)",
                       (thread_id, cwd, time.time()))
        return thread_id

    def conversation_id(self, thread_id):
        with self._db() as db:
            row = db.execute("SELECT conversation_id FROM threads WHERE id=?", (thread_id,)).fetchone()
        return row[0] if row else None

    def _command(self, thread, message, out_path, run=None):
        cmd = [self.gemini_bin, "-p", message, "--output-format", "stream-json", "--dangerously-skip-permissions"]
        # No --add-dir: agy treats an added folder as "the current folder" and wrote task files
        # there instead of the robot's folder. With permissions skipped it still reads Bridge
        # attachments and runs Bridge scripts by absolute path.
        # The log path carries the Bridge thread id, which _alive() needs to recognise the process.
        cmd += ["--log-file", str(Path(out_path).with_suffix(f".{thread['id']}.log"))]
        conversation = self.conversation_id(thread["id"]) if thread["session_started"] else None
        if conversation:
            cmd += ["--conversation", conversation]
        model = (run or {}).get('model') or self.model
        if model:
            cmd += ["--model", model]
        return cmd

    def _run(self, thread, turn_id, message):
        """Launch one detached attempt of a turn, then follow its output file."""
        try:
            out_path = self.turn_dir / f"{turn_id}.{int(time.time() * 1000)}.jsonl"
            with open(out_path, "ab") as out, open(out_path.with_suffix(".err"), "ab") as err:
                proc = subprocess.Popen(self._command(thread, TURN_PREFIX + message, out_path, self._turn_run(turn_id)), cwd=thread["cwd"],
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        env=child_env(self.gemini_bin), start_new_session=True)
            with self._db() as db:
                db.execute("UPDATE turns SET pid=?,out_path=? WHERE id=?", (proc.pid, str(out_path), turn_id))
        except Exception as exc:
            LOG.exception("agy turn could not start turn=%s", turn_id)
            self._finish(turn_id, "failed", None, f"无法启动 agy CLI：{type(exc).__name__}")
            return
        with self.lock:
            self.procs[turn_id] = proc
        self._watch(thread, turn_id, str(out_path), proc.pid, proc)

    def _started(self, thread_id, conversation):
        with self._db() as db:
            db.execute("UPDATE threads SET session_started=1,conversation_id=? WHERE id=?", (conversation, thread_id))

    def _watch(self, thread, turn_id, out_path, pid, proc=None):
        """Follow a turn's stream-json output until its process ends; works for reattached turns too."""
        with self._db() as db:
            started = db.execute("SELECT started_at FROM turns WHERE id=?", (turn_id,)).fetchone()[0]
        result, text, final, buffer, offset = None, "", "", b"", 0
        err_path = str(Path(out_path).with_suffix(".err"))
        log_path = str(Path(out_path).with_suffix(f".{thread['id']}.log"))
        last_activity = _initial_activity(started, (out_path, err_path, log_path))
        watched_sizes = _file_sizes((err_path, log_path))
        first_read = True
        timed_out, kill_at = None, None
        try:
            while True:
                alive = proc.poll() is None if proc else _alive(pid, thread["id"])
                with open(out_path, "rb") as f:
                    f.seek(offset); chunk = f.read(); offset += len(chunk)
                now = time.time()
                if first_read:
                    first_read = False
                elif chunk:
                    last_activity = now
                for p, prev_size in list(watched_sizes.items()):
                    try:
                        cur_size = os.path.getsize(p)
                    except OSError:
                        cur_size = 0
                    if cur_size > prev_size:
                        watched_sizes[p] = cur_size
                        last_activity = now
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                for line in lines:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    kind = event.get("event")
                    if kind == "init":
                        conversation = event.get("conversation_id")
                        if conversation:
                            self._started(thread["id"], conversation)
                            thread = {**thread, "session_started": 1}
                    elif kind == "step_update":
                        step = event.get("step_update") or {}
                        if step.get("step_type") == "agent_response":
                            text += step.get("text_delta") or ""
                            if text.strip():
                                final = text
                        elif step.get("step_type") == "tool":
                            # Text before a tool call is commentary; the answer is what follows the last tool.
                            text = ""
                    elif kind == "result":
                        result = event.get("result") or {}
                        model = result.get("model")
                        if model:
                            with self._db() as db:
                                db.execute("UPDATE turns SET model=? WHERE id=?", (str(model), turn_id))
                if self.closed:
                    return
                if not alive:
                    if proc:
                        proc.wait()
                    break
                if not timed_out:
                    if IDLE_TIMEOUT > 0 and now - last_activity > IDLE_TIMEOUT:
                        timed_out = "idle"
                    elif TURN_TIMEOUT > 0 and now - started > TURN_TIMEOUT:
                        timed_out = "wall"
                if timed_out:
                    if kill_at is None:
                        LOG.warning("agy turn timeout (%s) turn=%s pid=%s elapsed=%.0fs idle=%.0fs",
                                    timed_out, turn_id, pid, now - started, now - last_activity)
                        _killpg(pid, signal.SIGTERM)
                        kill_at = now
                    elif now - kill_at > TIMEOUT_KILL_GRACE:
                        _killpg(pid, signal.SIGKILL)
                time.sleep(0.5)
        except Exception:
            LOG.exception("agy turn watcher crashed turn=%s", turn_id)
        finally:
            with self.lock:
                self.procs.pop(turn_id, None)
        with self._db() as db:
            row = db.execute("SELECT status,user_text,resumes FROM turns WHERE id=?", (turn_id,)).fetchone()
        if not row or row["status"] != "inProgress":
            return
        status = str((result or {}).get("status", "")).upper()
        if result and status == "SUCCESS":
            answer = str(result.get("response") or "").strip() or text.strip() or final.strip()
            self._finish(turn_id, "completed", answer or "（agy 没有输出文字）", None)
        elif turn_id in self.interrupting:
            self._finish(turn_id, "interrupted", None, "agy CLI 执行被终止")
        elif result:
            self._finish(turn_id, "failed", None, str(result.get("error") or "agy CLI 执行失败")[:2000])
        elif timed_out:
            reason = "长时间无输出" if timed_out == "idle" else "超过单轮时长上限"
            self._finish(turn_id, "failed", None, f"agy CLI 执行超时（{reason}）")
        elif row["resumes"] < MAX_RESUMES and not self._fatal(out_path):
            # The process vanished without a result (crash, reboot): continue the same conversation.
            self._continue(thread, turn_id, row)
        else:
            err = self._err_tail(out_path)[-800:].strip()
            self._finish(turn_id, "failed", None, "agy CLI 执行失败" + (f"：{err}" if err else ""))

    @staticmethod
    def _fatal(out_path):
        """Startup errors a retry cannot fix (sign-in, bad flags, quota)."""
        tail = ClaudeTransport._err_tail(out_path).lower()
        return any(s in tail for s in ("sign in", "not signed", "flag provided but not defined", "unknown flag",
                                        "permission denied", "quota", "resource_exhausted", "limit reached"))

    def skill_refs(self, thread_id, turn_id):
        """Skills a finished agy turn used: SKILL.md reads via view_file or run_command."""
        from assistant_skills import refs_from_tool
        refs = []
        for event in self._turn_events(turn_id):
            step = event.get("step_update") if event.get("event") == "step_update" else None
            if isinstance(step, dict) and step.get("step_type") == "tool" and step.get("state") == "DONE":
                info = step.get("tool_info") or {}
                refs += refs_from_tool(info.get("name") or step.get("tool_name"), info.get("parameters") or {})
        return refs

    def _retry_with_token(self, *args):
        return False

    def _finish(self, turn_id, status, text, error):
        with self._db() as db:
            db.execute("UPDATE turns SET status=?,agent_text=?,error=?,finished_at=? WHERE id=? AND status='inProgress'",
                       (status, text, error, time.time(), turn_id))
        self.interrupting.discard(turn_id)
        LOG.info("agy turn finished turn=%s status=%s", turn_id, status)


AgyTransport = GeminiTransport
