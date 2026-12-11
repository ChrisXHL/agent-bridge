#!/usr/bin/env python3
"""Read or organize only the verified speaker's personal memory with this assistant."""
import argparse
import json
import sys
from urllib import error, request
from urllib.parse import urlsplit


def loopback_url(value):
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == 'http' and parsed.hostname == '127.0.0.1'
                 and parsed.port is not None and not parsed.username and not parsed.password
                 and parsed.path in ('', '/') and not parsed.query and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise argparse.ArgumentTypeError('Bridge 地址必须是带端口的本机 http://127.0.0.1 地址')
    return value.rstrip('/')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--bridge-url', type=loopback_url, default='http://127.0.0.1:8797')
    parser.add_argument('--source-id', required=True)
    parser.add_argument('--token', required=True)
    parser.add_argument('--list', action='store_true', help='列出此人当前的个人记忆')
    parser.add_argument('--add', action='append', default=[], metavar='TEXT')
    parser.add_argument('--replace', nargs=2, action='append', default=[], metavar=('ID', 'TEXT'))
    parser.add_argument('--remove', action='append', default=[], type=int, metavar='ID')
    parser.add_argument('--by-person', action='store_true', help='此人本人要求的修改')
    args = parser.parse_args()
    ops = ([{'op': 'add', 'text': t} for t in args.add]
           + [{'op': 'replace', 'id': int(i), 'text': t} for i, t in args.replace]
           + [{'op': 'remove', 'id': i} for i in args.remove])
    if not ops and not args.list:
        parser.error('请提供 --list、--add、--replace 或 --remove')
    data = {'source_id': args.source_id, 'token': args.token}
    if ops:
        data.update(ops=ops, origin='person' if args.by_person else 'auto')
    else:
        data['list'] = True
    req = request.Request(args.bridge_url + '/api/feishu/personal-memory',
                          data=json.dumps(data, ensure_ascii=False).encode(),
                          headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with request.urlopen(req, timeout=15) as response:
            result = json.load(response)
    except error.HTTPError as exc:
        try:
            failure = json.load(exc).get('error', {})
            code, message = failure.get('code', 'memory_failed'), failure.get('message', '个人记忆操作失败')
        except (ValueError, AttributeError):
            code, message = 'memory_failed', '个人记忆操作失败'
        print(json.dumps({'error': {'code': code, 'message': message}}, ensure_ascii=False), file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print('无法核实个人记忆操作结果，请勿声称已经记下。', file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
