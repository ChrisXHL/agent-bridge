"""Skills bound to an assistant instead of to an execution CLI.

Local patch 2026-12-04. Each CLI (Claude Code, Codex, Gemini) discovers skills
and plugins from its own home folder, so switching an assistant's execution tool
silently dropped the skills it relied on. Bound skills are recorded on the
assistant's config as `skills` and announced to every task as a backend-neutral
index: the executing agent reads SKILL.md on demand, exactly as native skill
loading does. Entries are references to the skill's own folder (no copies, to save
storage); only skills imported from another computer, which have no local
original, are stored in the Bridge library (<state>/assistant-skills/<name>/).
Skills travel inside both export formats (assistant template and migration bundle).
"""
from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path

from codex_http_bridge import BridgeError

LIBRARY = 'assistant-skills'
META = '.bridge-skill.json'
SKIP = {'.git', 'node_modules', '__pycache__', '.DS_Store', '.venv', META}
NAME = re.compile(r'[A-Za-z0-9一-鿿][A-Za-z0-9一-鿿._-]*')


def state_dir(config_path=None):
    """Bridge state folder: feishu.json's folder, also for feishu-apps/app_*/config.json."""
    path = Path(config_path or os.getenv('FEISHU_CONFIG') or
                Path.home() / 'Library/Application Support/CodexBridgeV2/feishu.json')
    parent = path.parent
    return parent.parent.parent if parent.parent.name == 'feishu-apps' else parent


def library(state):
    return Path(state) / LIBRARY


def _frontmatter(text):
    meta = {}
    match = re.match(r'\s*---\s*\n(.*?)\n---', text, re.S)
    if not match:
        return meta
    lines, key = match.group(1).splitlines(), None
    for line in lines:
        found = re.match(r'([A-Za-z_-]+):\s*(.*)$', line)
        if found:
            key, value = found.group(1), found.group(2).strip()
            meta[key] = value.strip('"\'') if value not in ('|', '>', '|-', '>-') else ''
        elif key and line.startswith((' ', '\t')):
            meta[key] = (meta.get(key, '') + ' ' + line.strip()).strip()
    return meta


def read_skill(folder):
    folder = Path(folder)
    try:
        text = (folder / 'SKILL.md').read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    meta = _frontmatter(text)
    name = (meta.get('name') or folder.name).strip()
    return {'name': name, 'description': ' '.join((meta.get('description') or '').split())}


def safe_name(name):
    name = re.sub(r'[^A-Za-z0-9一-鿿._-]+', '-', str(name or '')).strip('.-')
    while len(name.encode()) > 200:  # filesystem folder-name limit (255 bytes), not a product cap
        name = name[:-1]
    if not name or not NAME.fullmatch(name):
        raise BridgeError(400, 'invalid_skill', '技能名称无效')
    return name


def _children(root):
    try:
        return sorted(p for p in Path(root).iterdir() if p.is_dir() and (p / 'SKILL.md').is_file())
    except OSError:
        return []


def source_roots(home=None):
    """(origin label, folder holding <skill>/SKILL.md) for every CLI and plugin on this machine."""
    home = Path(home or Path.home())
    roots = [('Claude Code', home / '.claude/skills'), ('通用 .agents', home / '.agents/skills'),
             ('Codex', home / '.codex/skills'), ('Gemini', home / '.gemini/skills'),
             ('agy', home / '.gemini/antigravity-cli/skills')]
    for plugin in sorted((home / '.codex/plugins').glob('*/skills')):
        if plugin.parent.name != 'cache':
            roots.append(('Codex 插件 ' + plugin.parent.name, plugin))
    try:
        installed = json.loads((home / '.claude/plugins/installed_plugins.json').read_text())
        for key, versions in (installed.get('plugins') or {}).items():
            for version in versions or []:
                path = Path(version.get('installPath') or '') / 'skills'
                if path.is_dir():
                    roots.append(('Claude 插件 ' + key.split('@')[0], path))
    except (OSError, ValueError, AttributeError):
        pass
    for extension in sorted((home / '.gemini/extensions').glob('*/skills')):
        roots.append(('Gemini 扩展 ' + extension.parent.name, extension))
    return roots


def discover(state, home=None):
    """Every skill an assistant could bind: the Bridge library first, then each CLI/plugin."""
    found, seen = [], set()
    for folder in _children(library(state)):
        info = read_skill(folder)
        if info:
            meta = _meta(folder)
            found.append({**info, 'name': folder.name, 'origin': 'Bridge 助手技能库',
                          'path': str(folder), 'source': meta.get('source', ''), 'in_library': True})
            seen.add(os.path.realpath(meta.get('source') or folder))
    for origin, root in source_roots(home):
        for folder in _children(root):
            real = os.path.realpath(folder)
            info = read_skill(folder)
            if info and real not in seen:
                seen.add(real)
                found.append({**info, 'origin': origin, 'path': str(folder), 'source': str(folder),
                              'in_library': False})
    return found


def _meta(folder):
    try:
        return json.loads((Path(folder) / META).read_text())
    except (OSError, ValueError):
        return {}


def _signature(folder):
    """Change marker of a skill tree: latest mtime and file count, ignoring SKIP."""
    latest, count = 0.0, 0
    for base, dirs, files in os.walk(folder, followlinks=True):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for name in files:
            if name in SKIP:
                continue
            try:
                latest = max(latest, os.stat(os.path.join(base, name)).st_mtime)
                count += 1
            except OSError:
                pass
    return '%d:%d' % (int(latest), count)


def _digest(folder):
    h = hashlib.sha256()
    for rel, data in sorted(_files(folder).items()):
        h.update(rel.encode() + b'\0' + hashlib.sha256(data).digest())
    return h.hexdigest()


def _files(folder):
    folder, out = Path(folder), {}
    for base, dirs, files in os.walk(folder, followlinks=True):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        for name in sorted(files):
            if name in SKIP:
                continue
            path = Path(base) / name
            try:
                out[path.relative_to(folder).as_posix()] = path.read_bytes()
            except OSError:
                pass
    return out


def _install(state, name, writer, meta):
    """Atomically (re)place library/<name> with what writer(tmp) produces."""
    root = library(state)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = Path(tempfile.mkdtemp(prefix='.incoming-', dir=root))
    try:
        target = tmp / 'skill'
        writer(target)
        (target / META).write_text(json.dumps(meta, ensure_ascii=False), encoding='utf-8')
        final = root / name
        old = root / ('.old-' + name + '-' + str(time.time_ns()))
        if final.exists():
            final.rename(old)
        target.rename(final)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return root / name


def _copy_from(source):
    def write(target):
        shutil.copytree(source, target, symlinks=False,
                        ignore=shutil.ignore_patterns(*SKIP), ignore_dangling_symlinks=True)
    return write


def adopt(state, source):
    """Copy a CLI/plugin skill into the Bridge library; returns its library name."""
    source = Path(source).expanduser()
    info = read_skill(source)
    if not info:
        raise BridgeError(404, 'skill_not_found', '找不到这个技能（缺少 SKILL.md）')
    if library(state) in source.resolve().parents:
        return source.name
    name = safe_name(info['name'] or source.name)
    existing = library(state) / name
    real = os.path.realpath(source)
    if existing.exists() and os.path.realpath(_meta(existing).get('source', '')) != real:
        if _digest(existing) == _digest(source):
            return name
        for index in itertools.count(2):
            candidate = '%s-%d' % (name, index)
            other = library(state) / candidate
            if not other.exists() or os.path.realpath(_meta(other).get('source', '')) == real:
                name = candidate
                break
    _install(state, name, _copy_from(source),
             {'source': str(source), 'signature': _signature(source), 'synced_at': time.time()})
    return name


def refresh(state, name):
    """Follow the source while it still exists; a removed source keeps the last copy."""
    folder = library(state) / name
    meta = _meta(folder)
    source = meta.get('source')
    if not source or not (Path(source) / 'SKILL.md').is_file():
        return
    signature = _signature(source)
    if signature != meta.get('signature'):
        try:
            _install(state, name, _copy_from(source),
                     {**meta, 'signature': signature, 'synced_at': time.time()})
        except OSError:
            pass


def bound(config):
    return [n for n in (config.get('skills') or []) if isinstance(n, str)]


def entry_folder(state, entry):
    """Folder of a bound skill. Entries are references (absolute path of the skill's own
    folder, local patch: no copies) or names in the Bridge library (only skills imported
    from another computer live there). A legacy library copy whose source still exists
    resolves to that source."""
    if entry.startswith('/'):
        folder = Path(entry)
        if (folder / 'SKILL.md').is_file():
            return folder
        return _moved(state, folder) or folder
    folder = library(state) / entry
    source = _meta(folder).get('source')
    if source and (Path(source) / 'SKILL.md').is_file():
        return Path(source)
    return folder


def _moved(state, folder):
    """A referenced skill whose folder is gone (e.g. a plugin updated into a new version
    folder): the same-named skill, preferring one under the old path's top folders."""
    plugin_base = str(folder).split('/skills/')[0].rsplit('/', 1)[0]
    candidates = [Path(p) for p in __import__('glob').glob(plugin_base + '/*/skills/' + folder.name)]
    candidates = [p for p in candidates if (p / 'SKILL.md').is_file()]
    if candidates:
        return max(candidates, key=lambda p: p.stat().st_mtime)
    for item in discover(state):
        if Path(item['path']).name == folder.name:
            return Path(item['path'])
    return None


def reference(state, folder, catalog=None):
    """The entry to store for a skill folder: its library name, or its own path (no copy).
    Uses the path the panel lists for the same skill so the picker shows it as ticked."""
    folder = Path(folder).expanduser().absolute()
    real = os.path.realpath(folder)
    lib = os.path.realpath(library(state))
    if real == lib or real.startswith(lib + os.sep):
        return Path(real).relative_to(lib).parts[0]
    for item in catalog if catalog is not None else discover(state):
        if not item['in_library'] and os.path.realpath(item['path']) == real:
            return item['path']
    return str(folder)


def prompt_block(config, state=None):
    """Index of the assistant's own skills, appended to every task regardless of CLI."""
    names = bound(config)
    if not names:
        return ''
    state = Path(state or state_dir())
    lines = []
    for entry in names:
        folder = entry_folder(state, entry)
        info = read_skill(folder)
        if info:
            lines.append('- %s：%s（说明文件：%s）' % (info['name'] or folder.name, info['description'] or '无描述',
                                                  folder / 'SKILL.md'))
    if not lines:
        return ''
    return ('\n\n[Bridge 助手技能：以下技能绑定在本助手身上，不论当前使用哪种执行工具都可用]\n'
            '任务与某个技能相关时，先完整读取它的 SKILL.md，再按其中说明执行；说明里提到的脚本、参考文件'
            '都在 SKILL.md 所在目录下，用绝对路径访问。执行工具自带的同名技能与这里冲突时，以这里为准。\n'
            + '\n'.join(lines))


def resolve_items(state, items):
    """Library names or skill folder paths -> library names (paths are adopted into the library)."""
    if (not isinstance(items, list)
            or any(not isinstance(x, str) or not x.strip() for x in items)):
        raise BridgeError(400, 'invalid_request', '技能选择无效')
    names, catalog = [], None
    for item in items:
        if '/' in item:
            folder = Path(item).expanduser()
            if not (folder / 'SKILL.md').is_file():
                raise BridgeError(404, 'skill_not_found', '找不到这个技能（缺少 SKILL.md）')
            catalog = discover(state) if catalog is None else catalog
            name = reference(state, folder, catalog)
        else:
            name = safe_name(item)
            if not (library(state) / name / 'SKILL.md').is_file():
                raise BridgeError(404, 'skill_not_found', '技能库里没有 %s' % name)
        if name not in names:
            names.append(name)
    return names


def set_assistant_skills(settings, data):
    """Panel/API: replace one assistant's bound skills. Items are library names or skill folder paths."""
    from feishu_groups import atomic_write
    from feishu_settings import CONFIG_LOCK, load
    if (not isinstance(data, dict) or set(data) != {'app_ref', 'revision', 'skills'}
            or not isinstance(data['skills'], list)
            or any(not isinstance(x, str) or not x.strip() for x in data['skills'])):
        raise BridgeError(400, 'invalid_request', '技能选择无效')
    state = Path(settings.store.db_path).parent
    with CONFIG_LOCK:
        _, path, _ = settings.resolve(data['app_ref'])
        cfg = load(path)
        settings._expected(cfg, data)
        names = resolve_items(state, data['skills'])
        atomic_write(path, {**cfg, 'skills': names})
        reset_use(state, feishu_owner(path), [n for n in bound(cfg) if n not in names])
    return {'skills': names}


def catalog(settings):
    state = Path(settings.store.db_path).parent
    return {'skills': discover(state)}


def pack(config, state):
    """Export: the full contents of every bound skill (base64 per file)."""
    out = []
    for entry in bound(config):
        folder = entry_folder(state, entry)
        info = read_skill(folder)
        if info:
            out.append({'name': safe_name(folder.name), 'files': {rel: base64.b64encode(data).decode()
                                                                 for rel, data in _files(folder).items()}})
    return out


def validate_packed(items):
    if not isinstance(items, list):
        raise BridgeError(400, 'invalid_bundle', '配置里的技能内容无效')
    for item in items:
        if (not isinstance(item, dict) or set(item) != {'name', 'files'} or not isinstance(item['files'], dict)
                or 'SKILL.md' not in item['files']):
            raise BridgeError(400, 'invalid_bundle', '配置里的技能内容无效')
        safe_name(item['name'])
        for rel, data in item['files'].items():
            parts = rel.split('/') if isinstance(rel, str) else ['..']
            if (not rel or rel.startswith('/') or '\\' in rel or any(p in ('', '.', '..') for p in parts)
                    or not isinstance(data, str)):
                raise BridgeError(400, 'invalid_bundle', '技能文件路径无效')
    return items


def unpack(items, state):
    """Import: write packed skills into this machine's library; returns their local names."""
    names = []
    for item in validate_packed(items or []):
        files = {rel: base64.b64decode(data.encode(), validate=True) for rel, data in item['files'].items()}

        def write(target, files=files):
            for rel, data in files.items():
                path = target / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                if rel.startswith('scripts/') or data[:2] == b'#!':
                    path.chmod(0o755)
        name = safe_name(item['name'])
        digest = hashlib.sha256()
        for rel, data in sorted(files.items()):
            digest.update(rel.encode() + b'\0' + hashlib.sha256(data).digest())
        local = next((s['path'] for s in discover(state) if not s['in_library']
                      and Path(s['path']).name == name and _digest(s['path']) == digest.hexdigest()), None)
        if local:  # this computer already has the same skill: reference it, no copy
            names.append(local)
            continue
        for index in itertools.count(1):
            candidate = name if index == 1 else '%s-%d' % (name, index)
            existing = library(state) / candidate
            if not existing.exists():
                _install(state, candidate, write, {'source': '', 'imported_at': time.time()})
                break
            if _digest(existing) == digest.hexdigest():
                break
        names.append(candidate)
    return names


# ---------------------------------------------------------------------------
# Auto-binding (local patch 2026-12-04): a skill an assistant actually uses in a
# task is bound to that assistant automatically, so it keeps working after a CLI
# switch or an export. Detection is backend-neutral: Claude's Skill tool, or any
# read of a SKILL.md (Read / view_file / shell commands) by Claude, Codex or agy.
# The panel's 技能 dialog still shows the list and can remove entries.
# ---------------------------------------------------------------------------
import shlex

PACKAGE = Path(__file__).resolve().parent
# Tools that change a SKILL.md rather than use the skill.
WRITE_TOOLS = {'Edit', 'Write', 'MultiEdit', 'NotebookEdit', 'write_file', 'replace_file_content',
               'multi_replace_file_content', 'edit_file'}
_PATH = re.compile(r'(?:~|/)[^\s"\'`;|&<>()]*/SKILL\.md')


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)


def _paths_in(text):
    if 'SKILL.md' not in text:
        return []
    if text.endswith('SKILL.md') and '\n' not in text and not any(c in text for c in '*?[') \
            and (text.startswith(('/', '~')) or ' ' not in text):
        return [text]  # an exact path argument (Read file_path, view_file Path)
    try:
        tokens = shlex.split(text, comments=False, posix=True)
    except ValueError:
        tokens = _PATH.findall(text)
    found = []
    for token in tokens:
        token = token.rstrip(';|&)\'"')
        if not token.startswith(('/', '~')) and any(c.isspace() for c in token):
            found += _paths_in(token)  # nested command, e.g. zsh -lc "cat '/…/SKILL.md'"
        elif (token.endswith('/SKILL.md') or token == 'SKILL.md') and not any(c in token for c in '*?['):
            # (globs in find/ls only search for skills; they are not a use)
            glued = re.search(r'(~?/\S*/SKILL\.md)$', token)
            if glued and not re.fullmatch(r'[\w.-]+(/[\w.-]+)*', token.split('/', 1)[0] or 'x'):
                token = glued.group(1)  # path glued to text, e.g. 写作规范：/…/SKILL.md
            found.append(token)
    return found


def refs_from_tool(name, params):
    """Skill references in one tool call: ('name', skill) for Claude's Skill tool,
    ('path', '/…/SKILL.md') for a SKILL.md that was read."""
    if name == 'Skill':
        skill = params.get('skill') if isinstance(params, dict) else None
        return [('name', skill.strip())] if isinstance(skill, str) and skill.strip() else []
    if name in WRITE_TOOLS:
        return []
    return [('path', p) for s in _strings(params) for p in _paths_in(s)]


def _find_by_name(catalog, value):
    plugin, _, skill = value.rpartition(':')
    skill = skill.strip()
    matches = [s for s in catalog if skill in (s['name'], Path(s['path']).name)]
    if plugin:
        exact = [s for s in matches if s['origin'].endswith(' ' + plugin)]
        matches = exact or [s for s in matches if s['in_library']]
    matches.sort(key=lambda s: (not s['in_library'], s['origin'] != 'Claude Code'))
    return matches[0] if matches else None


def bindable(state, refs, cwd=None, home=None):
    """Entries for the skills used in a turn: references to their own folders (nothing is copied).
    Bridge's own packaged skills and skills that do not exist on this machine are skipped."""
    names, catalog = [], None
    for kind, value in refs:
        try:
            if kind == 'path':
                path = Path(os.path.expanduser(value))
                if not path.is_absolute():
                    if not cwd:
                        continue
                    path = Path(cwd) / path
                folder = path.parent
                if not (folder / 'SKILL.md').is_file() or PACKAGE in folder.resolve().parents:
                    continue
                catalog = discover(state, home) if catalog is None else catalog
                name = reference(state, folder, catalog)
            else:
                catalog = discover(state, home) if catalog is None else catalog
                found = _find_by_name(catalog, value)
                if not found or PACKAGE in Path(found['path']).resolve().parents:
                    continue
                name = found['name'] if found['in_library'] else found['path']
        except (BridgeError, OSError, ValueError):
            continue
        if name not in names:
            names.append(name)
    return names


def merged(config, names):
    """The config's skills with names appended, or None when nothing is new."""
    current = bound(config)
    new = [n for n in names if n not in current]
    return current + new if new else None


def _uses_connection(config, connection_id):
    if config.get('connection_id') == connection_id:
        return True
    groups = config.get('group_configs') or {}
    return isinstance(groups, dict) and any(isinstance(g, dict) and g.get('connection_id') == connection_id
                                            for g in groups.values())


# A skill is bound only once an assistant has used it this many times (counted once per
# task turn); occasional one-off use is not bound. Binding by hand in the panel is immediate.
BIND_AFTER = int(os.getenv('BRIDGE_SKILL_BIND_AFTER', '5'))


def _usage(state):
    import sqlite3
    db = sqlite3.connect(str(Path(state) / 'skill-usage.sqlite3'), timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS usage (owner TEXT NOT NULL, skill TEXT NOT NULL, '
               'count INTEGER NOT NULL DEFAULT 0, last_used REAL, PRIMARY KEY (owner, skill))')
    return db


def count_use(state, owner, entries, times=1, at=None):
    """Record a use of each entry by owner; returns {entry: total uses}."""
    db = _usage(state)
    try:
        with db:
            for entry in entries:
                db.execute('INSERT INTO usage (owner,skill,count,last_used) VALUES (?,?,?,?) '
                           'ON CONFLICT(owner,skill) DO UPDATE SET count=count+excluded.count,'
                           'last_used=MAX(COALESCE(last_used,0),excluded.last_used)',
                           (owner, entry, times, at or time.time()))
        return {entry: db.execute('SELECT count FROM usage WHERE owner=? AND skill=?', (owner, entry)).fetchone()[0]
                for entry in entries}
    finally:
        db.close()


def uses(state, owner):
    db = _usage(state)
    try:
        return dict(db.execute('SELECT skill,count FROM usage WHERE owner=?', (owner,)).fetchall())
    finally:
        db.close()


def reset_use(state, owner, entries):
    """A skill unbound by hand starts counting again, so it is not re-bound right away."""
    if not entries:
        return
    db = _usage(state)
    try:
        with db:
            db.executemany('DELETE FROM usage WHERE owner=? AND skill=?', [(owner, e) for e in entries])
    finally:
        db.close()


def feishu_owner(path):
    path = Path(path)
    return 'feishu:' + (path.parent.name if path.parent.parent.name == 'feishu-apps' else 'default')


def account_owner(channel, aid):
    return '%s:%s' % (Path(channel.config_path).name, aid)


def bind_feishu(settings_path, connection_id, names, state=None):
    """Count a use of names by every Feishu assistant config owning connection_id, and bind
    the ones that reached BIND_AFTER; returns assistants changed."""
    from feishu_groups import atomic_write
    from feishu_settings import CONFIG_LOCK, load
    root = Path(settings_path)
    state = Path(state or root.parent)
    changed = 0
    with CONFIG_LOCK:
        for path in [root, *sorted((root.parent / 'feishu-apps').glob('*/config.json'))]:
            try:
                cfg = load(path)
            except (OSError, ValueError):
                continue
            if not cfg or not _uses_connection(cfg, connection_id):
                continue
            counts = count_use(state, feishu_owner(path), names)
            skills = merged(cfg, [n for n in names if counts[n] >= BIND_AFTER])
            if skills is not None:
                atomic_write(path, {**cfg, 'skills': skills})
                changed += 1
    return changed


def bind_accounts(channel, connection_id, names, state=None):
    """Same for a WeChat / platform channel (accounts carry connection_id and skills)."""
    state = Path(state or channel.dir)
    changed = 0
    for account in channel.accounts():
        if account.get('connection_id') == connection_id:
            counts = count_use(state, account_owner(channel, account['id']), names)
            skills = merged(account, [n for n in names if counts[n] >= BIND_AFTER])
            if skills is not None:
                channel.update_account(account['id'], skills=skills)
                changed += 1
    return changed


def migrate_copies(state, settings_path=None, channels=()):
    """Startup: earlier versions copied every bound skill into the library. Replace each copy
    whose original still exists by a reference to that original, then delete the copy.
    Copies imported from another computer (no local original) stay. Returns copies removed."""
    from feishu_groups import atomic_write
    from feishu_settings import CONFIG_LOCK, load
    replace, catalog = {}, None
    for folder in _children(library(state)):
        source = _meta(folder).get('source')
        if source and (Path(source) / 'SKILL.md').is_file():
            catalog = discover(state) if catalog is None else catalog
            replace[folder.name] = reference(state, source, catalog)  # the panel's own path
    if not replace:
        return 0

    def converted(entries):
        out = []
        for entry in entries:
            entry = replace.get(entry, entry)
            if entry not in out:
                out.append(entry)
        return out

    if settings_path:
        root = Path(settings_path)
        with CONFIG_LOCK:
            for path in [root, *sorted((root.parent / 'feishu-apps').glob('*/config.json'))]:
                try:
                    cfg = load(path)
                except (OSError, ValueError):
                    continue
                if any(e in replace for e in bound(cfg)):
                    atomic_write(path, {**cfg, 'skills': converted(bound(cfg))})
    for channel in channels:
        for account in channel.accounts():
            if any(e in replace for e in bound(account)):
                channel.update_account(account['id'], skills=converted(bound(account)))
    for name in replace:
        shutil.rmtree(library(state) / name, ignore_errors=True)
    return len(replace)
