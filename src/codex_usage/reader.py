"""Local SQLite index and reconciliation of local and SSH usage records."""
import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from .log_reader import (CACHE_VERSION, log_paths, log_signature, project_path,
                         read_log, read_metadata, utc_time)
from .snapshots import incomplete_log, read_snapshot, validate_record


def normalize_path(value):
    value = str(value or "").replace("\\", "/").rstrip("/")
    if value.lower().startswith("//?/unc/"):
        value = "//" + value[8:]
    elif value.startswith("//?/"):
        value = value[4:]
    return value.lower() if re.match(r"^[a-zA-Z]:/", value) else value


def _cached_record(row):
    if row is None:
        return None
    try:
        data = json.loads(row[5])
        validate_record(data)
        return data
    except (ValueError, TypeError, RecursionError):
        # A broken cache entry is a miss. Reparse the log if it still exists.
        return None


def _merge_sessions(records, metadata):
    sessions, limits, warnings = {}, {}, Counter()
    for data in records:
        meta = data["meta"]
        sid = meta["id"]
        session = sessions.setdefault(sid, {**meta, **metadata.get(sid, {}), "events": {}})
        for e in data["events"]:
            session["events"][e["key"]] = e
        for key, limit in data["limits"].items():
            if key not in limits or limit["at"] > limits[key]["at"]:
                limits[key] = limit
        warnings.update(data["warnings"])
    # Keep views of the original dictionaries while replacing fork histories.
    # A grandchild still needs to exclude events inherited by its parent.
    original_keys = {sid: s["events"].keys() for sid, s in sessions.items()}
    for session in sessions.values():
        parent = session.get("parent")
        if parent in original_keys:
            session["events"] = {k: e for k, e in session["events"].items() if k not in original_keys[parent]}
        elif parent and session.get("created"):
            try:
                created = utc_time(session["created"])
                session["events"] = {k: e for k, e in session["events"].items() if utc_time(e["at"]) >= created}
            except ValueError:
                pass
            warnings["orphan_forks"] += 1
    return sessions, limits, warnings


def _flatten_events(sessions):
    project_cache, flat = {}, []
    for sid, session in sessions.items():
        for e in session["events"].values():
            project = e.get('project_root')
            if not project:
                cwd = e["cwd"] or session.get("cwd", "")
                if cwd not in project_cache:
                    project_cache[cwd] = project_path(cwd)
                project = project_cache[cwd]
            source = e.get('source', 'local')
            project_id = normalize_path(project)
            if source != 'local':
                project_id = source + ':' + project_id
            flat.append({**e, "session": sid, "title": session.get("title") or sid[:16],
                         "project": project_id, "project_path": project,
                         "project_name": project.replace("\\", "/").rstrip("/").split("/")[-1],
                         "source": source, "source_name": e.get('source_name', '本机'),
                         "account": session.get("account") or "unknown"})
    flat.sort(key=lambda e: (e["at"], e["session"], e["key"]))
    return flat


def _missing_projects(metadata, missing):
    missing_projects = {}
    for sid in missing:
        item = metadata[sid]
        project = item.get('project_root') or project_path(item.get('cwd'))
        source = item.get('source', 'local')
        key = (source + ':' if source != 'local' else '') + normalize_path(project)
        entry = missing_projects.setdefault(key, dict(id=key, name=project.replace('\\', '/').split('/')[-1],
            path=project, source=source, source_name=item.get('source_name', '本机'), sessions=0,
            metadata_tokens=0, token_records=0))
        entry['sessions'] += 1
        value = item.get('tokens_used')
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            entry['metadata_tokens'] += value
            entry['token_records'] += 1
    return list(missing_projects.values())


class UsageIndex:
    def __init__(self, roots, cache_path, remotes=None, remote_dir=None):
        self.roots = list(dict.fromkeys(Path(r).expanduser().resolve() for r in roots))
        self.remotes = remotes or []
        self.remote_dir = remote_dir
        self.cache_path = Path(cache_path)
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.cache_path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, root TEXT, "
                       "size INTEGER, mtime INTEGER, version INTEGER, payload TEXT)")

    def _local_records(self, paths, issues):
        records, changed, retained = [], 0, 0
        with closing(sqlite3.connect(self.cache_path)) as db, db:
            old = {r[0]: r for r in db.execute("SELECT path,root,size,mtime,version,payload FROM files")}
            for name, root in paths.items():
                try:
                    signature = log_signature(Path(name))
                    hit = old.get(name)
                    data = _cached_record(hit) if hit and hit[2:5] == signature else None
                    if data is None:
                        data = read_log(Path(name))
                        if hit and incomplete_log(data):
                            previous = _cached_record(hit)
                            if previous and previous['events']:
                                issues.append(f"日志暂时不可读：{Path(name).name}")
                                records.append(previous)
                                continue
                        db.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?)",
                                   (name, root, *signature, json.dumps(data)))
                        changed += 1
                    records.append(data)
                except (OSError, ValueError):
                    issues.append(f"日志暂时不可读：{Path(name).name}")
                    data = _cached_record(old.get(name))
                    if data is not None:
                        records.append(data)
            active_roots = {str(r) for r in self.roots}
            for name, row in old.items():
                if name not in paths and row[1] in active_roots and row[4] == CACHE_VERSION:
                    data = _cached_record(row)
                    if data is None:
                        issues.append(f"日志暂时不可读：{Path(name).name}")
                    else:
                        records.append(data)
                        retained += 1
        return records, changed, retained

    def _add_remotes(self, records, metadata, issues):
        remote_files, retained = 0, 0
        if self.remotes and self.remote_dir:
            for remote in self.remotes:
                if not remote['enabled']:
                    continue
                saved = read_snapshot(self.remote_dir, remote)
                source = 'ssh:' + remote['id']
                metadata.update({sid: {**item, 'source': source, 'source_name': remote['name']}
                                 for sid, item in saved.get('metadata', {}).items()})
                issues.extend(f"{remote['name']}：{error}" for error in saved.get('issues', []))
                for row in saved.get('files', {}).values():
                    data = row['data']
                    data['events'] = [{**e, 'source': source, 'source_name': remote['name']}
                                      for e in data['events']]
                    records.append(data)
                    remote_files += not row.get('retained', False)
                    retained += bool(row.get('retained'))
        return remote_files, retained

    def snapshot(self):
        started = time.monotonic()
        metadata, issues, paths = {}, [], {}
        for root in self.roots:
            meta, errors = read_metadata(root)
            metadata.update(meta)
            issues.extend(errors)
            if not root.is_dir():
                issues.append(f"数据目录不存在：{root}")
            for name in log_paths(root, meta):
                paths[normalize_path(name)] = str(root)
        records, changed, retained = self._local_records(paths, issues)
        remote_files, remote_retained = self._add_remotes(records, metadata, issues)
        sessions, limits, warnings = _merge_sessions(records, metadata)
        missing = metadata.keys() - sessions.keys()
        return {"events": _flatten_events(sessions), "limits": list(limits.values()),
                "missing_projects": _missing_projects(metadata, missing),
                "coverage": {"sources": [str(r) for r in self.roots], "files": len(paths) + remote_files,
                             "sessions": len(sessions), "metadata_sessions": len(metadata),
                             "missing_sessions": len(missing), "retained_files": retained + remote_retained,
                             "changed_files": changed, "warnings": dict(warnings), "issues": issues,
                             "scan_ms": round((time.monotonic() - started) * 1000)},
                "scanned_at": datetime.now(timezone.utc).isoformat()}
