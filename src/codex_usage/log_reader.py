"""Read Codex JSONL and metadata, never credentials or message bodies.

Only usage events, titles, paths and latest limit snapshots enter our cache.
This module also runs as a standalone script on SSH hosts. Use only the standard library.
"""
import hashlib
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                "output_tokens", "reasoning_output_tokens")
CACHE_VERSION = 3


def utc_time(value):
    if not isinstance(value, str):
        raise ValueError("Missing event timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def counts(raw):
    if not isinstance(raw, dict):
        raise ValueError("Invalid token usage")
    result = {}
    for key in TOKEN_FIELDS:
        value = raw.get(key, 0)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError("Invalid token count")
        result[key] = value
    return result


def project_path(cwd):
    """Collapse local subdirectories / Git worktrees to their primary repo."""
    if not cwd:
        return "未归属项目"
    path = Path(cwd)
    if path.is_dir():
        for candidate in (path, *path.parents):
            marker = candidate / ".git"
            if marker.is_dir():
                return str(candidate)
            if marker.is_file():
                try:
                    line = marker.read_text(encoding="utf-8").strip()
                    gitdir = (candidate / line.split(":", 1)[1].strip()).resolve()
                    common = gitdir / "commondir"
                    if common.is_file():
                        common_path = (gitdir / common.read_text().strip()).resolve()
                        if common_path.name == ".git":
                            return str(common_path.parent)
                except (OSError, ValueError, IndexError):
                    pass
                return str(candidate)
    return str(cwd)


def read_log(path):
    meta = {"id": path.stem, "cwd": "", "created": "", "parent": None}
    events, limits = [], {}
    warnings = Counter()
    previous, last_signature = None, None
    model, cwd = "unknown", ""
    with path.open("rb") as stream:
        for line in stream:
            # The writer may still be appending the final record.
            if not line.endswith(b"\n"):
                warnings["partial_lines"] += 1
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("payload"), dict):
                    continue
                payload = row["payload"]
                kind = row.get("type")
                if kind == "session_meta":
                    meta.update(id=payload.get("id") or meta["id"], cwd=payload.get("cwd") or "",
                                created=payload.get("timestamp") or row.get("timestamp") or "",
                                parent=payload.get("forked_from_id"))
                    cwd = meta["cwd"]
                    model = payload.get("model") or model
                    continue
                if kind == "turn_context":
                    model = payload.get("model") or model
                    cwd = payload.get("cwd") or cwd
                    continue
                if kind != "event_msg" or payload.get("type") != "token_count":
                    continue
                stamp = utc_time(row.get("timestamp")).isoformat()
                limit = payload.get("rate_limits")
                if isinstance(limit, dict):
                    limits[limit.get("limit_id") or "codex"] = {"at": stamp, **limit}
                info = payload.get("info")
                if not isinstance(info, dict):
                    continue
                total = counts(info["total_token_usage"]) if info.get("total_token_usage") else None
                last = counts(info["last_token_usage"]) if info.get("last_token_usage") else None
                if total is not None:
                    if previous == total:
                        continue
                    if previous is None:
                        delta = last or total
                        if last and total != last:
                            warnings["unobserved_prefixes"] += 1
                    elif all(total[k] >= previous[k] for k in TOKEN_FIELDS):
                        delta = {k: total[k] - previous[k] for k in TOKEN_FIELDS}
                    else:
                        delta = last or total
                        warnings["counter_resets"] += 1
                    previous = total
                elif last:
                    delta = last
                    warnings["last_only_events"] += 1
                else:
                    continue
                signature = json.dumps([stamp, total, last], sort_keys=True)
                if signature == last_signature:
                    continue
                last_signature = signature
                inp, out = delta["input_tokens"], delta["output_tokens"]
                if not inp and not out:
                    continue
                cached = min(inp, delta["cached_input_tokens"])
                write = min(inp - cached, delta["cache_write_input_tokens"])
                if cached != delta["cached_input_tokens"] or write != delta["cache_write_input_tokens"]:
                    warnings["inconsistent_counts"] += 1
                events.append({"key": hashlib.sha256(signature.encode()).hexdigest(), "at": stamp,
                               "model": model, "cwd": cwd, "input": inp, "cached": cached,
                               "write": write, "uncached": inp - cached - write, "output": out,
                               "reasoning": min(out, delta["reasoning_output_tokens"]), "total": inp + out,
                               "context_input": (last or delta)["input_tokens"]})
            except (ValueError, TypeError, KeyError, OverflowError):
                warnings["invalid_records"] += 1
    return {"meta": meta, "events": events, "limits": limits, "warnings": dict(warnings)}


def read_metadata(root):
    result, issues = {}, []
    index = root / "session_index.jsonl"
    if index.is_file():
        try:
            for line in index.open(encoding="utf-8"):
                try:
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("id"):
                        result[row["id"]] = {"title": row.get("thread_name") or row["id"]}
                except (ValueError, TypeError):
                    continue
        except OSError:
            issues.append("会话标题索引暂时无法读取")
    databases = sorted(root.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    if databases:
        try:
            db = sqlite3.connect(databases[0].as_uri() + "?mode=ro", uri=True, timeout=2)
            try:
                columns = {r[1] for r in db.execute("PRAGMA table_info(threads)")}
                wanted = [c for c in ("id", "title", "rollout_path", "cwd", "creator_account_id", "tokens_used") if c in columns]
                db.row_factory = sqlite3.Row
                for row in db.execute("SELECT " + ",".join(wanted) + " FROM threads"):
                    value = dict(row)
                    # Do not expose account identifiers; only an opaque local grouping key.
                    account = value.pop("creator_account_id", None)
                    value["account"] = hashlib.sha256(account.encode()).hexdigest()[:12] if account else "unknown"
                    result[value["id"]] = {**result.get(value["id"], {}), **value}
            finally:
                db.close()
        except (sqlite3.Error, OSError, ValueError):
            issues.append("会话数据库暂时不可读；仍可统计日志中的用量")
    return result, issues


def log_paths(root, metadata):
    """Include indexed rollouts outside the usual trees. Callers deduplicate by host path."""
    for name in ('sessions', 'archived_sessions'):
        for path in (root / name).rglob('*.jsonl'):
            yield str(path.resolve())
    for item in metadata.values():
        rollout = item.get('rollout_path')
        if rollout and Path(rollout).suffix == '.jsonl' and Path(rollout).is_file():
            yield str(Path(rollout).resolve())


def log_signature(path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, CACHE_VERSION
