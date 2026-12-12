"""Usage record validation and version 1 SSH snapshot storage."""
import json
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .log_reader import utc_time


INVALID = '服务器返回了无法识别的用量数据'
COUNTS = ('input', 'cached', 'write', 'uncached', 'output', 'reasoning', 'total', 'context_input')
EVENT_FIELDS = frozenset(('key', 'model', 'cwd', 'at', *COUNTS))


def _validate_metadata(item, sid):
    # Both sources are merged into one session before fork and account grouping.
    if (not isinstance(item, dict) or not isinstance(sid, str) or not sid or item.get('id', sid) != sid
            or any(item.get(k) is not None and not isinstance(item[k], str)
                   for k in ('title', 'cwd', 'project_root', 'account', 'parent', 'created'))):
        raise ValueError(INVALID)


def _validate_header(snapshot):
    if not isinstance(snapshot, dict):
        raise ValueError(INVALID)
    if snapshot.get('error'):
        raise ValueError(snapshot['error'])
    if (type(snapshot.get('version')) is not int or snapshot['version'] != 1
            or not isinstance(snapshot.get('files'), dict)
            or not isinstance(snapshot.get('metadata'), dict)
            or not isinstance(snapshot.get('issues', []), list)
            or not all(isinstance(s, str) for s in snapshot.get('issues', []))):
        raise ValueError(INVALID)
    for sid, item in snapshot['metadata'].items():
        _validate_metadata(item, sid)


def _validate_file(row, *, delta=False):
    signature = row.get('signature') if isinstance(row, dict) else None
    if (not isinstance(signature, list) or len(signature) != 3
            or not all(type(n) is int for n in signature)):
        raise ValueError(INVALID)
    if delta and 'data' not in row:
        return
    data = row.get('data')
    validate_record(data)
    for event in data['events']:
        if (not all(isinstance(event[k], str) for k in ('key', 'model', 'cwd'))
                or not isinstance(event.get('project_root', ''), str)
                or any(type(event[k]) is not int or event[k] < 0 for k in COUNTS)
                or event['input'] != event['cached'] + event['write'] + event['uncached']
                or event['total'] != event['input'] + event['output']
                or event['reasoning'] > event['output']):
            raise ValueError(INVALID)
        try:
            utc_time(event['at'])
        except (ValueError, OverflowError):
            raise ValueError(INVALID) from None


def validate_record(data):
    """Validate the parsed log shared by SQLite cache rows and SSH snapshots."""
    if (not isinstance(data, dict) or not isinstance(data.get('meta'), dict)
            or not isinstance(data.get('events'), list)
            or not isinstance(data.get('limits'), dict)
            or not isinstance(data.get('warnings'), dict)):
        raise ValueError(INVALID)
    _validate_metadata(data['meta'], data['meta'].get('id'))
    if any(type(n) is not int or n < 0 for n in data['warnings'].values()):
        raise ValueError(INVALID)
    for limit in data['limits'].values():
        if not isinstance(limit, dict) or not isinstance(limit.get('at'), str):
            raise ValueError(INVALID)
    # A local cache hit should not parse timestamps or recalculate token totals.
    if any(not isinstance(e, dict) or not EVENT_FIELDS.issubset(e) for e in data['events']):
        raise ValueError(INVALID)


def incomplete_log(data):
    """An empty, clean log is valid. A bad or unfinished rewrite may still recover."""
    warnings = data['warnings']
    return not data['events'] and (warnings.get('invalid_records', 0) > 0 or warnings.get('partial_lines', 0) > 0)


def snapshot_path(directory, remote):
    return Path(directory) / (remote['id'] + '.json')


def read_snapshot(directory, remote, *, for_sync=False):
    path = snapshot_path(directory, remote)
    try:
        saved = json.loads(path.read_text(encoding='utf-8'))
        _validate_header(saved)
        for row in saved['files'].values():
            _validate_file(row)
        return saved
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        # Only an absent file is a safe empty base for a new synchronization.
        if for_sync:
            raise ValueError('无法读取本地快照，已保留原文件') from None
        return {}


def merge_snapshot(reply, previous):
    _validate_header(reply)
    files = {}
    issues = []
    old = previous.get('files', {})
    for name, row in reply['files'].items():
        _validate_file(row, delta=True)
        if 'data' not in row:
            if name not in old or row['signature'] != old[name]['signature'] or old[name].get('retained'):
                raise ValueError('远程增量快照不完整，请重新同步')
            row = old[name]
        elif name in old and incomplete_log(row['data']) and old[name]['data']['events']:
            # Retained rows are deliberately excluded from the next incremental request.
            issues.append('Cannot read log: ' + Path(name).name)
            continue
        files[name] = {**row, 'retained': False}
    for name, row in old.items():
        if name not in files:
            files[name] = {**row, 'retained': True}
    if issues:
        reply = {**reply, 'issues': [*reply.get('issues', []), *issues]}
    return {**reply, 'files': files,
            'metadata': {**previous.get('metadata', {}), **reply['metadata']},
            'synced_at': datetime.now(timezone.utc).isoformat()}


def write_snapshot(directory, remote, snapshot):
    path = snapshot_path(directory, remote)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.' + uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(snapshot, ensure_ascii=False, allow_nan=False), encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
