"""Shared stdlib-only polling, fingerprinting, and atomic state primitives for ISM event bridges."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

if os.name == "nt":
	import msvcrt
else:
	import fcntl

AGENT_ACTION_TTL_SECONDS = 30 * 86400
AGENT_ACTION_MAX_ENTRIES = 500
MEDIA_CACHE_TTL_SECONDS = 7 * 86400
_LOCK_RETRY_SECONDS = 5.0
_LOCK_RETRY_SLEEP = 0.02


def resolve_bridge_data_dir(data_dir: str | Path | None = None) -> Path:
	"""Resolve the persistent directory for Paperclip bridge state files."""
	if data_dir is not None and str(data_dir).strip():
		return Path(data_dir).expanduser().resolve()
	env_dir = os.environ.get("ISM_BRIDGE_DATA_DIR", "").strip()
	if env_dir:
		return Path(env_dir).expanduser().resolve()
	return (Path(__file__).resolve().parent.parent / "paperclip" / ".runtime").resolve()


@contextmanager
def state_lock(base_dir: Path) -> Iterator[None]:
	"""Acquire an exclusive cross-platform file lock in ``base_dir``."""
	base_dir.mkdir(parents=True, exist_ok=True)
	lock_path = base_dir / ".state.lock"
	fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
	locked = False
	try:
		if os.name == "nt":
			deadline = time.monotonic() + _LOCK_RETRY_SECONDS
			while True:
				try:
					os.lseek(fd, 0, os.SEEK_SET)
					msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
					locked = True
					break
				except OSError:
					if time.monotonic() >= deadline:
						os.lseek(fd, 0, os.SEEK_SET)
						msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
						locked = True
						break
					time.sleep(_LOCK_RETRY_SLEEP)
		else:
			fcntl.flock(fd, fcntl.LOCK_EX)
			locked = True
		yield
	finally:
		if locked:
			try:
				if os.name == "nt":
					os.lseek(fd, 0, os.SEEK_SET)
					msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
				else:
					fcntl.flock(fd, fcntl.LOCK_UN)
			except OSError:
				pass
		os.close(fd)


def read_json_file(path: Path, default: dict[str, Any]) -> dict[str, Any]:
	"""Read a JSON object file or return a deep copy of ``default``."""
	if not path.is_file():
		return json.loads(json.dumps(default))
	try:
		raw = path.read_text(encoding="utf-8")
		parsed = json.loads(raw) if raw.strip() else None
	except (OSError, json.JSONDecodeError):
		return json.loads(json.dumps(default))
	if not isinstance(parsed, dict):
		return json.loads(json.dumps(default))
	return parsed


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
	"""Write a JSON object atomically using a temporary file and ``os.replace``."""
	path.parent.mkdir(parents=True, exist_ok=True)
	fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
	tmp_path = Path(tmp_name)
	try:
		with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
			json.dump(payload, fh, indent=2, sort_keys=True)
			fh.write("\n")
			fh.flush()
			os.fsync(fh.fileno())
		os.replace(tmp_path, path)
	except Exception:
		try:
			tmp_path.unlink(missing_ok=True)
		except OSError:
			pass
		raise


def parse_frappe_datetime(val: Any) -> datetime | None:
	if not isinstance(val, str):
		return None
	cleaned = val.strip()
	if not cleaned:
		return None
	if cleaned.endswith("Z"):
		cleaned = cleaned[:-1] + "+00:00"
	try:
		return datetime.fromisoformat(cleaned)
	except ValueError:
		for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
			try:
				return datetime.strptime(cleaned, fmt)
			except ValueError:
				continue
	return None


def is_action_snoozed(item: Mapping[str, Any], now: datetime) -> bool:
	snoozed_dt = parse_frappe_datetime(item.get("snoozed_until"))
	if snoozed_dt is None:
		return False
	if snoozed_dt.tzinfo is not None and now.tzinfo is None:
		return snoozed_dt > now.astimezone(snoozed_dt.tzinfo)
	if snoozed_dt.tzinfo is None and now.tzinfo is not None:
		return snoozed_dt > now.replace(tzinfo=None)
	return snoozed_dt > now


def compute_action_fingerprint(item: Mapping[str, Any]) -> str:
	"""Return a stable SHA-256 hash over semantic Shop Action Item fields."""
	payload = {
		"title": str(item.get("title") or ""),
		"priority": str(item.get("priority") or ""),
		"category": str(item.get("category") or ""),
		"details": str(item.get("details") or ""),
		"action_payload_json": item.get("action_payload_json") or "",
		"reference_doctype": str(item.get("reference_doctype") or ""),
		"reference_name": str(item.get("reference_name") or ""),
		"source": str(item.get("source") or ""),
	}
	encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def compute_signal_fingerprint(signal: Mapping[str, Any]) -> str:
	"""Return the server-provided signal fingerprint or a deterministic SHA-256 fallback."""
	existing = str(signal.get("fingerprint") or "").strip()
	if existing:
		return existing
	payload = {
		"signal_key": str(signal.get("signal_key") or ""),
		"signal_kind": str(signal.get("signal_kind") or ""),
		"origin": str(signal.get("origin") or ""),
		"delivery_mode": str(signal.get("delivery_mode") or ""),
		"owner_role": str(signal.get("owner_role") or ""),
		"parent_key": str(signal.get("parent_key") or ""),
		"title": str(signal.get("title") or ""),
		"details": str(signal.get("details") or ""),
		"priority": str(signal.get("priority") or ""),
		"category": str(signal.get("category") or ""),
		"reference_doctype": str(signal.get("reference_doctype") or ""),
		"reference_name": str(signal.get("reference_name") or ""),
		"action_item": str(signal.get("action_item") or ""),
		"board_event": str(signal.get("board_event") or ""),
		"media_refs": signal.get("media_refs") or [],
		"metadata": signal.get("metadata") or {},
	}
	encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def compute_rebalance_fingerprint(target_date: str, report: Mapping[str, Any]) -> str:
	"""Return a deterministic SHA-256 fingerprint for actionable rebalance changes and leave alerts."""
	changes = sorted(
		[
			{
				"schedule_entry": str(c.get("schedule_entry") or ""),
				"from_tech": str(c.get("from_tech") or ""),
				"to_tech": str(c.get("to_tech") or ""),
				"leave_conflict_resolved": bool(c.get("leave_conflict_resolved")),
			}
			for c in (report.get("changes") or [])
			if isinstance(c, Mapping)
		],
		key=lambda row: (row["schedule_entry"], row["from_tech"], row["to_tech"]),
	)
	leave_alerts = sorted(
		[
			{
				"schedule_entry": str(a.get("schedule_entry") or ""),
				"current_tech": str(a.get("current_tech") or ""),
				"reason": str(a.get("reason") or ""),
			}
			for a in (report.get("leave_conflict_alerts") or [])
			if isinstance(a, Mapping)
		],
		key=lambda row: (row["schedule_entry"], row["current_tech"], row["reason"]),
	)
	encoded = json.dumps(
		{"date": target_date, "changes": changes, "leave_conflict_alerts": leave_alerts},
		sort_keys=True,
		separators=(",", ":"),
	).encode("utf-8")
	return hashlib.sha256(encoded).hexdigest()


def _prune_agent_actions(actions: dict[str, Any], now_ts: float) -> dict[str, dict[str, Any]]:
	cutoff = now_ts - AGENT_ACTION_TTL_SECONDS
	valid: list[tuple[str, dict[str, Any]]] = []
	for name, entry in actions.items():
		if not isinstance(name, str) or not name.strip() or not isinstance(entry, dict):
			continue
		try:
			created_at = float(entry.get("created_at") or 0.0)
		except (TypeError, ValueError):
			continue
		if created_at >= cutoff:
			valid.append((name.strip(), {"created_at": created_at, "fingerprint": entry.get("fingerprint")}))
	valid.sort(key=lambda pair: pair[1]["created_at"], reverse=True)
	return dict(valid[:AGENT_ACTION_MAX_ENTRIES])


def record_agent_action(
	action_name: str,
	fingerprint: str | None = None,
	*,
	data_dir: str | Path | None = None,
) -> None:
	"""Record an agent-created Shop Action Item name to prevent feedback loops in the poller."""
	clean = str(action_name or "").strip()
	if not clean:
		return
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "agent_actions.json"
	now_ts = time.time()
	with state_lock(base_dir):
		store = read_json_file(path, {"version": 1, "actions": {}})
		actions = store.get("actions") if isinstance(store.get("actions"), dict) else {}
		actions[clean] = {"created_at": now_ts, "fingerprint": fingerprint}
		store["version"] = 1
		store["actions"] = _prune_agent_actions(actions, now_ts)
		write_json_atomic(path, store)


def is_agent_created_action(
	action_name: str,
	*,
	data_dir: str | Path | None = None,
) -> bool:
	clean = str(action_name or "").strip()
	if not clean:
		return False
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "agent_actions.json"
	with state_lock(base_dir):
		store = read_json_file(path, {"version": 1, "actions": {}})
		actions = store.get("actions") if isinstance(store.get("actions"), dict) else {}
		entry = actions.get(clean)
		if not isinstance(entry, dict):
			return False
		try:
			created_at = float(entry.get("created_at") or 0.0)
		except (TypeError, ValueError):
			return False
		return created_at >= (time.time() - AGENT_ACTION_TTL_SECONDS)


def bind_ticket(
	keys: Sequence[str],
	issue_id: str,
	*,
	assignee_agent_id: str = "",
	overwrite_existing: bool = True,
	data_dir: str | Path | None = None,
) -> dict[str, Any]:
	"""Bind canonical alias keys (e.g. SE:SE-1 and RO:RO-1) to a single Paperclip issue_id."""
	clean_issue = str(issue_id or "").strip()
	clean_keys = list(dict.fromkeys(str(k or "").strip() for k in keys if str(k or "").strip()))
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "ticket_map.json"
	if not clean_issue or not clean_keys:
		with state_lock(base_dir):
			return read_json_file(path, {"version": 1, "keys": {}, "updated_at": 0.0})

	now_ts = time.time()
	with state_lock(base_dir):
		store = read_json_file(path, {"version": 1, "keys": {}, "updated_at": 0.0})
		key_map = store.get("keys") if isinstance(store.get("keys"), dict) else {}

		if not overwrite_existing:
			for k in clean_keys:
				existing = key_map.get(k)
				if isinstance(existing, dict) and str(existing.get("issue_id") or "").strip():
					return store

		old_issues: set[str] = set()
		for k in clean_keys:
			existing = key_map.get(k)
			if isinstance(existing, dict):
				old_id = str(existing.get("issue_id") or "").strip()
				if old_id and old_id != clean_issue:
					old_issues.add(old_id)

		if old_issues:
			for existing_key, entry in list(key_map.items()):
				if isinstance(entry, dict) and str(entry.get("issue_id") or "").strip() in old_issues:
					key_map[existing_key] = {
						"issue_id": clean_issue,
						"assignee_agent_id": assignee_agent_id or str(entry.get("assignee_agent_id") or ""),
						"updated_at": now_ts,
					}

		for k in clean_keys:
			prev = key_map.get(k) if isinstance(key_map.get(k), dict) else {}
			key_map[k] = {
				"issue_id": clean_issue,
				"assignee_agent_id": assignee_agent_id or str(prev.get("assignee_agent_id") or ""),
				"updated_at": now_ts,
			}

		store["version"] = 1
		store["keys"] = key_map
		store["updated_at"] = now_ts
		write_json_atomic(path, store)
		return store


def resolve_ticket(
	keys: Sequence[str],
	*,
	data_dir: str | Path | None = None,
) -> tuple[str | None, str]:
	"""Return ``(issue_id, assignee_agent_id)`` for the first matching alias key, or ``(None, '')``."""
	clean_keys = [str(k or "").strip() for k in keys if str(k or "").strip()]
	if not clean_keys:
		return (None, "")
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "ticket_map.json"
	with state_lock(base_dir):
		store = read_json_file(path, {"version": 1, "keys": {}, "updated_at": 0.0})
		key_map = store.get("keys") if isinstance(store.get("keys"), dict) else {}
		for k in clean_keys:
			entry = key_map.get(k)
			if isinstance(entry, dict):
				issue_id = str(entry.get("issue_id") or "").strip()
				if issue_id:
					return (issue_id, str(entry.get("assignee_agent_id") or "").strip())
	return (None, "")


def unbind_ticket(
	keys: Sequence[str],
	*,
	data_dir: str | Path | None = None,
) -> None:
	"""Remove specific keys from ``ticket_map.json`` (e.g. before re-creating a re-triggered child signal)."""
	clean_keys = {str(k or "").strip() for k in keys if str(k or "").strip()}
	if not clean_keys:
		return
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "ticket_map.json"
	with state_lock(base_dir):
		store = read_json_file(path, {"version": 1, "keys": {}, "updated_at": 0.0})
		key_map = store.get("keys") if isinstance(store.get("keys"), dict) else {}
		changed = False
		for k in clean_keys:
			if k in key_map:
				key_map.pop(k, None)
				changed = True
		if changed:
			store["keys"] = key_map
			store["updated_at"] = time.time()
			write_json_atomic(path, store)


def prune_media_cache(
	*,
	data_dir: str | Path | None = None,
	media_root: str | Path | None = None,
	max_age_seconds: int = MEDIA_CACHE_TTL_SECONDS,
	now_ts: float | None = None,
) -> int:
	"""Remove downloaded tech media files older than ``max_age_seconds`` and prune empty directories."""
	root = Path(media_root).expanduser().resolve() if media_root is not None else (resolve_bridge_data_dir(data_dir) / "media")
	if not root.is_dir():
		return 0
	cutoff = (time.time() if now_ts is None else float(now_ts)) - max(0, int(max_age_seconds))
	removed = 0
	for cur_root, dirs, files in os.walk(root, topdown=False):
		root_path = Path(cur_root)
		for fname in files:
			fpath = root_path / fname
			try:
				if fpath.stat().st_mtime < cutoff:
					fpath.unlink(missing_ok=True)
					removed += 1
			except OSError:
				continue
		for dname in dirs:
			dpath = root_path / dname
			try:
				if not any(dpath.iterdir()):
					dpath.rmdir()
			except OSError:
				continue
	return removed


def load_poller_state(*, data_dir: str | Path | None = None) -> dict[str, Any]:
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "bridge_state.json"
	default = {
		"version": 2,
		"initialized": False,
		"action_fingerprints": {},
		"seeded_fingerprints": {},
		"active_signals": {},
		"suppressed_signals": {},
		"logged_comments": {},
		"closed_parents": {},
		"rebalance_initialized": False,
		"rebalance_fingerprints": {},
		"last_morning_rebalance_date": "",
		"pool_cursor": {},
	}
	with state_lock(base_dir):
		loaded = read_json_file(path, default)
		for key, val in default.items():
			if key not in loaded:
				loaded[key] = json.loads(json.dumps(val))
		return loaded


def save_poller_state(state: dict[str, Any], *, data_dir: str | Path | None = None) -> None:
	base_dir = resolve_bridge_data_dir(data_dir)
	path = base_dir / "bridge_state.json"
	with state_lock(base_dir):
		write_json_atomic(path, state)
