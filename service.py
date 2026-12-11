#!/usr/bin/env python3
"""Codex Bridge MVP: local transport, durable task inbox, and V3.2 panel."""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import resource
import secrets
import shlex
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as _ThreadingHTTPServer


class ThreadingHTTPServer(_ThreadingHTTPServer):
    # Default backlog (5) is smaller than one panel refresh burst (6 parallel requests).
    request_queue_size = 128
from pathlib import Path
from urllib.parse import urlsplit

from codex_http_bridge import AppServerClient, BridgeError, RpcError, Bridge
from feishu_settings import load as load_feishu_settings, public as public_feishu_settings
from feishu_settings import complete_pairing, save as save_feishu_settings, start_pairing
from feishu_probe import probe as probe_feishu
from feishu_supervisor import FeishuSupervisor, MultiFeishuSupervisor
from feishu_groups import GroupSettings
from feishu_worker import Inbox
from legacy_history import LegacyHistory
from assistant_onboarding import AssistantOnboarding
from assistant_manager import AssistantManager
from assistant_collaboration import AssistantCollaboration, install as install_collaboration, COLLABORATION_WAITING

LOG = logging.getLogger("codex_bridge")
ROOT = Path(__file__).resolve().parent
STATUSES = {"等待 Codex", "执行中", "需要你处理", "已完成", "失败", "已停止"}
MAX_BODY = 8 * 1024 * 1024
CODEX_APPROVAL_POLICY = "never"
CODEX_SANDBOX_MODE = "danger-full-access"
CODEX_REASONING_EFFORT = "medium"
MAX_ACTIVE_TASKS = int(os.getenv("BRIDGE_MAX_ACTIVE_TASKS", "10"))
MAX_CONCURRENCY = 20
BACKENDS = ('codex', 'claude', 'gemini')
BACKEND_NAMES = {'codex': 'Codex', 'claude': 'Claude Code', 'gemini': 'agy CLI'}  # 'gemini' id now runs agy
RESUMABLE_BACKENDS = ('claude', 'gemini')  # Own durable turn store; continue interrupted turns themselves.
TARGET_NOFILE_LIMIT = 4096

# Local patch 2026-12-03 (infra hold): a Codex turn that fails because of the
# account or service (expired login, usage limit, routing timeout) is not the
# task's fault. Instead of ending as 失败 the same task is re-queued and every
# Codex delivery pauses until the hold expires; see Engine._codex_infra_requeue.
CODEX_INFRA_HOLD_KEY = 'codex_infra_hold'
CODEX_INFRA_MAX_RETRIES = int(os.getenv('BRIDGE_CODEX_INFRA_MAX_RETRIES', '30'))
CODEX_INFRA_NOTE = ('（系统说明：上一轮因 Codex 服务侧问题（登录失效、额度用尽或连接超时）没有执行完，'
                    'Bridge 已在恢复后原样重试。请先核对此前是否已有部分完成或已经写入、发送的内容，'
                    '避免重复建档或重复发送，再继续完成原任务。）')
_INFRA_RULES = (
    # (pattern, hold seconds, label)
    (re.compile(r'usageLimitExceeded|usage limit', re.I), 3600, '额度用尽'),
    (re.compile(r'could not be refreshed|\bunauthorized\b|sign in again|401 Unauthorized', re.I), 1800, '登录失效'),
    (re.compile(r'rate.?limit|Too Many Requests|HTTP 429|overloaded', re.I), 600, '限流'),
    (re.compile(r'workspace routing discovery timed out|stream disconnected|connection (?:reset|refused)', re.I), 300,
     '连接超时'),
)
_RETRY_AT = re.compile(r'try again at (\w+) (\d{1,2})(?:st|nd|rd|th)?, (\d{4}),? (\d{1,2}):(\d{2}) ?([AP]M)', re.I)


def codex_infra_failure(error_text):
    """Return (label, hold_until) when a failed Codex turn was caused by the service, else None."""
    text = str(error_text or '')
    for pattern, seconds, label in _INFRA_RULES:
        if pattern.search(text):
            until = time.time() + seconds
            match = _RETRY_AT.search(text) if label == '额度用尽' else None
            if match:
                try:
                    stamp = time.strptime(' '.join(match.groups()), '%b %d %Y %I %M %p')
                    until = max(time.time() + 300, time.mktime(stamp) + 120)
                except ValueError:
                    pass
            return label, until
    return None


# Local patch 2026-12-06: Gemini (agy) quota protection and batch pacing.
# agy reports "Individual quota reached ... Resets in 12m28s" when a quota window is
# used up. Such a task is re-queued instead of failed and every Gemini delivery
# pauses until the reset. Connections listed in settings.gemini_pacing (RoboAtlas
# batch assistants) run one at a time, with a minimum gap, and only while the
# quota snapshot written by the gemini-usage poller stays above reserve floors.
GEMINI_HOLD_KEY = 'gemini_quota_hold'
GEMINI_PACING_KEY = 'gemini_pacing'
GEMINI_PACING_LAST_KEY = 'gemini_pacing_last_start'
GEMINI_USAGE_FILE = 'gemini-usage.json'
GEMINI_QUOTA_NOTE = ('（系统说明：上一轮因 Gemini 额度暂时用完没有执行完，Bridge 已在额度恢复后原样重试。'
                     '请先核对此前是否已有部分完成或已经写入、发送的内容，避免重复建档或重复发送，再继续完成原任务。）')
_GEMINI_QUOTA = re.compile(r'Individual quota reached|quota (?:reached|exceeded)|RESOURCE_EXHAUSTED', re.I)
_GEMINI_RESETS = re.compile(r'Resets in\s*(?:(\d+)h)?\s*(?:(\d+)m)?\s*(?:(\d+)s)?', re.I)


def gemini_quota_failure(error_text):
    """Hold-until timestamp when a failed agy turn ran out of quota, else None."""
    text = str(error_text or '')
    if not _GEMINI_QUOTA.search(text):
        return None
    match = _GEMINI_RESETS.search(text)
    seconds = 1800
    if match and any(match.groups()):
        h, m, sec = (int(x or 0) for x in match.groups())
        seconds = h * 3600 + m * 60 + sec
    return time.time() + max(seconds, 60) + 60


def now():
    return time.time()


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _open_in_terminal(command, tool):
    if sys.platform != "darwin":
        raise BridgeError(501, "terminal_unavailable", f"当前系统不支持从面板打开 {tool} 终端对话")
    script = ["-e", 'tell application "Terminal"', "-e", f"do script {json.dumps(command, ensure_ascii=False)}",
              "-e", "activate", "-e", "end tell"]
    try:
        opened = subprocess.run(["osascript", *script], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BridgeError(503, "terminal_unavailable", "无法打开终端，请检查 Terminal 是否可用") from exc
    if opened.returncode:
        LOG.warning("Could not open %s conversation in Terminal: %s", tool, opened.stderr.strip()[:300])
        raise BridgeError(503, "terminal_unavailable", "无法打开终端，请检查 Terminal 是否可用")
    return {"opened": True}


def open_codex_task_conversation(store, task):
    """Open a Bridge-owned Codex session in the Codex CLI (codex resume) in Terminal."""
    thread_id = task.get("thread_id")
    if not thread_id:
        raise BridgeError(409, "conversation_not_ready", "任务还没有建立对话")
    try:
        thread_id = str(uuid.UUID(thread_id))
    except (ValueError, TypeError) as exc:
        raise BridgeError(409, "conversation_unavailable", "对话标识无效") from exc
    if task["status"] in ("等待 Codex", "执行中"):
        raise BridgeError(409, "conversation_busy", "Codex 正在执行，完成后再打开对话")
    try:
        cwd = Path(store.project(task["project_id"])["path"])
    except BridgeError:
        cwd = None
    if not cwd or not cwd.is_dir():
        raise BridgeError(409, "project_unavailable", "工作文件夹暂时无法访问，不能打开 Codex 对话")
    import shutil
    search = os.pathsep.join([str(Path.home() / ".local/bin"), os.environ.get("PATH", ""), "/opt/homebrew/bin:/usr/local/bin"])
    codex_bin = shutil.which(os.getenv("CODEX_BIN", "codex"), path=search)
    if not codex_bin:
        raise BridgeError(503, "codex_unavailable", "本机找不到 Codex CLI")
    command = f"cd {shlex.quote(str(cwd))} && {shlex.quote(codex_bin)} resume {shlex.quote(thread_id)}"
    return _open_in_terminal(command, "Codex")


def open_claude_task_conversation(store, task_id):
    """Open a completed Bridge-owned Claude CLI session in Terminal."""
    task = store.task(task_id)
    if task.get("archived"):
        raise BridgeError(409, "historical_task", "这条历史任务没有可打开的对话")
    if task.get("execution_backend") == "gemini":
        return open_gemini_task_conversation(store, task)
    if task.get("execution_backend") != "claude":
        return open_codex_task_conversation(store, task)
    thread_id = task.get("thread_id")
    if not thread_id:
        raise BridgeError(409, "conversation_not_ready", "任务还没有建立对话")
    try:
        thread_id = str(uuid.UUID(thread_id))
    except (ValueError, TypeError) as exc:
        raise BridgeError(409, "conversation_unavailable", "对话标识无效") from exc
    if task["status"] in ("等待 Codex", "执行中"):
        raise BridgeError(409, "conversation_busy", "Claude 正在执行，完成后再打开对话")
    state_path = Path(store.db_path).parent / "claude-threads.sqlite3"
    if not state_path.is_file():
        raise BridgeError(404, "conversation_unavailable", "这条任务的 Claude 会话记录不存在")
    with sqlite3.connect(state_path, timeout=5) as db:
        row = db.execute("SELECT cwd,session_started FROM threads WHERE id=?", (thread_id,)).fetchone()
        busy = db.execute("SELECT 1 FROM turns WHERE thread_id=? AND status='inProgress' LIMIT 1",
                          (thread_id,)).fetchone()
    if not row or not row[1]:
        raise BridgeError(409, "conversation_not_ready", "Claude 对话尚未创建成功")
    if busy:
        raise BridgeError(409, "conversation_busy", "Claude 正在执行，完成后再打开对话")
    cwd = Path(row[0])
    if not cwd.is_dir():
        raise BridgeError(409, "project_unavailable", "工作文件夹暂时无法访问，不能打开 Claude 对话")
    if sys.platform != "darwin":
        raise BridgeError(501, "terminal_unavailable", "当前系统不支持从面板打开 Claude 终端对话")
    from claude_runtime import resolve_claude_binary
    try:
        claude_bin = resolve_claude_binary(None)
    except Exception as exc:
        raise BridgeError(503, "claude_unavailable", "本机找不到 Claude Code CLI") from exc
    command = f"cd {shlex.quote(str(cwd))} && {shlex.quote(str(claude_bin))} --resume {shlex.quote(thread_id)}"
    script = ["-e", 'tell application "Terminal"', "-e", f"do script {json.dumps(command, ensure_ascii=False)}",
              "-e", "activate", "-e", "end tell"]
    try:
        opened = subprocess.run(["osascript", *script], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BridgeError(503, "terminal_unavailable", "无法打开终端，请检查 Terminal 是否可用") from exc
    if opened.returncode:
        LOG.warning("Could not open Claude conversation in Terminal: %s", opened.stderr.strip()[:300])
        raise BridgeError(503, "terminal_unavailable", "无法打开终端，请检查 Terminal 是否可用")
    return {"opened": True}


def open_gemini_task_conversation(store, task):
    """Open a completed Bridge-owned agy conversation in Terminal."""
    try:
        thread_id = str(uuid.UUID(task.get("thread_id") or ""))
    except (ValueError, TypeError) as exc:
        raise BridgeError(409, "conversation_not_ready", "任务还没有建立对话") from exc
    if task["status"] in ("等待 Codex", "执行中"):
        raise BridgeError(409, "conversation_busy", "agy 正在执行，完成后再打开对话")
    state_path = Path(store.db_path).parent / "gemini-threads.sqlite3"
    if not state_path.is_file():
        raise BridgeError(404, "conversation_unavailable", "这条任务的 agy 会话记录不存在")
    with sqlite3.connect(state_path, timeout=5) as db:
        try:
            row = db.execute("SELECT cwd,session_started,conversation_id FROM threads WHERE id=?", (thread_id,)).fetchone()
        except sqlite3.OperationalError:
            row = None
        busy = db.execute("SELECT 1 FROM turns WHERE thread_id=? AND status='inProgress' LIMIT 1",
                          (thread_id,)).fetchone()
    if not row or not row[1] or not row[2]:
        raise BridgeError(409, "conversation_not_ready", "agy 对话尚未创建成功")
    if busy:
        raise BridgeError(409, "conversation_busy", "agy 正在执行，完成后再打开对话")
    cwd = Path(row[0])
    if not cwd.is_dir():
        raise BridgeError(409, "project_unavailable", "工作文件夹暂时无法访问，不能打开 agy 对话")
    if sys.platform != "darwin":
        raise BridgeError(501, "terminal_unavailable", "当前系统不支持从面板打开 agy 终端对话")
    from gemini_runtime import resolve_gemini_binary
    command = (f"cd {shlex.quote(str(cwd))} && {shlex.quote(resolve_gemini_binary())} "
               f"--conversation {shlex.quote(row[2])}")
    return _open_in_terminal(command, "agy")


def raise_nofile_limit(target=TARGET_NOFILE_LIMIT):
    """Raise this service's soft limit before launching its Codex app-server."""
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        desired = target if hard == resource.RLIM_INFINITY else min(target, hard)
        if soft < desired:
            resource.setrlimit(resource.RLIMIT_NOFILE, (desired, hard))
            soft = desired
        LOG.info("file descriptor limit soft=%s hard=%s", soft, hard)
    except (OSError, ValueError) as exc:
        LOG.warning("could not raise file descriptor limit: %s", exc)


class LocalCodexTransport:
    """Reuses the verified HTTP Bridge App Server client and readback rule."""
    def __init__(self, client=None, verify_seconds=90):
        self.client = client or AppServerClient(experimental_api=True)
        self.verify_seconds = verify_seconds

    def start_thread(self, cwd):
        response = self.client.request("thread/start", {
            "cwd": cwd, "approvalPolicy": CODEX_APPROVAL_POLICY, "sandbox": CODEX_SANDBOX_MODE,
            "ephemeral": False, "serviceName": "codex_bridge",
        })
        thread_id = response.get("thread", {}).get("id")
        if not thread_id:
            raise RuntimeError("Codex did not return a thread ID")
        return thread_id

    def send(self, thread_id, message):
        return self.send_with_receipt(thread_id, message)

    def send_with_receipt(self, thread_id, message, receipt_id=None, on_accepted=None, model=None, effort=None):
        response = self.client.request("turn/start", {
            "threadId": thread_id, "input": [{"type": "text", "text": message}],
            **({"clientUserMessageId": str(uuid.uuid5(uuid.NAMESPACE_URL, receipt_id))} if receipt_id else {}),
            "approvalPolicy": CODEX_APPROVAL_POLICY,
            "sandboxPolicy": {"type": "dangerFullAccess"},
            "effort": effort or CODEX_REASONING_EFFORT,
            **({"model": model} if model else {}),
        })
        turn_id = response.get("turn", {}).get("id")
        if not turn_id:
            raise BridgeError(503,"delivery_uncertain","Codex did not return a turn identifier")
        if turn_id and on_accepted:
            # Save acceptance before readback: a restart during verification
            # must not lose the only identifier that can disambiguate the turn.
            on_accepted(turn_id)
        deadline = time.monotonic() + self.verify_seconds
        logged = False
        while True:
            try:
                thread = self.read(thread_id)
                turns = [t for t in thread.get("turns", []) if not turn_id or t.get("id") == turn_id]
                if Bridge._message_seen({"turns": turns}, message):
                    return turn_id
                if not logged:
                    LOG.info("awaiting Codex readback thread=%s turns=%s status=%s", thread_id,
                             len(thread.get("turns") or []), thread.get("status"))
                    logged = True
            except (RpcError, BridgeError) as exc:
                if not logged:
                    LOG.info("Codex readback pending thread=%s reason=%s", thread_id, type(exc).__name__)
                    logged = True
            if time.monotonic() >= deadline:
                raise BridgeError(503, "delivery_uncertain", "Codex accepted the turn; message readback is pending",
                                  extra={"turn_id": turn_id})
            time.sleep(0.4)

    def read(self, thread_id):
        return self.client.request("thread/read", {"threadId": thread_id, "includeTurns": True}).get("thread", {})

    def resume_thread(self, thread_id):
        self.client.request("thread/resume", {
            "threadId": thread_id,
            "approvalPolicy": CODEX_APPROVAL_POLICY,
            "sandbox": CODEX_SANDBOX_MODE,
        })

    def queued_receipt(self, thread_id, receipt_id):
        client_id = str(uuid.uuid5(uuid.NAMESPACE_URL,receipt_id))
        cursor = None
        while True:
            params = {'threadId':thread_id,'limit':100}
            if cursor:params['cursor']=cursor
            page = self.client.request('thread/queue/list',params)
            for item in page.get('data',[]):
                if item.get('clientUserMessageId') == client_id:return item
            cursor = page.get('nextCursor')
            if not cursor:return None

    def enqueue_desktop(self, thread_id, message, receipt_id):
        existing = self.queued_receipt(thread_id,receipt_id)
        expected = [{'type':'text','text':message}]
        if existing:
            if existing.get('input') != expected:
                raise BridgeError(409,'queue_payload_changed','Queued request differs from the saved request')
            return existing
        return self.client.request('thread/queue/add',{'threadId':thread_id,'input':expected,
            'clientUserMessageId':str(uuid.uuid5(uuid.NAMESPACE_URL,receipt_id))})['queuedSubmission']

    def release_idle(self):
        # A loaded app-server thread holds the writer lock, preventing CLI resume.
        self.client.close()

    def close(self):
        self.client.close()


class Store:
    def __init__(self, db_path, projects_path, codex_state_path=None):
        self.db_path = str(db_path)
        self.projects_path = Path(projects_path)
        self._projects_lock = threading.RLock()
        self.codex_state_path = Path(codex_state_path) if codex_state_path else None
        self._project_discovery_warning_at = 0.0
        self.history = LegacyHistory(Path(db_path).parent / "feishu-inbox.sqlite3")
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init()

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.db_path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _init(self):
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            install_collaboration(db)
            db.executescript("""
            CREATE TABLE IF NOT EXISTS connections (
              id TEXT PRIMARY KEY, source TEXT NOT NULL, project_id TEXT NOT NULL,
              api_key TEXT NOT NULL, api_key_hash TEXT UNIQUE NOT NULL,
              status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS tasks (
              id TEXT PRIMARY KEY, connection_id TEXT NOT NULL REFERENCES connections(id),
              thread_id TEXT, status TEXT NOT NULL, result TEXT, error_code TEXT,
              created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS messages (
              id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
              connection_id TEXT NOT NULL REFERENCES connections(id),
              request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
              content TEXT NOT NULL, delivery TEXT NOT NULL, turn_id TEXT,
              created_at REAL NOT NULL, updated_at REAL NOT NULL,
              UNIQUE(connection_id,request_id));
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS approvals (
              id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES tasks(id),
              method TEXT NOT NULL, detail TEXT NOT NULL, state TEXT NOT NULL,
              created_at REAL NOT NULL, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS delivery_payloads (
              message_id TEXT PRIMARY KEY REFERENCES messages(id), content TEXT NOT NULL);
            """)
            db.execute("INSERT OR IGNORE INTO settings(key,value) VALUES ('desktop_queue_after',?)",(str(now()),))
            if 'execution_backend' not in {r[1] for r in db.execute('PRAGMA table_info(connections)')}:
                db.execute("ALTER TABLE connections ADD COLUMN execution_backend TEXT NOT NULL DEFAULT 'codex'")
            connection_columns = {r[1] for r in db.execute('PRAGMA table_info(connections)')}
            if 'deleted_at' not in connection_columns:
                db.execute('ALTER TABLE connections ADD COLUMN deleted_at REAL')
            if 'status_before_delete' not in connection_columns:
                db.execute('ALTER TABLE connections ADD COLUMN status_before_delete TEXT')
            # Local patch: per-assistant model / reasoning effort ('' = the tool's default).
            if 'model' not in connection_columns:
                db.execute("ALTER TABLE connections ADD COLUMN model TEXT NOT NULL DEFAULT ''")
            if 'reasoning_effort' not in connection_columns:
                db.execute("ALTER TABLE connections ADD COLUMN reasoning_effort TEXT NOT NULL DEFAULT ''")
            if 'execution_backend' not in {r[1] for r in db.execute('PRAGMA table_info(tasks)')}:
                db.execute("ALTER TABLE tasks ADD COLUMN execution_backend TEXT NOT NULL DEFAULT 'codex'")
            if 'private' not in {r[1] for r in db.execute('PRAGMA table_info(tasks)')}:
                # Private-chat tasks are exempt from the per-backend concurrency limit.
                db.execute("ALTER TABLE tasks ADD COLUMN private INTEGER NOT NULL DEFAULT 0")
            # An interrupted send cannot be replayed safely without a Codex readback.
            db.execute("UPDATE messages SET delivery='uncertain' WHERE delivery='sending'")
            db.execute("""UPDATE tasks SET status='需要你处理', error_code='delivery_uncertain'
                WHERE status NOT IN ('已完成','失败','已停止')
                AND id IN (SELECT task_id FROM messages WHERE delivery='uncertain')""")
            db.execute("UPDATE approvals SET state='unavailable' WHERE state='pending'")
            db.execute("""UPDATE tasks SET status='需要你处理',
                result='Codex 审批连接已中断，请在 Codex 中查看任务并重新发起需要审批的操作。',
                error_code='approval_unavailable' WHERE id IN
                (SELECT task_id FROM approvals WHERE state='unavailable')""")
        try:
            os.chmod(self.db_path, 0o600)
        except OSError:
            pass

    def _codex_projects(self):
        """Read local Codex projects on each request so new projects appear immediately."""
        if os.getenv('BRIDGE_PROJECT_DISCOVERY')=='0':return []
        state_path = self.codex_state_path
        if state_path is None:
            codex_home = Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))
            candidates = sorted(codex_home.glob("state_*.sqlite"),
                                key=lambda p: int(p.stem.split("_")[-1]) if p.stem.split("_")[-1].isdigit() else -1)
            state_path = candidates[-1] if candidates else None
        if state_path is None or not state_path.is_file():
            return []
        try:
            with sqlite3.connect(state_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2) as db:
                projects = db.execute("""SELECT p.id, p.name, r.path FROM projects p
                    JOIN project_roots r ON r.project_id=p.id AND r.position=0
                    ORDER BY p.position, p.created_at_ms""").fetchall()
                self._project_discovery_warning_at = 0.0
                return projects
        except sqlite3.Error as exc:
            if now() - self._project_discovery_warning_at >= 60:
                LOG.warning("Codex project discovery unavailable at %s: %s", state_path, exc)
                self._project_discovery_warning_at = now()
            return []

    def projects(self):
        configured = json.loads(self.projects_path.read_text(encoding="utf-8")) if self.projects_path.exists() else {}
        result = []
        paths = set()
        for project_id, path in configured.items():
            # Keep inaccessible configured projects visible so their path can be repaired.
            result.append({"id": project_id, "name": Path(path).name, "path": path})
            try:
                paths.add(str(Path(path).resolve()))
            except OSError:
                paths.add(path)
        for project_id, name, path in self._codex_projects():
            if project_id in configured or not Path(path).is_dir():
                continue
            resolved = str(Path(path).resolve())
            if resolved in paths:
                continue
            result.append({"id": project_id, "name": name, "path": path})
            paths.add(resolved)
        return result

    def project(self, project_id):
        configured = json.loads(self.projects_path.read_text(encoding="utf-8")) if self.projects_path.exists() else {}
        if project_id in configured:
            path = configured[project_id]
            item = {"id": project_id, "name": Path(path).name, "path": path}
        else:
            item = next((p for p in self.projects() if p["id"] == project_id), None)
        if item:
            try:
                mode = Path(item["path"]).stat().st_mode
            except OSError as exc:
                raise BridgeError(503, "project_unavailable", "项目目录暂时无法访问") from exc
            if not stat.S_ISDIR(mode):
                raise BridgeError(503, "project_unavailable", "项目位置不是文件夹")
            return item
        raise BridgeError(404, "project_unavailable", "项目位置不可用，请重新选择项目")

    def update_project_path(self, project_id, path):
        if not isinstance(path, str) or not Path(path).is_absolute() or not Path(path).is_dir():
            raise BridgeError(400, "invalid_project_path", "请选择现有的项目文件夹")
        raw = json.loads(self.projects_path.read_text(encoding="utf-8"))
        if project_id not in raw and not any(item[0] == project_id for item in self._codex_projects()):
            with self.db() as db:
                connected = db.execute("SELECT 1 FROM connections WHERE project_id=? LIMIT 1", (project_id,)).fetchone()
            if not connected:
                raise BridgeError(404, "project_not_found", "项目不存在")
        raw[project_id] = str(Path(path).resolve(strict=True))
        temp = self.projects_path.with_suffix(".tmp")
        temp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(self.projects_path)
        return self.project(project_id)

    def register_project_path(self, path):
        if not isinstance(path, str) or not path.strip() or len(path) > 4096:
            raise BridgeError(400, "invalid_project_path", "请填写本机已有文件夹的完整路径")
        folder = Path(path.strip()).expanduser()
        if not folder.is_absolute() or not folder.is_dir():
            raise BridgeError(400, "invalid_project_path", "请选择本机已有文件夹，填写完整路径")
        try:
            resolved = folder.resolve(strict=True)
        except OSError as exc:
            raise BridgeError(400, "invalid_project_path", "这个文件夹暂时无法访问") from exc
        if not os.access(resolved, os.R_OK | os.X_OK):
            raise BridgeError(400, "invalid_project_path", "Bridge 无法读取这个文件夹")
        with self._projects_lock:
            for project in self.projects():
                try:
                    if Path(project["path"]).resolve() == resolved:
                        return project
                except OSError:
                    continue
            raw = json.loads(self.projects_path.read_text(encoding="utf-8")) if self.projects_path.exists() else {}
            project_id = "folder_" + uuid.uuid4().hex[:16]
            raw[project_id] = str(resolved)
            self.projects_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.projects_path.with_name(self.projects_path.name + "." + uuid.uuid4().hex + ".tmp")
            try:
                temp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                temp.chmod(0o600)
                temp.replace(self.projects_path)
            finally:
                temp.unlink(missing_ok=True)
            return self.project(project_id)

    def create_connection(self, source, project_id):
        if not isinstance(source, str) or not 1 <= len(source.strip()) <= 60:
            raise BridgeError(400, "invalid_source", "请填写任务来源")
        self.project(project_id)
        cid = "conn_" + uuid.uuid4().hex[:16]
        key = "cb_" + secrets.token_urlsafe(36)
        t = now()
        with self.db() as db:
            db.execute("INSERT INTO connections (id,source,project_id,api_key,api_key_hash,status,created_at,updated_at,execution_backend) VALUES (?,?,?,?,?,?,?,?,?)",
                       (cid, source.strip(), project_id, key, digest(key), "待验证", t, t,
                        "claude" if os.getenv("BRIDGE_BACKEND", "codex").strip().lower() == "claude" else "codex"))
        return self.connection(cid, reveal=True)

    def connection(self, cid, reveal=False):
        with self.db() as db:
            row = db.execute("SELECT * FROM connections WHERE id=?", (cid,)).fetchone()
        if not row:
            raise BridgeError(404, "connection_not_found", "连接不存在")
        obj = dict(row)
        obj["project_name"] = next((p["name"] for p in self.projects() if p["id"] == obj["project_id"]), obj["project_id"])
        obj.pop("api_key_hash", None)
        if not reveal:
            obj.pop("api_key", None)
        return obj

    def connections(self, deleted=False):
        with self.db() as db:
            where = 'IS NOT NULL' if deleted else 'IS NULL'
            ids = [r["id"] for r in db.execute(f"SELECT id FROM connections WHERE deleted_at {where} ORDER BY created_at DESC")]
        return [self.connection(cid) for cid in ids]

    def remove_connection(self, cid):
        archived = set(self.history.tasks())
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            connection = db.execute('SELECT status,deleted_at FROM connections WHERE id=?', (cid,)).fetchone()
            if not connection:
                raise BridgeError(404, 'connection_not_found', '连接不存在')
            if connection['deleted_at'] is not None:
                raise BridgeError(409, 'connection_deleted', '这个连接已删除')
            active = [row['id'] for row in db.execute(
                "SELECT id FROM tasks WHERE connection_id=? AND status NOT IN ('已完成','失败','已停止')", (cid,))]
            if any(task_id not in archived for task_id in active):
                raise BridgeError(409, 'connection_busy', '这个连接还有未结束的任务，完成后才能删除')
            db.execute("UPDATE connections SET status='已停用',status_before_delete=?,deleted_at=?,updated_at=? WHERE id=?",
                       (connection['status'], now(), now(), cid))
        return self.connection(cid)

    def restore_connection(self, cid):
        with self.db() as db:
            connection = db.execute('SELECT deleted_at,status_before_delete FROM connections WHERE id=?', (cid,)).fetchone()
            if not connection:
                raise BridgeError(404, 'connection_not_found', '连接不存在')
            if connection['deleted_at'] is None:
                raise BridgeError(409, 'connection_not_deleted', '这个连接尚未删除')
            db.execute('UPDATE connections SET status=?,status_before_delete=NULL,deleted_at=NULL,updated_at=? WHERE id=?',
                       (connection['status_before_delete'] or '待验证', now(), cid))
        return self.connection(cid)

    def authenticate(self, bearer):
        if not bearer.startswith("Bearer "):
            raise BridgeError(401, "unauthorized", "连接密钥无效")
        key_hash = digest(bearer[7:])
        with self.db() as db:
            row = db.execute("SELECT * FROM connections WHERE api_key_hash=?", (key_hash,)).fetchone()
        if not row or not hmac.compare_digest(row["api_key_hash"], key_hash):
            raise BridgeError(401, "unauthorized", "连接密钥无效")
        if row["status"] == "已停用" or row['deleted_at'] is not None:
            raise BridgeError(403, "connection_disabled", "连接已停用")
        return dict(row)

    def update_connection(self, cid, payload):
        status = payload.get("status")
        if status not in ("已停用", "待验证", "可用") or set(payload) != {"status"}:
            raise BridgeError(400, "invalid_status", "连接状态无效")
        with self.db() as db:
            if db.execute('SELECT 1 FROM connections WHERE id=? AND deleted_at IS NOT NULL', (cid,)).fetchone():
                raise BridgeError(409, 'connection_deleted', '连接已删除，请先恢复')
            if status == "待验证" and db.execute(
                "SELECT 1 FROM messages WHERE connection_id=? AND delivery='delivered' LIMIT 1", (cid,)
            ).fetchone():
                status = "可用"
            if db.execute("UPDATE connections SET status=?,updated_at=? WHERE id=?", (status, now(), cid)).rowcount == 0:
                raise BridgeError(404, "connection_not_found", "连接不存在")
        return self.connection(cid)

    def set_execution_backend(self, cids, backend):
        if backend not in BACKENDS:
            raise BridgeError(400, 'invalid_backend', '请选择 Codex CLI、Claude Code CLI 或 agy CLI')
        import model_choices
        with self.db() as db:
            for cid in set(cids):
                # Model names belong to one tool: a switch falls back to the new tool's default
                # model; effort carries over where the new tool accepts it.
                if db.execute("""UPDATE connections SET
                        model=CASE WHEN execution_backend=? THEN model ELSE '' END,
                        reasoning_effort=CASE WHEN ? THEN reasoning_effort ELSE '' END,
                        execution_backend=?,updated_at=? WHERE id=?""",
                        (backend, backend in model_choices.EFFORT_BACKENDS, backend, now(), cid)).rowcount != 1:
                    raise BridgeError(404, 'connection_not_found', '连接不存在')
            self.follow_connection_backends(db)

    def set_run_settings(self, cids, model, effort):
        """Local patch: per-assistant model and reasoning effort; applies to turns started from now on."""
        import model_choices
        model, effort = (model or '').strip(), (effort or '').strip()
        if not model_choices.valid_model(model):
            raise BridgeError(400, 'invalid_model', '模型名称无效')
        if not model_choices.valid_effort(effort):
            raise BridgeError(400, 'invalid_effort', '推理强度无效')
        with self.db() as db:
            for cid in set(cids):
                if db.execute('UPDATE connections SET model=?,reasoning_effort=?,updated_at=? WHERE id=?',
                              (model, effort, now(), cid)).rowcount != 1:
                    raise BridgeError(404, 'connection_not_found', '连接不存在')

    def copy_run_settings(self, source, target):
        src = self.connection(source)
        self.set_execution_backend([target], src['execution_backend'])
        self.set_run_settings([target], src.get('model') or '', src.get('reasoning_effort') or '')

    @staticmethod
    def follow_connection_backends(db):
        """Local patch: a task still waiting to start runs on its assistant's current
        execution tool. Without this, switching an assistant from Codex to Claude left
        its queued tasks (and every topic follow-up serialized behind them) waiting in
        the Codex queue indefinitely. The old backend's thread cannot be resumed by the
        new one, so the task starts a fresh conversation there; nothing in flight moves."""
        return db.execute("""UPDATE tasks SET
                execution_backend=(SELECT c.execution_backend FROM connections c WHERE c.id=tasks.connection_id),
                thread_id=NULL, updated_at=?
            WHERE status='等待 Codex'
              AND COALESCE(error_code,'') NOT IN ('collaboration_waiting','codex_desktop_queued')
              AND COALESCE(execution_backend,'codex')!=
                  (SELECT COALESCE(c.execution_backend,'codex') FROM connections c WHERE c.id=tasks.connection_id)
              AND EXISTS (SELECT 1 FROM messages m WHERE m.task_id=tasks.id AND m.delivery='queued')
              AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.task_id=tasks.id
                  AND m.delivery IN ('sending','uncertain','desktop_queued'))""", (now(),)).rowcount

    def submit(self, connection, payload, request_id):
        if not isinstance(payload, dict) or set(payload) - {"task_id", "message", "request_id", "continue_from", "private"}:
            raise BridgeError(400, "invalid_request", "任务内容格式无效")
        message = payload.get("message")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 12000:
            raise BridgeError(400, "invalid_message", "任务内容需为 1 到 12000 字")
        if not isinstance(request_id, str) or not 8 <= len(request_id) <= 128 or not all(x.isalnum() or x in "-_.:" for x in request_id):
            raise BridgeError(400, "invalid_request_id", "request_id 需为 8 到 128 位字母、数字或 -_.:")
        private = payload.get("private", False)
        if not isinstance(private, bool):
            raise BridgeError(400, "invalid_request", "private 需为布尔值")
        requested_task = payload.get("task_id")
        continue_from = payload.get('continue_from')
        if continue_from is not None and (not isinstance(continue_from, str) or not continue_from or len(continue_from)>100 or requested_task):
            raise BridgeError(400, 'invalid_conversation', '连续对话的来源任务无效')
        if requested_task is not None and (not isinstance(requested_task, str) or len(requested_task) > 100):
            raise BridgeError(400, "invalid_task_id", "task_id 无效")
        if requested_task and requested_task in self.history.tasks():
            raise BridgeError(409, "historical_task", "旧版任务仅供查看，请从飞书发送新消息创建任务")
        if continue_from and continue_from in self.history.tasks():
            raise BridgeError(409, 'historical_task', '旧版归档任务不能续接')
        fingerprint = digest(json.dumps([requested_task, message], ensure_ascii=False))
        if continue_from:
            fingerprint = digest(json.dumps([requested_task, message, continue_from], ensure_ascii=False))
        cid = connection["id"]
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute('SELECT status,deleted_at,execution_backend FROM connections WHERE id=?', (cid,)).fetchone()
            if not current or current['status'] == '已停用' or current['deleted_at'] is not None:
                raise BridgeError(403, 'connection_disabled', '连接已停用')
            existing = db.execute("SELECT * FROM messages WHERE connection_id=? AND request_id=?", (cid, request_id)).fetchone()
            if existing:
                if existing["fingerprint"] != fingerprint:
                    raise BridgeError(409, "idempotency_conflict", "request_id 已用于另一条消息")
                task = db.execute("SELECT * FROM tasks WHERE id=?", (existing["task_id"],)).fetchone()
                return 200, {"task_id": task["id"], "status": task["status"], "duplicate": True}
            if requested_task:
                task = db.execute("SELECT * FROM tasks WHERE id=? AND connection_id=?", (requested_task, cid)).fetchone()
                if not task:
                    raise BridgeError(404, "task_not_found", "这个连接中没有该任务")
                if task['error_code'] == COLLABORATION_WAITING:
                    raise BridgeError(409,'conversation_busy','原任务还在等协作结果，请稍后续接')
                task_id = task["id"]
                if (task['execution_backend'] or 'codex') != (current['execution_backend'] or 'codex') and task['status'] not in ('执行中', '需要你处理'):
                    # Local patch: a follow-up on a task from before the assistant switched
                    # execution tools runs on the current tool in a fresh conversation,
                    # instead of re-queuing on the old tool.
                    db.execute('UPDATE tasks SET execution_backend=?,thread_id=NULL WHERE id=?',
                               (current['execution_backend'] or 'codex', task_id))
            else:
                thread_id = None
                if continue_from:
                    previous = db.execute('SELECT * FROM tasks WHERE id=? AND connection_id=?', (continue_from,cid)).fetchone()
                    if not previous:
                        raise BridgeError(404,'task_not_found','这个连接中没有该对话')
                    if previous['status'] not in ('已完成','失败','已停止'):
                        raise BridgeError(409,'conversation_busy','前一条消息尚未处理完成')
                    thread_id = previous['thread_id'] if previous['execution_backend'] == connection['execution_backend'] else None
                    if thread_id and db.execute("SELECT 1 FROM tasks WHERE thread_id=? AND status IN ('执行中','等待 Codex','需要你处理')",(thread_id,)).fetchone():
                        raise BridgeError(409,'conversation_busy','这个对话仍有消息在处理')
                task_id = "task_" + uuid.uuid4().hex[:20]
                t = now()
                # Keep each delivery and collaboration budget separate. Only the
                # Codex conversation is continued; completed records stay immutable.
                db.execute("INSERT INTO tasks (id,connection_id,thread_id,status,result,error_code,created_at,updated_at,execution_backend) VALUES (?,?,?,'等待 Codex',NULL,NULL,?,?,?)",
                           (task_id, cid, thread_id, t, t, connection['execution_backend']))
            t = now()
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,'queued',NULL,?,?)",
                       ("msg_" + uuid.uuid4().hex[:20], task_id, cid, request_id, fingerprint, message.strip(), t, t))
            db.execute("UPDATE tasks SET status='等待 Codex',result=NULL,error_code=NULL,updated_at=? WHERE id=?", (t, task_id))
            if private:
                db.execute("UPDATE tasks SET private=1 WHERE id=?", (task_id,))
        return 202, {"task_id": task_id, "status": "等待 Codex", "duplicate": False}

    def tasks(self):
        with self.db() as db:
            rows = db.execute("""SELECT t.*, c.source,c.project_id,(SELECT target_name FROM assistant_calls a WHERE a.child_task=t.id) AS collaborator_name FROM tasks t JOIN connections c ON c.id=t.connection_id ORDER BY t.updated_at DESC""").fetchall()
            first = {r["task_id"]:r["content"] for r in db.execute("SELECT task_id,content FROM messages ORDER BY created_at DESC")}
        names = {p["id"]:p["name"] for p in self.projects()}
        archived = self.history.tasks()
        from task_labels import labels
        source_labels = labels(self)
        return [{**dict(r), **source_labels.get(r['id'], {}), **archived.get(r["id"], {}), "title": ("协作 · "+r["collaborator_name"]) if r["collaborator_name"] else first.get(r["id"], ""), "project_name": names.get(r["project_id"], r["project_id"])} for r in rows]

    def task(self, task_id, connection_id=None, include_source=False):
        with self.db() as db:
            if connection_id:
                row = db.execute("SELECT t.*,c.source,c.project_id FROM tasks t JOIN connections c ON c.id=t.connection_id WHERE t.id=? AND t.connection_id=?", (task_id, connection_id)).fetchone()
            else:
                row = db.execute("SELECT t.*,c.source,c.project_id FROM tasks t JOIN connections c ON c.id=t.connection_id WHERE t.id=?", (task_id,)).fetchone()
            messages = [dict(r) for r in db.execute("SELECT id,content,delivery,created_at,turn_id FROM messages WHERE task_id=? ORDER BY created_at", (task_id,))]
            approval = db.execute("SELECT id,method,detail,state FROM approvals WHERE task_id=? ORDER BY created_at DESC LIMIT 1", (task_id,)).fetchone()
            parent = db.execute('SELECT parent_task,target_name FROM assistant_calls WHERE child_task=?',(task_id,)).fetchone()
            children = [dict(r) for r in db.execute('SELECT c.child_task AS id,c.target_name AS name,t.status,t.error_code FROM assistant_calls c JOIN tasks t ON t.id=c.child_task WHERE c.parent_task=? ORDER BY c.created_at',(task_id,))]
        if not row:
            raise BridgeError(404, "task_not_found", "任务不存在")
        obj = {**dict(row), **self.history.tasks().get(task_id, {})}
        obj["messages"] = messages
        obj['collaboration']={'parent_task_id':parent['parent_task'],'name':parent['target_name']} if parent else None
        obj['children']=children
        obj["approval"] = dict(approval) if approval and approval["state"] == "pending" else None
        obj["title"] = ("协作 · "+parent["target_name"]) if parent else (messages[0]["content"] if messages else "")
        obj["project_name"] = next((p["name"] for p in self.projects() if p["id"] == obj["project_id"]), obj["project_id"])
        if include_source:
            from task_labels import labels
            obj.update(labels(self).get(task_id, {}))
        return obj

    def add_approval(self, thread_id, method, detail):
        with self.db() as db:
            task = db.execute("SELECT id FROM tasks WHERE thread_id=? ORDER BY created_at DESC LIMIT 1", (thread_id,)).fetchone()
            if not task:
                return None
            approval_id = "approval_" + uuid.uuid4().hex[:20]
            t = now()
            db.execute("INSERT INTO approvals VALUES (?,?,?,?,'pending',?,?)",
                       (approval_id, task["id"], method, detail[:2000], t, t))
            db.execute("UPDATE tasks SET status='需要你处理',result=?,error_code='approval_required',updated_at=? WHERE id=?",
                       ("Codex 正在等待你确认操作。" + (" " + detail[:500] if detail else ""), t, task["id"]))
        return approval_id

    def approval(self, approval_id):
        with self.db() as db:
            row = db.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
        if not row:
            raise BridgeError(404, "approval_not_found", "待处理操作不存在")
        return dict(row)

    def resolve_approval(self, approval_id):
        with self.db() as db:
            if db.execute("UPDATE approvals SET state='resolved',updated_at=? WHERE id=? AND state='pending'", (now(), approval_id)).rowcount == 0:
                raise BridgeError(409, "approval_unavailable", "待处理操作已失效")

    def set_task(self, task_id, status, result=None, error_code=None):
        if status not in STATUSES:
            raise BridgeError(400, "invalid_status", "任务状态无效")
        with self.db() as db:
            if db.execute("UPDATE tasks SET status=?,result=COALESCE(?,result),error_code=?,updated_at=? WHERE id=?",
                          (status, result, error_code, now(), task_id)).rowcount == 0:
                raise BridgeError(404, "task_not_found", "任务不存在")
        return self.task(task_id)


class Engine:
    def __init__(self, store, transport=None, interval=2, max_active=MAX_ACTIVE_TASKS, history_inbox_path=None, claude_transport=None,
                 gemini_transport=None):
        if max_active < 1:
            raise ValueError("max_active must be positive")
        self.store = store
        self.transport = transport or LocalCodexTransport()
        self.claude_transport = claude_transport
        self.claude_lock = threading.Lock()
        self.gemini_transport = gemini_transport
        # Local patch: callables (connection_id, skill_names) that bind used skills to the
        # assistant owning that connection (Feishu configs, WeChat and platform accounts).
        self.skill_binders = []
        self.interval = interval
        self.max_active = max_active
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.approval_lock = threading.Lock()
        self.pending_approvals = {}
        self.worker = None
        self.history = LegacyHistory(history_inbox_path) if history_inbox_path else store.history
        self.archived_tasks = {}
        self.recovery_cursor = 0
        self.collaboration = None
        if hasattr(self.transport, "client"):
            self.transport.client.on_server_request = self._on_server_request

    def _transport_for(self, backend):
        if backend == 'gemini':
            with self.claude_lock:
                if self.gemini_transport is None:
                    from gemini_runtime import GeminiTransport
                    self.gemini_transport = GeminiTransport(Path(self.store.db_path).parent)
                return self.gemini_transport
        if backend != 'claude':
            return self.transport
        with self.claude_lock:
            if self.claude_transport is None:
                from claude_runtime import ClaudeTransport
                self.claude_transport = ClaudeTransport(Path(self.store.db_path).parent)
            return self.claude_transport

    def _on_server_request(self, request):
        method = request.get("method")
        if method not in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            return False
        params = request.get("params") or {}
        detail = params.get("reason") or params.get("command") or "Codex 请求确认一个操作。"
        approval_id = self.store.add_approval(params.get("threadId"), method, str(detail))
        if not approval_id:
            return False
        with self.approval_lock:
            self.pending_approvals[approval_id] = request["id"]
        LOG.info("approval pending id=%s thread=%s", approval_id, params.get("threadId"))
        return True

    def resolve_approval(self, approval_id, decision):
        if decision not in ("accept", "decline"):
            raise BridgeError(400, "invalid_decision", "请选择允许或拒绝")
        approval = self.store.approval(approval_id)
        if approval["state"] != "pending":
            raise BridgeError(409, "approval_unavailable", "待处理操作已失效")
        with self.approval_lock:
            rpc_id = self.pending_approvals.get(approval_id)
            if rpc_id is None:
                raise BridgeError(409, "approval_unavailable", "Codex 已断开，请重新打开任务")
            try:
                self.transport.client._write({"id": rpc_id, "result": {"decision": decision}})
            except Exception as exc:
                raise BridgeError(503, "codex_unavailable", "Codex 暂时未连接") from exc
            self.pending_approvals.pop(approval_id, None)
        self.store.resolve_approval(approval_id)
        self.store.set_task(approval["task_id"], "执行中", "Codex 已收到你的决定。", None)
        return self.store.task(approval["task_id"])

    def start(self):
        self.worker = threading.Thread(target=self._loop, daemon=True)
        self.worker.start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception:
                LOG.exception("background sync failed")
            self.stop.wait(self.interval)

    def tick(self):
        if not self.lock.acquire(False):
            return
        try:
            self.archived_tasks = self.history.tasks()
            self._reconcile_uncertain()
            self._refresh()
            if self.collaboration:
                self.collaboration.resume_waiting_results()
            self._deliver_one()
        finally:
            self.lock.release()

    @staticmethod
    def _codex_desktop_open():
        if os.getenv("BRIDGE_REQUIRE_APP", "0") != "1" or sys.platform != "darwin":
            return True
        try:
            process_list = subprocess.check_output(["ps", "-axo", "command="], text=True, timeout=3)
            return any(line.strip().startswith((
                "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT",
                "/Applications/Codex.app/Contents/MacOS/Codex",
            )) for line in process_list.splitlines())
        except (OSError, subprocess.SubprocessError):
            return False

    def request_recovery(self, task_id):
        # The periodic reconciler does the I/O. The HTTP receiver must return
        # promptly, and must never turn a generic assent into approval/replay.
        task = self.store.task(task_id)
        return {"task_id": task_id, "status": task["status"],
                "recovery": "checking" if task.get("error_code") == "delivery_uncertain" else "not_required"}

    def _reconcile_uncertain(self):
        with self.store.db() as db:
            rows = db.execute("""SELECT m.*,t.thread_id,t.execution_backend,
                COALESCE(p.content,m.content) AS sent_content
                FROM messages m JOIN tasks t ON t.id=m.task_id
                LEFT JOIN delivery_payloads p ON p.message_id=m.id
                WHERE ((m.delivery='uncertain' AND t.error_code='delivery_uncertain' AND t.status='需要你处理')
                    OR (m.delivery='desktop_queued' AND t.error_code='codex_desktop_queued' AND t.status='等待 Codex'))
                AND t.thread_id IS NOT NULL
                ORDER BY m.created_at""").fetchall()
        if rows:
            index = self.recovery_cursor % len(rows)
            self.recovery_cursor = (index + 1) % len(rows)
            rows = [rows[index]]
        for row in rows:
            if row['task_id'] in self.archived_tasks:
                continue
            try:
                thread = self._transport_for(row['execution_backend']).read(row['thread_id'])
            except Exception:
                continue
            turns = thread.get('turns') or []
            if row['turn_id']:
                turns = [t for t in turns if t.get('id') == row['turn_id']]
            else:
                client_id = str(uuid.uuid5(uuid.NAMESPACE_URL,row['id']))
                turns = [t for t in turns if any(i.get('type') == 'userMessage' and i.get('clientId') == client_id
                                                for i in t.get('items',[]))]
            matches = [t for t in turns if Bridge._message_seen({'turns':[t]},row['sent_content'])]
            if len(matches) != 1:
                # Missing/ambiguous history is not proof of non-delivery.
                # No resend here: the original turn may already have side effects.
                if row['delivery'] == 'uncertain':
                    queued_receipt = getattr(self._transport_for(row['execution_backend']),'queued_receipt',None)
                    if queued_receipt:
                        try:
                            queued = queued_receipt(row['thread_id'],row['id'])
                            if queued and queued.get('input') == [{'type':'text','text':row['sent_content']}]:
                                with self.store.db() as db:
                                    db.execute("UPDATE messages SET delivery='desktop_queued',updated_at=? WHERE id=? AND delivery='uncertain'",(now(),row['id']))
                                    db.execute("UPDATE tasks SET status='等待 Codex',error_code='codex_desktop_queued',result='消息已进入桌面会话队列，等待原会话接续。',updated_at=? WHERE id=? AND error_code='delivery_uncertain'",(now(),row['task_id']))
                        except Exception:pass
                continue
            turn_id = matches[0].get('id') or row['turn_id']
            if not turn_id:
                continue
            with self.store.db() as db:
                current = db.execute('SELECT status,error_code FROM tasks WHERE id=?',(row['task_id'],)).fetchone()
                if not current or tuple(current) not in (('需要你处理','delivery_uncertain'),('等待 Codex','codex_desktop_queued')):
                    continue
                db.execute("UPDATE messages SET delivery='delivered',turn_id=?,updated_at=? WHERE id=? AND delivery IN ('uncertain','desktop_queued')",
                           (turn_id,now(),row['id']))
                approval = db.execute("SELECT 1 FROM approvals WHERE task_id=? AND state='pending'",(row['task_id'],)).fetchone()
                db.execute('UPDATE tasks SET status=?,error_code=?,result=NULL,updated_at=? WHERE id=?',
                           ('需要你处理' if approval else '执行中','approval_required' if approval else None,now(),row['task_id']))
            LOG.info('delivery reconciled task=%s turn=%s',row['task_id'],turn_id)

    def _refresh(self):
        with self.store.db() as db:
            rows = db.execute("""SELECT id,thread_id,status,execution_backend FROM tasks WHERE thread_id IS NOT NULL
                AND error_code IS NOT 'workflow_blocked' AND error_code IS NOT 'delivery_uncertain' AND
                (status IN ('执行中','需要你处理') OR
                 (status='等待 Codex' AND EXISTS (SELECT 1 FROM messages WHERE task_id=tasks.id AND delivery='superseded')
                  AND NOT EXISTS (SELECT 1 FROM messages WHERE task_id=tasks.id AND delivery IN ('queued','sending','uncertain'))))""").fetchall()
        for row in rows:
            if row["id"] in self.archived_tasks:
                continue
            try:
                thread = self._transport_for(row["execution_backend"]).read(row["thread_id"])
            except Exception:
                continue
            turns = thread.get("turns") or []
            if not turns:
                continue
            with self.store.db() as db:
                expected = db.execute("""SELECT turn_id FROM messages WHERE task_id=?
                    AND delivery='delivered' ORDER BY created_at DESC LIMIT 1""", (row['id'],)).fetchone()
            last = turns[-1]
            if expected and expected['turn_id']:
                matching = [t for t in turns if t.get('id') == expected['turn_id']]
                if matching:
                    last = matching[0]
                elif last.get('id'):
                    continue
            state = last.get("status")
            if (state == 'interrupted' and row['execution_backend'] not in RESUMABLE_BACKENDS
                    and self._auto_continue(row['id'])):
                continue
            if state == 'interrupted' and (thread.get('status') or {}).get('type') == 'notLoaded':
                # Another app-server owns the live thread. Its partial persisted
                # history is not authoritative evidence of an interruption.
                continue
            items = last.get("items") or []
            final = next((x.get("text") for x in reversed(items) if x.get("type") == "agentMessage"
                          and x.get('phase') != 'commentary' and x.get("text")), None)
            if state in ("completed", "failed"):
                self._bind_used_skills(row, last)
            if state == "completed":
                if self.collaboration and self.collaboration.topics.pause_for_question(row['id']):
                    continue
                if self.collaboration and not self.collaboration.all_collected(row['id']):
                    if (not self.collaboration.pause_for_authorization(row['id'])
                            and not self.collaboration.pause_for_results(row['id'])):
                        self.store.set_task(row['id'],'失败','主助手提前结束，尚未收齐协作结果，请查看子任务状态。','collaboration_incomplete')
                else:self.store.set_task(row["id"], "已完成", final)
            elif state == "failed":
                error = str(last.get("error") or "Codex 执行失败")
                if row['execution_backend'] == 'codex' and self._codex_infra_requeue(row['id'], error):
                    continue
                if row['execution_backend'] == 'gemini' and self._gemini_quota_requeue(row['id'], error):
                    continue
                self.store.set_task(row["id"], "失败", error, "codex_failed")
            elif state == "interrupted":
                self.store.set_task(row["id"], "已停止")
            elif state in ("inProgress", "in_progress") and row["status"] != "需要你处理":
                self.store.set_task(row["id"], "执行中")
        with self.store.db() as db:
            active = any(r[0] not in self.archived_tasks for r in db.execute("SELECT id FROM tasks WHERE status IN ('执行中','需要你处理')"))
        if not active:
            for transport in (self.transport, self.claude_transport, self.gemini_transport):
                release = getattr(transport, "release_idle", None)
                if release:
                    release()

    def codex_infra_hold(self):
        """Active Codex service hold as a dict, or None."""
        with self.store.db() as db:
            row = db.execute('SELECT value FROM settings WHERE key=?', (CODEX_INFRA_HOLD_KEY,)).fetchone()
        try:
            hold = json.loads(row[0]) if row else None
        except ValueError:
            return None
        if not isinstance(hold, dict) or float(hold.get('until') or 0) <= now():
            return None
        return hold

    def _bind_used_skills(self, row, turn):
        """Local patch: bind every skill a finished turn used to the assistant that ran it."""
        if not self.skill_binders:
            return
        try:
            from assistant_skills import bindable, refs_from_tool
            transport = self._transport_for(row['execution_backend'])
            if hasattr(transport, 'skill_refs'):
                if not turn.get('id'):
                    return
                refs = transport.skill_refs(row['thread_id'], turn['id'])
                cwd = transport.thread_cwd(row['thread_id'])
            else:  # Codex: SKILL.md reads show up as shell commands in the turn items
                refs = [ref for item in turn.get('items') or [] if item.get('type') == 'commandExecution'
                        for ref in refs_from_tool('shell', item.get('command'))]
                cwd = None
            if not refs:
                return
            with self.store.db() as db:
                task = db.execute('SELECT t.connection_id,c.project_id FROM tasks t JOIN connections c '
                                  'ON c.id=t.connection_id WHERE t.id=?', (row['id'],)).fetchone()
            if not task:
                return
            if cwd is None:
                try:
                    cwd = self.store.project(task['project_id'])['path']
                except Exception:
                    cwd = None
            names = bindable(Path(self.store.db_path).parent, refs, cwd)
            if not names:
                return
            changed = sum(binder(task['connection_id'], names) or 0 for binder in self.skill_binders)
            if changed:
                LOG.info('skills auto-bound task=%s skills=%s assistants=%s', row['id'], names, changed)
        except Exception:
            LOG.exception('skill auto-binding failed task=%s', row['id'])

    def _codex_infra_requeue(self, task_id, error):
        """Re-queue a Codex task whose turn failed for service reasons and pause Codex deliveries."""
        found = codex_infra_failure(error)
        if not found:
            return False
        label, until = found
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute('SELECT connection_id,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not task or task['status'] not in ('执行中', '需要你处理'):
                return False
            used = db.execute('SELECT COUNT(*) FROM messages WHERE task_id=? AND content=?',
                              (task_id, CODEX_INFRA_NOTE)).fetchone()[0]
            if used >= CODEX_INFRA_MAX_RETRIES:
                return False
            t = now()
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,'queued',NULL,?,?)",
                       ('msg_' + uuid.uuid4().hex[:20], task_id, task['connection_id'],
                        'infra-retry-' + uuid.uuid4().hex, digest(CODEX_INFRA_NOTE + task_id + str(used)),
                        CODEX_INFRA_NOTE, t, t))
            db.execute("UPDATE tasks SET status='等待 Codex',result=?,error_code='codex_infra_hold',updated_at=? WHERE id=?",
                       (f'Codex 暂时不可用（{label}），恢复后自动重试。', t, task_id))
            row = db.execute('SELECT value FROM settings WHERE key=?', (CODEX_INFRA_HOLD_KEY,)).fetchone()
            try:
                previous = json.loads(row[0]) if row else {}
            except ValueError:
                previous = {}
            if not isinstance(previous, dict) or float(previous.get('until') or 0) < until:
                previous = {'until': until, 'reason': label, 'error': error[:300], 'task_id': task_id, 'since': t}
            db.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (CODEX_INFRA_HOLD_KEY, json.dumps(previous, ensure_ascii=False)))
        LOG.warning('codex infra failure (%s); task=%s re-queued attempt=%s; Codex deliveries held until %s',
                    label, task_id, used + 1, time.strftime('%m-%d %H:%M', time.localtime(previous['until'])))
        return True

    def _setting(self, db, key):
        row = db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        try:
            return json.loads(row[0]) if row else None
        except ValueError:
            return None

    def _gemini_quota_requeue(self, task_id, error):
        """Re-queue a Gemini task that ran out of quota and pause Gemini deliveries until reset."""
        until = gemini_quota_failure(error)
        if not until:
            return False
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute('SELECT connection_id,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not task or task['status'] not in ('执行中', '需要你处理'):
                return False
            used = db.execute('SELECT COUNT(*) FROM messages WHERE task_id=? AND content=?',
                              (task_id, GEMINI_QUOTA_NOTE)).fetchone()[0]
            if used >= CODEX_INFRA_MAX_RETRIES:
                return False
            t = now()
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,'queued',NULL,?,?)",
                       ('msg_' + uuid.uuid4().hex[:20], task_id, task['connection_id'],
                        'infra-retry-' + uuid.uuid4().hex, digest(GEMINI_QUOTA_NOTE + task_id + str(used)),
                        GEMINI_QUOTA_NOTE, t, t))
            db.execute("UPDATE tasks SET status='等待 Codex',result=?,error_code='gemini_quota_hold',updated_at=? WHERE id=?",
                       ('Gemini 额度暂时用完，恢复后自动重试。', t, task_id))
            previous = self._setting(db, GEMINI_HOLD_KEY)
            if not isinstance(previous, dict) or float(previous.get('until') or 0) < until:
                previous = {'until': until, 'error': str(error)[:300], 'task_id': task_id, 'since': t}
            db.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (GEMINI_HOLD_KEY, json.dumps(previous, ensure_ascii=False)))
        LOG.warning('gemini quota reached; task=%s re-queued attempt=%s; Gemini deliveries held until %s',
                    task_id, used + 1, time.strftime('%m-%d %H:%M', time.localtime(previous['until'])))
        return True

    def gemini_usage(self):
        """Latest quota snapshot written by the gemini-usage poller, or None when missing/stale."""
        try:
            data = json.loads((Path(self.store.db_path).parent / GEMINI_USAGE_FILE).read_text())
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or now() - float(data.get('at') or 0) > 1200:
            return None
        return data

    @staticmethod
    def _gemini_glide_floor(cfg):
        """Optional even spreading: the weekly floor falls linearly from start_pct (at start_at)
        to end_pct (at end_at), so batch work cannot spend days of budget in one burst."""
        glide = cfg.get('weekly_glide')
        try:
            t0, t1 = float(glide['start_at']), float(glide['end_at'])
            p0, p1 = float(glide['start_pct']), float(glide['end_pct'])
        except (TypeError, KeyError, ValueError):
            return 0.0
        if t1 <= t0:
            return p1
        frac = min(max((now() - t0) / (t1 - t0), 0.0), 1.0)
        return p0 + (p1 - p0) * frac

    def _gemini_gate(self, db):
        """(held, pacing) for this delivery pass. held pauses all Gemini work; pacing describes
        whether a paced (batch) connection may start one more turn now."""
        hold = self._setting(db, GEMINI_HOLD_KEY)
        held = isinstance(hold, dict) and float(hold.get('until') or 0) > now()
        cfg = self._setting(db, GEMINI_PACING_KEY)
        if not isinstance(cfg, dict) or not cfg.get('enabled') or not isinstance(cfg.get('connections'), list):
            return held, None
        conns = {c for c in cfg['connections'] if isinstance(c, str)}
        reason = None
        usage = self.gemini_usage()
        if usage is None:
            reason = 'usage_unknown'
        elif float(usage.get('weekly') or 0) < max(float(cfg.get('min_weekly_pct', 50)), self._gemini_glide_floor(cfg)):
            reason = 'weekly_reserve'
        elif float(usage.get('five_hour') or 0) < float(cfg.get('min_5h_pct', 40)):
            reason = 'five_hour_reserve'
        if reason is None:
            marks = ','.join('?' * len(conns)) or "''"
            running = db.execute(f"SELECT COUNT(*) FROM tasks WHERE execution_backend='gemini' AND status IN ('执行中','需要你处理') "
                                 f"AND connection_id IN ({marks})", tuple(conns)).fetchone()[0]
            if running >= int(cfg.get('max_active', 1)):
                reason = 'busy'
            else:
                last = self._setting(db, GEMINI_PACING_LAST_KEY)
                if isinstance(last, (int, float)) and now() - last < float(cfg.get('min_interval_sec', 300)):
                    reason = 'interval'
        if reason != getattr(self, '_gemini_pace_reason', None):
            LOG.info('gemini pacing for batch assistants: %s', reason or 'open')
            self._gemini_pace_reason = reason
        return held, {'connections': conns, 'open': reason is None, 'reason': reason}

    def _auto_continue(self, task_id):
        """Local patch: a Codex turn cut off by a restart continues in the same thread
        instead of ending as 已停止. Limited to a few attempts per task."""
        from codex_http_bridge import codex_daemon_socket
        from claude_runtime import CONTINUE_NOTE, MAX_RESUMES
        if not codex_daemon_socket():
            return False
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            task = db.execute('SELECT connection_id,status FROM tasks WHERE id=?', (task_id,)).fetchone()
            if not task or task['status'] not in ('执行中', '需要你处理'):
                return False
            used = db.execute('SELECT COUNT(*) FROM messages WHERE task_id=? AND content=?',
                              (task_id, CONTINUE_NOTE)).fetchone()[0]
            if used >= MAX_RESUMES:
                return False
            t = now()
            db.execute("INSERT INTO messages VALUES (?,?,?,?,?,?,'queued',NULL,?,?)",
                       ('msg_' + uuid.uuid4().hex[:20], task_id, task['connection_id'],
                        'auto-continue-' + uuid.uuid4().hex, digest(CONTINUE_NOTE + task_id + str(used)),
                        CONTINUE_NOTE, t, t))
            db.execute("UPDATE tasks SET status='等待 Codex',result=NULL,error_code=NULL,updated_at=? WHERE id=?",
                       (t, task_id))
        LOG.info('codex task continuing after interruption task=%s attempt=%s', task_id, used + 1)
        return True

    @staticmethod
    def _active_rows(db):
        # An unresolved delivery receipt is not a running turn. Preserve
        # the record; actual Codex approvals still reserve their slot.
        return db.execute("""SELECT id, COALESCE(execution_backend,'codex') AS backend, private,
            COALESCE((SELECT depth FROM assistant_calls a WHERE a.child_task=tasks.id),0) AS depth
            FROM tasks WHERE status IN ('执行中','需要你处理')
            AND NOT (status='需要你处理' AND COALESCE(error_code,'') IN ('delivery_uncertain','assistant_authorization_required','group_question_pending')
                AND NOT EXISTS (SELECT 1 FROM approvals WHERE task_id=tasks.id AND state='pending'))""").fetchall()

    def _limits(self, db):
        limits={b:self.max_active for b in BACKENDS}
        row=db.execute("SELECT value FROM settings WHERE key='concurrency_limits'").fetchone()
        try:saved=json.loads(row[0]) if row else {}
        except ValueError:saved={}
        for b in BACKENDS:
            value=saved.get(b) if isinstance(saved,dict) else None
            if isinstance(value,int) and not isinstance(value,bool) and 1<=value<=MAX_CONCURRENCY:limits[b]=value
        return limits

    def concurrency(self):
        with self.store.db() as db:
            limits=self._limits(db)
            active={b:0 for b in BACKENDS}
            for r in self._active_rows(db):
                if r['id'] not in self.archived_tasks and not r['depth'] and not r['private']:
                    b=r['backend'] if r['backend'] in BACKENDS else 'codex'
                    active[b]+=1
        return {'backends':[{'id':b,'name':BACKEND_NAMES[b],'limit':limits[b],'active':active[b]} for b in BACKENDS],
                'max':MAX_CONCURRENCY,'default':self.max_active,'child_tasks_unlimited':True}

    def set_concurrency(self, data):
        if not isinstance(data,dict) or not isinstance(data.get('limits'),dict) or set(data)!={'limits'}:
            raise BridgeError(400,'invalid_request','无效字段')
        incoming=data['limits']
        if set(incoming)-set(BACKENDS):
            raise BridgeError(400,'invalid_backend','执行工具无效')
        for value in incoming.values():
            if not isinstance(value,int) or isinstance(value,bool) or not 1<=value<=MAX_CONCURRENCY:
                raise BridgeError(400,'invalid_limit',f'并发数需为 1 到 {MAX_CONCURRENCY} 之间的整数')
        with self.store.db() as db:
            limits=self._limits(db);limits.update(incoming)
            db.execute("INSERT INTO settings(key,value) VALUES ('concurrency_limits',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",(json.dumps(limits),))
        LOG.info('concurrency limits updated %s',limits)
        return self.concurrency()

    def _deliver_one(self):
        with self.store.db() as db:
            if self.store.follow_connection_backends(db):
                LOG.info('queued tasks moved to their assistant\'s current execution tool')
            # An unresolved delivery receipt is not a running turn. Preserve
            # the record; actual Codex approvals still reserve their slot.
            active_rows=self._active_rows(db)
            active_by_backend={}
            for r in active_rows:
                if r['id'] in self.archived_tasks:
                    continue
                backend=r['backend'] if r['backend'] in BACKENDS else 'codex'
                if not r['depth'] and not r['private']:
                    active_by_backend[backend]=active_by_backend.get(backend,0)+1
            limits=self._limits(db)
            gemini_held, gemini_pacing = self._gemini_gate(db)
            rows = db.execute("""SELECT m.*,t.thread_id,t.status AS task_status,t.execution_backend,t.private,c.project_id,
                c.model AS run_model,c.reasoning_effort AS run_effort,
                COALESCE((SELECT depth FROM assistant_calls a WHERE a.child_task=t.id),0) AS depth
                FROM messages m JOIN tasks t ON t.id=m.task_id JOIN connections c ON c.id=t.connection_id
                WHERE m.delivery='queued' AND t.error_code IS NOT 'collaboration_waiting' AND (c.status!='已停用' OR EXISTS(SELECT 1 FROM assistant_calls a WHERE a.child_task=t.id))
                AND NOT EXISTS (SELECT 1 FROM messages older WHERE older.task_id=m.task_id AND older.created_at<m.created_at
                    AND older.delivery IN ('queued','sending','uncertain')
                    AND NOT (older.delivery='queued' AND EXISTS (SELECT 1 FROM assistant_resume_messages resume
                        WHERE resume.message_id=m.id AND resume.resume_key GLOB 'collaboration-*')))
                ORDER BY EXISTS(SELECT 1 FROM assistant_resume_messages r WHERE r.message_id=m.id) DESC,
                    (m.request_id GLOB 'infra-retry-*') DESC,m.created_at""").fetchall()
        codex_held = None
        for row in rows:
            if row['task_id'] in self.archived_tasks:
                continue
            if row['execution_backend'] == 'codex' and not self._codex_desktop_open():
                continue
            if row['execution_backend'] == 'codex':
                if codex_held is None:
                    codex_held = bool(self.codex_infra_hold())
                if codex_held:
                    continue
            paced = False
            if row['execution_backend'] == 'gemini':
                if gemini_held:
                    continue
                if gemini_pacing and row['connection_id'] in gemini_pacing['connections']:
                    if not gemini_pacing['open']:
                        continue
                    paced = True
            if self.collaboration and not self.collaboration.may_deliver(dict(row)):continue
            backend=row['execution_backend'] if row['execution_backend'] in BACKENDS else 'codex'
            if not row['depth'] and not row['private']:
                if active_by_backend.get(backend,0)>=limits[backend]:continue
            if self._deliver_message(dict(row)):
                if paced:
                    with self.store.db() as db:
                        db.execute("INSERT INTO settings(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   (GEMINI_PACING_LAST_KEY, json.dumps(now())))
                return

    def _deliver_message(self, msg):
        if msg["thread_id"] and msg["task_status"] in ("执行中", "需要你处理"):
            return False
        transport = self._transport_for(msg.get("execution_backend", "codex"))
        try:
            project = self.store.project(msg["project_id"])
            cwd = str(Path(project["path"]).resolve(strict=True))
        except BridgeError as exc:
            if exc.code != "project_unavailable":
                self._delivery_error(msg, exc.code, str(exc), uncertain=False)
                return True
            self._wait_for_project(msg, exc)
            return False
        except OSError as exc:
            self._wait_for_project(msg, exc)
            return False
        if msg["thread_id"]:
            try:
                thread = transport.read(msg["thread_id"])
                turns = thread.get("turns") or []
                if turns and turns[-1].get("status") in ("inProgress", "in_progress"):
                    if (thread.get('status') or {}).get('type') == 'notLoaded' and self._enqueue_desktop(msg,transport):
                        return True
                    return False
                resume = getattr(transport, "resume_thread", None)
                if resume:
                    resume(msg["thread_id"])
            except Exception as exc:
                code = 'codex_thread_owned' if 'active writer' in str(exc) else 'codex_resume_unavailable'
                if code == 'codex_thread_owned' and self._enqueue_desktop(msg,transport):
                    return True
                detail = ('原 Codex 任务正由桌面端持有，Bridge 暂时无法续接；请由当前 Codex 任务接续队列。'
                          if code == 'codex_thread_owned' else '暂时无法恢复原 Codex 任务，Bridge 正在重试。')
                with self.store.db() as db:
                    old = db.execute('SELECT error_code FROM tasks WHERE id=?', (msg['task_id'],)).fetchone()
                    if old and old['error_code'] != code:
                        db.execute("UPDATE tasks SET result=?,error_code=?,updated_at=? WHERE id=?", (detail, code, now(), msg['task_id']))
                        LOG.warning('resume deferred task=%s code=%s reason=%s', msg['task_id'], code, type(exc).__name__)
                return False
        try:
            with self.store.db() as db:
                claimed = db.execute("UPDATE messages SET delivery='sending',updated_at=? WHERE id=? AND delivery='queued'", (now(), msg["id"])).rowcount
                if not claimed:
                    return False
            thread_id = msg["thread_id"]
            if not thread_id:
                thread_id = transport.start_thread(cwd)
                with self.store.db() as db:
                    db.execute("UPDATE tasks SET thread_id=?,updated_at=? WHERE id=?", (thread_id, now(), msg["task_id"]))
            content=self._saved_payload(msg)
            def accepted(turn_id):
                with self.store.db() as db:
                    db.execute("UPDATE messages SET turn_id=?,updated_at=? WHERE id=? AND delivery='sending'",
                               (turn_id,now(),msg['id']))
            # Local patch: the assistant's model / effort, passed only when set so the tool's
            # own default stays in charge otherwise.
            run = {k: v for k, v in (('model', msg.get('run_model')), ('effort', msg.get('run_effort'))) if v}
            if run.get('effort') and msg.get('execution_backend') == 'gemini':
                run.pop('effort')
            if run:
                import model_choices
                try:
                    note = model_choices.supervisor_note(
                        msg.get('execution_backend'), run, getattr(self.transport, 'client', None), CODEX_REASONING_EFFORT)
                    if note and not content.endswith(note):
                        # Stored with the payload: delivery recovery matches the exact sent text.
                        content += note
                        with self.store.db() as db:
                            db.execute('UPDATE delivery_payloads SET content=? WHERE message_id=?', (content, msg['id']))
                except Exception:
                    LOG.warning('supervisor model note skipped task=%s', msg['task_id'], exc_info=True)
            send_with_receipt = getattr(transport,'send_with_receipt',None)
            turn_id = (send_with_receipt(thread_id,content,msg['id'],accepted,**run) if send_with_receipt
                       else transport.send(thread_id,content,**run))
            with self.store.db() as db:
                db.execute("UPDATE messages SET delivery='delivered',turn_id=?,updated_at=? WHERE id=?", (turn_id, now(), msg["id"]))
                db.execute("""UPDATE tasks SET
                    status=CASE WHEN EXISTS (SELECT 1 FROM approvals WHERE task_id=? AND state='pending')
                        THEN '需要你处理' ELSE '执行中' END,
                    error_code=CASE WHEN EXISTS (SELECT 1 FROM approvals WHERE task_id=? AND state='pending')
                        THEN 'approval_required' ELSE NULL END,
                    result=NULL,
                    updated_at=? WHERE id=?""", (msg["task_id"], msg["task_id"], now(), msg["task_id"]))
                db.execute("UPDATE connections SET status='可用',updated_at=? WHERE id=? AND status='待验证'", (now(), msg["connection_id"]))
            LOG.info("delivered task=%s thread=%s", msg["task_id"], thread_id)
        except BridgeError as exc:
            self._delivery_error(msg, exc.code, str(exc), uncertain=exc.code in ("codex_timeout", "delivery_uncertain"))
        except RpcError as exc:
            self._delivery_error(msg, "codex_rejected", str(exc), uncertain=bool(msg["thread_id"]))
        except Exception as exc:
            LOG.exception("delivery exception task=%s", msg["task_id"])
            self._delivery_error(msg, "delivery_uncertain", str(exc), uncertain=True)
        return True

    def _with_original_request(self, msg):
        """Local patch 2026-12-06: a system retry/continue note only makes sense inside the
        original conversation. When the task starts a fresh conversation (its assistant moved
        to another execution tool), append the task's original request so it can be redone."""
        if msg.get('thread_id') or not str(msg.get('request_id') or '').startswith(('infra-retry-', 'auto-continue-')):
            return msg
        with self.store.db() as db:
            first = db.execute("""SELECT content FROM messages WHERE task_id=? AND delivery='delivered'
                AND request_id NOT GLOB 'infra-retry-*' AND request_id NOT GLOB 'auto-continue-*'
                AND request_id NOT GLOB 'recover-*' ORDER BY created_at LIMIT 1""", (msg['task_id'],)).fetchone()
        if not first:
            return msg
        LOG.info('retry note carries original request on new conversation task=%s', msg['task_id'])
        return {**msg, 'content': msg['content'] + '\n\n（系统说明：本任务已换到新的执行工具，原会话无法接续，'
                '下面是原任务消息。请先核对此前是否已经写入、发送或创建过内容，避免重复，再完成原任务。）'
                '\n\n【原任务消息】\n' + first['content']}

    def _saved_payload(self,msg):
        with self.store.db() as db:
            row=db.execute('SELECT content FROM delivery_payloads WHERE message_id=?',(msg['id'],)).fetchone()
        if row:return row[0]
        msg=self._with_original_request(msg)
        content=self.collaboration.prepare(msg) if self.collaboration else msg['content']
        with self.store.db() as db:
            db.execute('INSERT OR IGNORE INTO delivery_payloads VALUES (?,?)',(msg['id'],content))
            return db.execute('SELECT content FROM delivery_payloads WHERE message_id=?',(msg['id'],)).fetchone()[0]

    def _enqueue_desktop(self,msg,transport):
        enqueue=getattr(transport,'enqueue_desktop',None)
        if not enqueue:return False
        with self.store.db() as db:
            after=db.execute("SELECT value FROM settings WHERE key='desktop_queue_after'").fetchone()
            allow=db.execute("SELECT value FROM settings WHERE key='desktop_queue_recovery_messages'").fetchone()
            permitted=msg['created_at'] >= float(after[0]) if after else False
            if not permitted and msg['id'] not in (json.loads(allow[0]) if allow else []):return False
            if not db.execute("UPDATE messages SET delivery='sending',updated_at=? WHERE id=? AND delivery='queued'",(now(),msg['id'])).rowcount:return False
        try:
            content=self._saved_payload(msg)
            enqueue(msg['thread_id'],content,msg['id'])
            with self.store.db() as db:
                db.execute("UPDATE messages SET delivery='desktop_queued',updated_at=? WHERE id=? AND delivery='sending'",(now(),msg['id']))
                db.execute("UPDATE tasks SET status='等待 Codex',error_code='codex_desktop_queued',result='消息已进入桌面会话队列，等待原会话接续。',updated_at=? WHERE id=?",(now(),msg['task_id']))
        except Exception:
            self._delivery_error(msg,'delivery_uncertain','Desktop queue acknowledgement is unverified',True)
        return True

    def _wait_for_project(self, msg, exc):
        message = "项目暂时无法访问，Bridge 正在重试；如果目录已移动，请在连接设置中重新选择项目。"
        with self.store.db() as db:
            task = db.execute("SELECT status,result,error_code FROM tasks WHERE id=?", (msg["task_id"],)).fetchone()
            if task and (task["status"], task["result"], task["error_code"]) != ("等待 Codex", message, "project_unavailable"):
                db.execute("UPDATE tasks SET status='等待 Codex',result=?,error_code='project_unavailable',updated_at=? WHERE id=?",
                           (message, now(), msg["task_id"]))
                cause = exc.__cause__ if exc.__cause__ else exc
                LOG.warning("project unavailable; delivery deferred task=%s project=%s error=%s",
                            msg["task_id"], msg["project_id"], cause)

    def _delivery_error(self, msg, code, detail, uncertain):
        LOG.warning("delivery failed task=%s code=%s", msg["task_id"], code)
        with self.store.db() as db:
            db.execute("UPDATE messages SET delivery=?,updated_at=? WHERE id=?", ("uncertain" if uncertain else "failed", now(), msg["id"]))
        if code == "project_unavailable":
            self.store.set_task(msg["task_id"], "失败", "项目位置发生变化，请重新选择项目。", code)
        elif uncertain:
            self.store.set_task(msg["task_id"], "需要你处理", "消息交接尚未核实，系统正在检查原任务；无需重复确认，也不会重复执行。", "delivery_uncertain")
        else:
            self.store.set_task(msg["task_id"], "失败", detail, code)

    def stop_task(self, task_id, _seen=None):
        """Stop a task from the panel: cancel queued sends, interrupt the live
        turn on its backend, stop delegated sub-tasks, then mark it 已停止."""
        _seen = _seen if _seen is not None else set()
        if task_id in _seen:
            return None
        _seen.add(task_id)
        if task_id in self.archived_tasks:
            raise BridgeError(409, "historical_task", "历史任务仅供查看")
        with self.store.db() as db:
            row = db.execute("SELECT id,status,thread_id,execution_backend FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise BridgeError(404, "task_not_found", "任务不存在")
            if row["status"] in ("已完成", "失败", "已停止"):
                raise BridgeError(409, "task_finished", "任务已经结束")
            db.execute("UPDATE messages SET delivery='failed',updated_at=? WHERE task_id=? AND delivery IN ('queued','desktop_queued')",
                       (now(), task_id))
            pending = [r["id"] for r in db.execute("SELECT id FROM approvals WHERE task_id=? AND state='pending'", (task_id,))]
            try:
                children = [r[0] for r in db.execute(
                    "SELECT child_task FROM assistant_calls a JOIN tasks t ON t.id=a.child_task "
                    "WHERE a.parent_task=? AND t.status NOT IN ('已完成','失败','已停止')", (task_id,))]
            except sqlite3.OperationalError:
                children = []
        for approval_id in pending:
            with self.approval_lock:
                rpc_id = self.pending_approvals.pop(approval_id, None)
                if rpc_id is not None:
                    try:
                        self.transport.client._write({"id": rpc_id, "result": {"decision": "decline"}})
                    except Exception:
                        pass
            self.store.resolve_approval(approval_id)
        interrupted = False
        if row["thread_id"]:
            transport = self._transport_for(row["execution_backend"])
            try:
                if row["execution_backend"] in RESUMABLE_BACKENDS:
                    interrupted = bool(transport.interrupt(row["thread_id"]))
                else:
                    turns = transport.read(row["thread_id"]).get("turns") or []
                    live = [t for t in turns if t.get("status") in ("inProgress", "in_progress") and t.get("id")]
                    if live:
                        transport.client.request("turn/interrupt", {"threadId": row["thread_id"], "turnId": live[-1]["id"]})
                        interrupted = True
            except Exception as exc:
                LOG.warning("stop task interrupt failed task=%s reason=%s", task_id, exc)
        for child in children:
            try:
                self.stop_task(child, _seen)
            except BridgeError:
                pass
        LOG.info("task stopped from panel task=%s interrupted=%s children=%s", task_id, interrupted, len(children))
        return self.store.set_task(task_id, "已停止", "已在面板手动停止。", "stopped_by_user")

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=2)
        self.transport.close()
        if self.claude_transport:
            self.claude_transport.close()
        if self.gemini_transport:
            self.gemini_transport.close()


def make_handler(store, engine, base_url, allowed_host=None,
                 feishu_settings_path=None, feishu_supervisor=None, feishu_inbox_path=None, weixin=None,
                 platforms=None):
    static = ROOT / "static"
    if feishu_settings_path and feishu_inbox_path:
        store.feishu_label_config = Path(feishu_settings_path)
        store.feishu_label_inbox = Path(feishu_inbox_path)
    group_settings = GroupSettings(feishu_settings_path, feishu_inbox_path, store, feishu_supervisor) if feishu_settings_path and feishu_inbox_path else None
    onboarding = AssistantOnboarding(group_settings) if group_settings else None
    manager = AssistantManager(onboarding) if onboarding else None
    collaboration = AssistantCollaboration(onboarding,base_url) if onboarding else None
    if collaboration and engine and allowed_host is None:engine.collaboration=collaboration
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            LOG.info("http %s", args[1] if len(args) > 1 else "?")

        def send_json(self, status, obj, headers=None):
            body = json.dumps(obj, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def read_json(self, limit=MAX_BODY):
            if self.headers.get("Content-Type", "").split(";", 1)[0] != "application/json":
                raise BridgeError(415, "unsupported_media_type", "需要 JSON 内容")
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                raise BridgeError(411, "length_required", "缺少请求长度")
            if not 0 < size <= limit:
                raise BridgeError(413, "body_too_large", "任务内容过长")
            try:
                return json.loads(self.rfile.read(size))
            except (ValueError, UnicodeDecodeError):
                raise BridgeError(400, "invalid_json", "JSON 内容无效")

        def serve_file(self, path, mime):
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def route(self):
            path = urlsplit(self.path).path
            try:
                allowed_hosts = ({allowed_host} if allowed_host else
                                 {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"})
                if self.headers.get("Host") not in allowed_hosts:
                    raise BridgeError(403, "host_forbidden", "来源无效")
                # Reject cross-origin browser writes, including on the LAN listener.
                if self.command in ("POST", "PATCH") and path.startswith("/api/"):
                    origin = self.headers.get("Origin")
                    if origin and origin != base_url:
                        raise BridgeError(403, "origin_forbidden", "来源无效")
                if self.command == "GET" and path in ("/", "/panel"):
                    return self.serve_file(static / "index.html", "text/html; charset=utf-8")
                if self.command == "GET" and path in ("/static/style.css", "/static/app.js", "/static/skills-picker.js", "/static/personal-memory.js", "/static/feishu-groups.js", "/static/assistants.js", "/static/weixin.js", "/static/platforms.js"):
                    mime = "text/css; charset=utf-8" if path.endswith("css") else "application/javascript; charset=utf-8"
                    return self.serve_file(static / path.split("/")[-1], mime)
                if path == "/healthz" and self.command == "GET":
                    return self.send_json(200, {"status": "ok"})
                if path == '/api/bridge-instance' and self.command == 'GET':
                    if allowed_host is not None or self.client_address[0] not in ('127.0.0.1','::1'):
                        raise BridgeError(403,'local_only','安装信息只能在本机查看')
                    from bridge_setup import VERSION
                    return self.send_json(200,{'product':'codex-bridge','version':VERSION,
                        'source_root':str(ROOT.resolve()),'state_dir':str(Path(store.db_path).resolve().parent),
                        'features':['signed-assistant-source-v1','group-recipient-v1','scheduled-group-handoff-v1','native-group-mention-v1','personal-preferences-v1','task-source-label-v1','collaboration-wait-resume-v1','collaboration-unlimited-child-tasks-v1','gemini-backend-v1']})
                if path == "/api/skills" and self.command == "GET":
                    if allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise BridgeError(403, "local_only", "技能只能在本机查看")
                    from assistant_skills import discover
                    return self.send_json(200, {"skills": discover(Path(store.db_path).parent)})
                if path == "/api/platforms" or path.startswith("/api/platforms/"):
                    if allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise BridgeError(403, "local_only", "平台设置只能在本机修改")
                    from platform_channel import handle_api
                    try:
                        handled = handle_api(platforms, self.command, path, self.read_json)
                    except ValueError as exc:
                        raise BridgeError(400, "invalid_platform_setting", str(exc)) from exc
                    except RuntimeError as exc:
                        raise BridgeError(502, "platform_unreachable", str(exc)) from exc
                    except OSError as exc:
                        raise BridgeError(502, "platform_unreachable", "无法连接平台服务：%s" % exc) from exc
                    if handled is None:
                        raise BridgeError(404, "not_found", "页面不存在")
                    status_code, payload, extra = handled
                    if extra:
                        return self.serve_file(extra["file"], extra["mime"])
                    return self.send_json(status_code, payload)
                if path.startswith("/api/weixin"):
                    if allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise BridgeError(403, "local_only", "微信设置只能在本机修改")
                    if weixin is None:
                        raise BridgeError(503, "weixin_unavailable", "微信接入未启用")
                    try:
                        if path == "/api/weixin" and self.command == "GET":
                            return self.send_json(200, weixin.status())
                        if path.startswith("/api/weixin/accounts/") and self.command == "PATCH":
                            return self.send_json(200, weixin.patch(path.rsplit("/", 1)[-1], self.read_json()))
                        if path.startswith("/api/weixin/accounts/") and path.endswith("/delete") and self.command == "POST":
                            return self.send_json(200, weixin.delete(path.split("/")[-2]))
                        if path == "/api/weixin/login" and self.command == "POST":
                            return self.send_json(200, weixin.start_login())
                        if path == "/api/weixin/login/verify" and self.command == "POST":
                            return self.send_json(200, weixin.submit_verify_code(self.read_json().get("code")))
                        if path == "/api/weixin/self-update" and self.command == "POST":
                            return self.send_json(200, weixin.self_update(self.read_json()))
                        if path == "/api/weixin/qr.png" and self.command == "GET":
                            if not weixin.qr_path.exists():
                                raise BridgeError(404, "qr_missing", "二维码不存在")
                            return self.serve_file(weixin.qr_path, "image/png")
                    except ValueError as exc:
                        raise BridgeError(400, "invalid_weixin_setting", str(exc)) from exc
                    except RuntimeError as exc:
                        raise BridgeError(502, "weixin_unreachable", str(exc)) from exc
                    except OSError as exc:
                        raise BridgeError(502, "weixin_unreachable", "无法连接微信服务：%s" % exc) from exc
                    raise BridgeError(404, "not_found", "页面不存在")
                if path.startswith("/api/feishu") and self.command in ("GET", "PATCH", "POST"):
                    if allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise BridgeError(403, "local_only", "飞书设置只能在本机修改")
                    if feishu_settings_path is None:
                        raise BridgeError(503, "feishu_unavailable", "飞书设置未启用")
                    if path == '/api/feishu/personal-preferences' and self.command == 'POST':
                        if not group_settings:raise BridgeError(503,'feishu_unavailable','飞书配置不可用')
                        from personal_preferences import manage as manage_preferences
                        return self.send_json(200,manage_preferences(group_settings,self.read_json()))
                    if path == '/api/feishu/apps/memories' and self.command == 'POST':
                        if not group_settings:raise BridgeError(503,'feishu_unavailable','飞书配置不可用')
                        from personal_memory import panel as memory_panel
                        return self.send_json(200,memory_panel(group_settings,self.read_json()))
                    if path == '/api/feishu/personal-memory' and self.command == 'POST':
                        if not group_settings:raise BridgeError(503,'feishu_unavailable','飞书配置不可用')
                        from personal_memory import manage as manage_memory
                        return self.send_json(200,manage_memory(group_settings,self.read_json()))
                    if path == '/api/feishu/assistant-self-update' and self.command == 'POST':
                        if not group_settings:raise BridgeError(503,'feishu_unavailable','飞书配置不可用')
                        from assistant_self_update import update as update_assistant_self
                        return self.send_json(200,update_assistant_self(group_settings,self.read_json()))
                    if path == '/api/feishu/assistant-schedules' and self.command == 'POST':
                        if not group_settings:raise BridgeError(503,'feishu_unavailable','飞书配置不可用')
                        from assistant_schedules import manage as manage_assistant_schedules
                        return self.send_json(200,manage_assistant_schedules(group_settings,self.read_json()))
                    if path=='/api/feishu/collaboration-policy' and self.command in ('GET','POST'):
                        if not collaboration:raise BridgeError(503,'feishu_unavailable','助手协作暂不可用')
                        return self.send_json(200,collaboration.policy() if self.command=='GET' else collaboration.configure_policy(self.read_json()))
                    if path=='/api/feishu/manager' and self.command=='POST':
                        if not onboarding:raise BridgeError(503,'feishu_unavailable','创建助手暂不可用')
                        if self.read_json()!={}:raise BridgeError(400,'invalid_request','请求内容无效')
                        return self.send_json(200,onboarding.bootstrap_manager())
                    if path=='/api/feishu/dispatcher' and self.command=='POST':
                        if not onboarding:raise BridgeError(503,'feishu_unavailable','创建助手暂不可用')
                        if self.read_json()!={}:raise BridgeError(400,'invalid_request','请求内容无效')
                        return self.send_json(200,onboarding.bootstrap_dispatcher())
                    if path.startswith('/api/feishu/collaboration/'):
                        if not collaboration:raise BridgeError(503,'feishu_unavailable','协作功能暂不可用')
                        ident=path.rsplit('/',1)[-1]
                        if self.command=='GET':return self.send_json(200,collaboration.settings(ident))
                        if self.command=='POST':return self.send_json(200,collaboration.configure(ident,self.read_json()))
                        raise BridgeError(405,'method_not_allowed','操作不支持')
                    if path == '/api/feishu/onboarding' or path.startswith('/api/feishu/onboarding/'):
                        if not onboarding: raise BridgeError(503,'feishu_unavailable','创建助手暂不可用')
                        if path.endswith('/qr') and self.command == 'GET':
                            ident = path.split('/')[-2]
                            job = onboarding.read(ident)
                            image = onboarding.directory(ident) / 'qr.png'
                            if job['phase'] != 'waiting_scan' or not image.exists():
                                raise BridgeError(404,'qr_not_ready','二维码正在准备或已经失效')
                            return self.serve_file(image, 'image/png')
                        data = self.read_json() if self.command == 'POST' else None
                        return self.send_json(200, onboarding.dispatch(path,self.command,data))
                    if path in ('/api/feishu/catalog','/api/feishu/accounts','/api/feishu/accounts/remove','/api/feishu/accounts/restore','/api/feishu/apps','/api/feishu/apps/backend','/api/feishu/apps/model','/api/feishu/skills','/api/feishu/apps/skills','/api/feishu/apps/enabled','/api/feishu/apps/remove','/api/feishu/apps/restore','/api/feishu/groups','/api/feishu/app-pairing','/api/feishu/group-defaults','/api/feishu/migration/export','/api/feishu/migration/import','/api/feishu/migration/stop','/api/feishu/assistant-template/export','/api/feishu/assistant-template/apply'):
                        if not group_settings: raise BridgeError(503,'feishu_unavailable','飞书配置不可用')
                        data = self.read_json() if self.command == 'POST' else None
                        return self.send_json(200, group_settings.dispatch(path,self.command,data))
                    if path == "/api/feishu" and self.command == "PATCH":
                        save_feishu_settings(feishu_settings_path, self.read_json(), store)
                    elif path == "/api/feishu/setup" and self.command == "POST":
                        data = self.read_json()
                        if not isinstance(data, dict) or set(data) - {"app_id", "app_secret", "project_id"}:
                            raise BridgeError(400, "invalid_request", "无效的飞书快速配置")
                        project_id = data.get("project_id")
                        store.project(project_id)
                        current = load_feishu_settings(feishu_settings_path)
                        app_id = data.get("app_id")
                        app_secret = data.get("app_secret") or (
                            current.get("app_secret") if app_id == current.get("app_id") else None)
                        checked = probe_feishu(app_id, app_secret)
                        old_cid = current.get("connection_id")
                        old_connection = store.connection(old_cid) if old_cid else None
                        connection_id = (old_cid if old_connection and old_connection["project_id"] == project_id
                                         else store.create_connection("飞书机器人", project_id)["id"])
                        changed_app = app_id != current.get("app_id")
                        save_feishu_settings(feishu_settings_path, {
                            "app_id": app_id, "app_secret": app_secret,
                            "connection_id": connection_id, "enabled": False,
                            **({"allowed_open_ids": [], "allowed_chat_ids": []} if changed_app else {}),
                        }, store, internal={
                            "bot_open_id": checked.get("bot_open_id", ""),
                            "bot_name": checked.get("bot_name", ""),
                            "bot_ready": checked["bot_ready"],
                            "pairing_code": "", "pairing_expires_at": 0,
                        })
                    elif path == "/api/feishu/check" and self.command == "POST":
                        config = load_feishu_settings(feishu_settings_path)
                        checked = probe_feishu(config.get("app_id"), config.get("app_secret"))
                        save_feishu_settings(feishu_settings_path, {}, store, internal={
                            "bot_open_id": checked.get("bot_open_id", ""),
                            "bot_name": checked.get("bot_name", ""),
                            "bot_ready": checked["bot_ready"],
                        })
                    elif path == "/api/feishu/pairing" and self.command == "POST":
                        data = self.read_json()
                        if not isinstance(data, dict) or set(data) != {"action"}:
                            raise BridgeError(400, "invalid_request", "无效的配对操作")
                        if data["action"] == "start":
                            start_pairing(feishu_settings_path, store)
                        elif data["action"] == "confirm":
                            config = load_feishu_settings(feishu_settings_path)
                            candidate = (Inbox(feishu_inbox_path).latest_pairing(config.get("pairing_code"))
                                         if feishu_inbox_path and Path(feishu_inbox_path).exists() else None)
                            if not candidate:
                                raise BridgeError(409, "pairing_not_received", "尚未收到配对消息")
                            complete_pairing(feishu_settings_path, store, candidate)
                        else:
                            raise BridgeError(400, "invalid_request", "无效的配对操作")
                    elif path != "/api/feishu" or self.command != "GET":
                        raise BridgeError(404, "not_found", "页面不存在")
                    config = load_feishu_settings(feishu_settings_path)
                    result = public_feishu_settings(config)
                    if (config.get("pairing_code") and feishu_inbox_path
                            and Path(feishu_inbox_path).exists()):
                        result["pairing_candidate"] = Inbox(feishu_inbox_path).latest_pairing(
                            config["pairing_code"])
                    result["runtime"] = feishu_supervisor.status() if feishu_supervisor else "未启动"
                    return self.send_json(200, result)
                if path == "/api/projects" and self.command == "GET":
                    return self.send_json(200, store.projects())
                if path == "/api/projects" and self.command == "POST":
                    if allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise BridgeError(403, "local_only", "工作文件夹只能在本机选择")
                    data = self.read_json()
                    if not isinstance(data, dict) or set(data) != {"path"}:
                        raise BridgeError(400, "invalid_request", "请选择一个工作文件夹")
                    return self.send_json(200, store.register_project_path(data["path"]))
                if path == "/api/projects/pick" and self.command == "POST":
                    if (allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1")
                            or self.headers.get("Origin") != base_url):
                        raise BridgeError(403, "local_only", "请在本机面板选择文件夹")
                    data = self.read_json()
                    if not isinstance(data, dict) or set(data) - {"project_id"}:
                        raise BridgeError(400, "invalid_request", "选择文件夹的请求无效")
                    if sys.platform != "darwin":
                        raise BridgeError(501, "folder_picker_unavailable", "当前系统无法打开文件夹选择窗口，请手动填写路径")
                    start = Path.home()
                    if data.get("project_id"):
                        try:
                            start = Path(store.project(data["project_id"])["path"])
                        except BridgeError:
                            pass
                    script = ["-e", 'tell application "System Events"', "-e", "activate",
                              "-e", ('set picked to choose folder with prompt "选择机器人或群的工作文件夹" '
                                     f'default location (POSIX file {json.dumps(str(start), ensure_ascii=False)})'),
                              "-e", "end tell", "-e", "POSIX path of picked"]
                    try:
                        picked = subprocess.run(["osascript", *script], capture_output=True, text=True, timeout=600)
                    except (OSError, subprocess.TimeoutExpired) as exc:
                        LOG.warning("Native folder picker failed: %s", exc)
                        raise BridgeError(503, "folder_picker_unavailable", "无法打开文件夹选择窗口，请手动填写路径") from exc
                    if picked.returncode != 0:
                        if "-128" in picked.stderr:
                            return self.send_json(200, {"cancelled": True})
                        LOG.warning("Native folder picker failed: %s", picked.stderr.strip()[:300])
                        raise BridgeError(503, "folder_picker_unavailable", "无法打开文件夹选择窗口，请手动填写路径")
                    project = store.register_project_path(picked.stdout.strip())
                    return self.send_json(200, {"project": project, "projects": store.projects()})
                if path.startswith("/api/projects/") and self.command == "PATCH":
                    data = self.read_json()
                    if not isinstance(data, dict) or set(data) != {"path"}:
                        raise BridgeError(400, "invalid_request", "无效字段")
                    return self.send_json(200, store.update_project_path(path.rsplit("/", 1)[-1], data["path"]))
                if path == "/api/connections" and self.command == "GET":
                    return self.send_json(200, store.connections())
                if path == "/api/connections/deleted" and self.command == "GET":
                    if allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1"):
                        raise BridgeError(403, "local_only", "已删除连接只能在本机查看")
                    return self.send_json(200, store.connections(deleted=True))
                if path == "/api/connections" and self.command == "POST":
                    data = self.read_json()
                    return self.send_json(201, store.create_connection(data.get("source"), data.get("project_id")))
                if path.startswith("/api/connections/"):
                    parts = path.split('/')
                    if self.command == 'POST' and len(parts) == 5 and parts[-1] in ('remove','restore'):
                        if (allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1")
                                or self.headers.get('Origin') != base_url):
                            raise BridgeError(403, 'local_only', '请从本机面板管理连接')
                        if self.read_json() != {}:
                            raise BridgeError(400, 'invalid_request', '请求内容无效')
                        cid = parts[-2]
                        if parts[-1] == 'remove':
                            if group_settings and cid in group_settings.managed_connection_ids():
                                raise BridgeError(409, 'feishu_connection', '这个连接由飞书机器人或群使用，请到飞书页管理')
                            if feishu_settings_path and not group_settings and cid == load_feishu_settings(feishu_settings_path).get('connection_id'):
                                raise BridgeError(409, 'feishu_connection', '这个连接由飞书机器人使用，请到飞书页管理')
                            return self.send_json(200, store.remove_connection(cid))
                        return self.send_json(200, store.restore_connection(cid))
                    cid = parts[-1]
                    if self.command == "GET":
                        obj = store.connection(cid, reveal=True)
                        obj["endpoint"] = base_url + "/v1/tasks"
                        return self.send_json(200, obj)
                    if self.command == "PATCH":
                        return self.send_json(200, store.update_connection(cid, self.read_json()))
                if path == "/api/claude-auth" and self.command in ("GET", "POST"):
                    # Local patch: backup Claude token. Writes only from the local panel; never echoed back.
                    import claude_auth
                    if self.command == "POST":
                        if (allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1")
                                or self.headers.get('Origin') != base_url):
                            raise BridgeError(403, 'local_only', '请在本机面板设置备用 Token')
                        data = self.read_json()
                        if not isinstance(data, dict) or set(data) - {"token", "clear"}:
                            raise BridgeError(400, 'invalid_request', '请求内容无效')
                        if data.get("clear") is True:
                            claude_auth.clear_token()
                        else:
                            try:
                                claude_auth.save_token(data.get("token") if isinstance(data.get("token"), str) else "")
                            except ValueError:
                                raise BridgeError(400, 'invalid_token', 'Token 格式不对：请粘贴 claude setup-token 输出的完整 sk-ant- 开头的内容')
                    return self.send_json(200, claude_auth.summary())
                if path == "/api/models" and self.command == "GET":
                    # Local patch: models / efforts each execution tool offers, for per-assistant choice.
                    import model_choices
                    from urllib.parse import parse_qs
                    backend = (parse_qs(urlsplit(self.path).query).get("backend") or ["codex"])[0]
                    if backend not in BACKENDS:
                        raise BridgeError(400, 'invalid_backend', '执行工具无效')
                    client = getattr(getattr(engine, 'transport', None), 'client', None)
                    return self.send_json(200, model_choices.choices(backend, client))
                if path == "/api/concurrency" and self.command in ("GET", "POST"):
                    if engine is None:
                        raise BridgeError(503, "engine_unavailable", "任务调度暂不可用")
                    if self.command == "GET":
                        return self.send_json(200, engine.concurrency())
                    return self.send_json(200, engine.set_concurrency(self.read_json()))
                if path == "/api/stuck-messages" and self.command == "GET":
                    if feishu_settings_path is None:
                        return self.send_json(200, [])
                    import stuck_messages
                    with store.db() as db:
                        names = {r["id"]: r["source"] for r in db.execute("SELECT id, source FROM connections")}
                    return self.send_json(200, stuck_messages.list_stuck(Path(feishu_settings_path).parent, names))
                if path == "/api/stuck-messages/cancel" and self.command == "POST":
                    import stuck_messages
                    data = self.read_json()
                    if (feishu_settings_path is None or not isinstance(data, dict)
                            or not isinstance(data.get("app"), str) or not isinstance(data.get("message_id"), str)):
                        raise BridgeError(400, "invalid_request", "取消请求无效")
                    if not stuck_messages.cancel(Path(feishu_settings_path).parent, data["app"], data["message_id"]):
                        raise BridgeError(404, "not_found", "这条消息已经不在等待中")
                    return self.send_json(200, {"cancelled": True})
                if path == "/api/tasks" and self.command == "GET":
                    tasks = store.tasks()
                    if "compact=1" in (urlsplit(self.path).query or ""):
                        # Panel polls every few seconds; the list only needs a short title.
                        tasks = [{**t, "title": (t.get("title") or "")[:200], "result": None} for t in tasks]
                    return self.send_json(200, tasks)
                if path.startswith("/api/tasks/") and path.endswith("/open-conversation") and self.command == "POST":
                    if (allowed_host is not None or self.client_address[0] not in ("127.0.0.1", "::1")
                            or self.headers.get("Origin") != base_url):
                        raise BridgeError(403, "local_only", "请从本机面板打开任务对话")
                    if self.read_json() != {}:
                        raise BridgeError(400, "invalid_request", "打开对话的请求无效")
                    return self.send_json(200, open_claude_task_conversation(store, path.split("/")[-2]))
                if path.startswith("/api/tasks/") and path.endswith("/stop") and self.command == "POST":
                    if engine is None:
                        raise BridgeError(503, "engine_unavailable", "任务调度暂不可用")
                    if self.read_json() != {}:
                        raise BridgeError(400, "invalid_request", "停止任务的请求无效")
                    return self.send_json(200, engine.stop_task(path.split("/")[-2]))
                if path.startswith("/api/tasks/") and self.command == "GET":
                    return self.send_json(200, store.task(path.rsplit("/", 1)[-1], include_source=True))
                if path.startswith("/api/tasks/") and self.command == "PATCH":
                    if path.rsplit("/", 1)[-1] in store.history.tasks():
                        raise BridgeError(409, "historical_task", "历史任务仅供查看")
                    data = self.read_json()
                    if set(data) - {"status", "result"}:
                        raise BridgeError(400, "invalid_request", "无效字段")
                    return self.send_json(200, store.set_task(path.rsplit("/", 1)[-1], data.get("status"), data.get("result")))
                if path.startswith("/api/approvals/") and self.command == "POST":
                    data = self.read_json()
                    if not isinstance(data, dict) or set(data) != {"decision"}:
                        raise BridgeError(400, "invalid_request", "无效字段")
                    return self.send_json(200, engine.resolve_approval(path.rsplit("/", 1)[-1], data["decision"]))
                if path.startswith('/v1/group-topics'):
                    if not collaboration or allowed_host is not None or self.client_address[0] not in ('127.0.0.1','::1'):
                        raise BridgeError(403,'local_only','群话题只允许本机接收器')
                    if self.headers.get('Origin') and self.headers['Origin']!=base_url:raise BridgeError(403,'origin_forbidden','来源无效')
                    connection=store.authenticate(self.headers.get('Authorization',''))
                    if path=='/v1/group-topics/recipient' and self.command=='POST':return self.send_json(200,collaboration.topics.recipient(connection['id'],self.read_json()))
                    if path=='/v1/group-topics/join' and self.command=='POST':return self.send_json(200,collaboration.topics.join(connection['id'],self.read_json()))
                    if path=='/v1/group-topics/resolve' and self.command=='POST':return self.send_json(200,collaboration.topics.resolve(connection['id'],self.read_json()))
                    if path=='/v1/group-topics/alias' and self.command=='POST':return self.send_json(200,collaboration.topics.alias(connection['id'],self.read_json()))
                    if path=='/v1/group-topics/submit' and self.command=='POST':
                        data=self.read_json()
                        with engine.lock:status,result=collaboration.topics.submit(connection,data)
                        return self.send_json(status,result)
                    if self.command=='GET':return self.send_json(200,collaboration.topics.get(connection['id'],path.rsplit('/',1)[-1]))
                    raise BridgeError(405,'method_not_allowed','操作不支持')
                if path in ('/v1/assistant-peers','/v1/assistant-calls','/v1/assistant-mentions','/v1/assistant-discussions','/v1/assistant-questions','/v1/assistant-answers') or path.startswith(('/v1/assistant-calls/','/v1/assistant-questions/')):
                    if not collaboration or allowed_host is not None or self.client_address[0] not in ('127.0.0.1','::1'):
                        raise BridgeError(403,'local_only','协作调用只允许本机任务')
                    origin=self.headers.get('Origin')
                    if origin and origin!=base_url:raise BridgeError(403,'origin_forbidden','来源无效')
                    session=collaboration.authenticate(self.headers.get('Authorization',''))
                    if path=='/v1/assistant-mentions' and self.command=='POST':return self.send_json(202,collaboration.mentions.send(session,self.read_json()))
                    if path=='/v1/assistant-discussions' and self.command=='POST':return self.send_json(202,collaboration.topics.say(session,self.read_json()))
                    if path=='/v1/assistant-questions' and self.command=='POST':return self.send_json(202,collaboration.topics.ask(session,self.read_json()))
                    if path=='/v1/assistant-questions' and self.command=='GET':return self.send_json(200,{'questions':collaboration.topics.questions(session)})
                    if path.startswith('/v1/assistant-questions/') and self.command=='GET':return self.send_json(200,collaboration.topics.question(session,path.rsplit('/',1)[-1]))
                    if path=='/v1/assistant-answers' and self.command=='POST':return self.send_json(200,collaboration.topics.answer(session,self.read_json()))
                    if path=='/v1/assistant-peers' and self.command=='GET':return self.send_json(200,{'assistants':collaboration.peers_for(session['assistant_id'],session['task_id'])})
                    if path=='/v1/assistant-calls' and self.command=='POST':return self.send_json(202,collaboration.call(session,self.read_json()))
                    if path.startswith('/v1/assistant-calls/') and self.command=='GET':return self.send_json(200,collaboration.result(session,path.rsplit('/',1)[-1]))
                    raise BridgeError(405,'method_not_allowed','操作不支持')
                if path == "/v1/tasks" and self.command == "POST":
                    connection = store.authenticate(self.headers.get("Authorization", ""))
                    data = self.read_json()
                    request_id = self.headers.get("Idempotency-Key") or data.get("request_id")
                    status, result = store.submit(connection, data, request_id)
                    return self.send_json(status, result)
                if path == "/v1/backend" and self.command == "GET":
                    if allowed_host is not None or self.client_address[0] not in ('127.0.0.1','::1'):
                        raise BridgeError(403, "local_only", "执行工具信息只供本机接收器使用")
                    connection = store.authenticate(self.headers.get("Authorization", ""))
                    return self.send_json(200, {"execution_backend": connection["execution_backend"]})
                if path.startswith('/v1/tasks/') and path.endswith('/recover') and self.command == 'POST':
                    if allowed_host is not None or self.client_address[0] not in ('127.0.0.1','::1'):
                        raise BridgeError(403,'local_only','恢复检查只允许本机接收器')
                    connection = store.authenticate(self.headers.get('Authorization',''))
                    task_id = path.split('/')[-2]
                    store.task(task_id,connection['id'])
                    return self.send_json(200,engine.request_recovery(task_id))
                if path.startswith("/v1/tasks/") and self.command == "GET":
                    connection = store.authenticate(self.headers.get("Authorization", ""))
                    task = store.task(path.rsplit("/", 1)[-1], connection["id"])
                    return self.send_json(200, {"task_id": task["id"], "status": task["status"],
                                                "result": task["result"], "error_code": task.get('error_code'),
                                                "execution_backend": task["execution_backend"]})
                raise BridgeError(404, "not_found", "页面不存在")
            except BridgeError as exc:
                return self.send_json(exc.status, {"error": {"code": exc.code, "message": str(exc), "retryable": exc.retryable}})
            except Exception:
                LOG.exception("request failed")
                return self.send_json(500, {"error": {"code": "internal_error", "message": "服务发生错误"}})

        do_GET = route
        do_POST = route
        do_PATCH = route
    Handler.onboarding = onboarding
    Handler.assistant_manager = manager
    Handler.collaboration = collaboration
    return Handler


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=os.getenv("BRIDGE_DB", str(ROOT / "data/bridge.sqlite3")))
    parser.add_argument("--projects", default=os.getenv("BRIDGE_PROJECTS", str(ROOT / "projects.json")))
    parser.add_argument("--port", type=int, default=int(os.getenv("BRIDGE_PORT", "8797")))
    parser.add_argument("--panel-only", action="store_true", help="只打开只读面板，不接收或执行任务")
    args = parser.parse_args()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    raise_nofile_limit()
    store = Store(args.db, args.projects)
    base_url = f"http://127.0.0.1:{args.port}"
    feishu_settings_path = Path(os.getenv("FEISHU_CONFIG", str(Path(args.db).parent / "feishu.json")))
    if args.panel_only:
        handler = make_handler(store, None, base_url,
                               feishu_settings_path=feishu_settings_path,
                               feishu_inbox_path=Path(args.db).parent / 'feishu-inbox.sqlite3')

        class PausedHandler(handler):
            def do_GET(self):
                if urlsplit(self.path).path == '/healthz':
                    return self.send_json(200, {'status': 'paused'})
                return super().do_GET()

            def do_POST(self):
                return self.send_json(423, {'error': {'code': 'bridge_paused',
                                                      'message': 'Bridge 已暂停，面板只能查看'}})

            do_PATCH = do_POST

        server = ThreadingHTTPServer(('127.0.0.1', args.port), PausedHandler)
        LOG.info('read-only paused panel at %s', base_url)
        try:
            server.serve_forever()
        finally:
            server.server_close()
        return
    engine = Engine(store, LocalCodexTransport(AppServerClient(os.getenv("CODEX_BIN", "codex"),experimental_api=True)),
                    history_inbox_path=Path(args.db).parent / 'feishu-inbox.sqlite3')
    supervisor = MultiFeishuSupervisor(
        feishu_settings_path, Path(args.db).parent / "feishu-inbox.sqlite3", base_url)
    supervisor.start()
    from weixin_bridge import WeixinChannel
    weixin = WeixinChannel(Path(args.db).parent, base_url, store)
    weixin.start()
    from platform_channel import load_platforms
    platforms = load_platforms(Path(args.db).parent, base_url, store)
    for channel in platforms.values():
        channel.start()
    from assistant_skills import bind_accounts, bind_feishu, migrate_copies
    try:
        removed = migrate_copies(Path(args.db).parent, feishu_settings_path, [weixin, *platforms.values()])
        if removed:
            LOG.info('skill copies replaced by references: %s', removed)
    except Exception:
        LOG.exception('skill copy migration failed')
    engine.skill_binders = [lambda cid, names: bind_feishu(feishu_settings_path, cid, names),
                            lambda cid, names: bind_accounts(weixin, cid, names)]
    engine.skill_binders += [lambda cid, names, c=channel: bind_accounts(c, cid, names)
                             for channel in platforms.values()]
    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port),
        make_handler(store, engine, base_url,
                     feishu_settings_path=feishu_settings_path,
                     feishu_supervisor=supervisor,
                     feishu_inbox_path=Path(args.db).parent / "feishu-inbox.sqlite3",
                     weixin=weixin, platforms=platforms))
    LOG.info("panel at %s", base_url)
    engine.start()
    if server.RequestHandlerClass.collaboration:
        server.RequestHandlerClass.collaboration.authorizations.start()
        server.RequestHandlerClass.collaboration.topics.start()
    if server.RequestHandlerClass.assistant_manager:
        server.RequestHandlerClass.assistant_manager.start()
    try:
        server.serve_forever()
    finally:
        server.server_close()
        if server.RequestHandlerClass.collaboration:
            server.RequestHandlerClass.collaboration.topics.close()
            server.RequestHandlerClass.collaboration.authorizations.close()
        if server.RequestHandlerClass.assistant_manager:
            server.RequestHandlerClass.assistant_manager.close()
        if server.RequestHandlerClass.onboarding:
            server.RequestHandlerClass.onboarding.stop.set()
        supervisor.close()
        weixin.close()
        for channel in platforms.values():
            channel.close()
        engine.close()


if __name__ == "__main__":
    main()
