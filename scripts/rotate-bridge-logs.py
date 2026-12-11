#!/usr/bin/env python3
"""Rotate Bridge logs in place (copy + truncate).

Writers (launchd StandardErrorPath and the Feishu receivers, opened with "ab")
use O_APPEND, so truncating the live file is safe: new lines land at the new
end. Files over --max-mb are gzip-copied to <name>.1.gz (older copies shift to
.2.gz; at most --keep generations) and then truncated.
"""
import argparse
import gzip
import os
import shutil
import subprocess
import time
from pathlib import Path

STATE = Path.home() / 'Library/Application Support/CodexBridgeV2'
REPO = Path(__file__).resolve().parent.parent


def service_has_truncate_fix():
    """The supervisor re-reads a shrunken worker log only after the 2026-12-02 patch
    is loaded, i.e. the Bridge service started after feishu_supervisor.py changed."""
    try:
        out = subprocess.run(['launchctl', 'list', 'dev.codex.bridge.v2'], capture_output=True, text=True, timeout=10).stdout
        pid = next(l.split('=')[1].strip(' ;') for l in out.splitlines() if '"PID"' in l)
        started = subprocess.run(['ps', '-o', 'etimes=', '-p', pid], capture_output=True, text=True, timeout=10).stdout
        started_at = time.time() - int(started.strip())
        return started_at > (REPO / 'feishu_supervisor.py').stat().st_mtime
    except Exception:
        return False


def targets():
    yield from STATE.glob('*.log')
    yield from STATE.glob('feishu-apps/*/feishu-worker.log')


def rotate(path, keep):
    for n in range(keep, 1, -1):
        older = path.with_name(f'{path.name}.{n - 1}.gz')
        if older.exists():
            older.replace(path.with_name(f'{path.name}.{n}.gz'))
    out = path.with_name(path.name + '.1.gz')
    tmp = path.with_name(path.name + '.1.gz.tmp')
    with path.open('rb') as src, gzip.open(tmp, 'wb', compresslevel=6) as dst:
        shutil.copyfileobj(src, dst, 1 << 20)
    os.chmod(tmp, 0o600)
    tmp.replace(out)
    with path.open('r+b') as f:
        f.truncate(0)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--max-mb', type=float, default=20)
    p.add_argument('--keep', type=int, default=2)
    p.add_argument('--dry-run', action='store_true')
    a = p.parse_args()
    limit = a.max_mb * 1024 * 1024
    worker_rotated = False
    for path in targets():
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size <= limit:
            continue
        print(time.strftime('%F %T'), 'would rotate' if a.dry_run else 'rotate', path,
              f'{size / 1048576:.1f}MB', flush=True)
        if not a.dry_run:
            try:
                rotate(path, a.keep)
                worker_rotated |= path.name == 'feishu-worker.log'
            except OSError as exc:
                print('  failed:', exc, flush=True)
    if worker_rotated and not service_has_truncate_fix():
        # Old supervisor keeps a stale read offset; a receiver code mtime bump makes it
        # relaunch the receivers, which resets the offset to the new end of file.
        os.utime(REPO / 'feishu_worker.py')
        print(time.strftime('%F %T'), 'receivers relaunched to reset log offsets', flush=True)


if __name__ == '__main__':
    main()
