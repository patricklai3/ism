"""Shared stdlib-only local state store for the ISM Frappe sidecar, CLI, and write-gate hook."""

from __future__ import annotations

import json
import os
import tempfile
import time
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

if os.name == "nt":
	import msvcrt
else:
	import fcntl

SIDECAR_ID = "ism-frappe-listener"
AGENT_ACTION_TTL_SECONDS = 30 * 86400
AGENT_ACTION_MAX_ENTRIES = 500
NONCE_MAX_ENTRIES = 1000
_LOCK_RETRY_SECONDS = 5.0
_LOCK_RETRY_SLEEP = 0.02


def resolve_sidecar_data_dir(data_dir: str | Path | None = None) -> Path:
	"""Resolve the persistent directory for sidecar state files."""
	if data_dir is not None and str(data_dir).strip():
		return Path(data_dir).expanduser().resolve()
	env_dir = os.environ.get("ISM_SIDECAR_DATA_DIR", "").strip()
	if env_dir:
		return Path(env_dir).expanduser().resolve()
	exec_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
	if exec_dir:
		return Path(exec_dir).expanduser().resolve()
	return (Path.home() / ".gemini" / "antigravity" / "sidecar_data" / SIDECAR_ID / "data").resolve()


@contextmanager
def _state_lock(base_dir: Path) -> Iterator[None]:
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


def _fresh_default(default: dict[str, Any]) -> dict[str, Any]:
	return json.loads(json.dumps(default))


def _read_json_unlocked(path: Path, default: dict[str, Any]) -> dict[str, Any]:
	if not path.is_file():
		return _fresh_default(default)
	try:
		raw = path.read_text(encoding="utf-8")
		parsed = json.loads(raw) if raw.strip() else None
	except (OSError, json.JSONDecodeError):
		return _fresh_default(default)
	if not isinstance(parsed, dict):
		return _fresh_default(default)
	return parsed


def _write_json_atomic_unlocked(path: Path, payload: dict[str, Any]) -> None:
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


def normalize_session_key(key: str) -> str:
	"""Normalize a session lookup key while preserving prefix casing."""
	return str(key or "").strip()


def _default_session_map() -> dict[str, Any]:
	return {"version": 1, "keys": {}, "updated_at": 0.0}


def bind_session(
	keys: Sequence[str],
	conversation_id: str,
	*,
	data_dir: str | Path | None = None,
) -> dict[str, Any]:
	"""Bind one or more job keys to ``conversation_id``, unifying any prior aliases."""
	conv_id = str(conversation_id or "").strip()
	clean_keys = list(dict.fromkeys(k for k in (normalize_session_key(x) for x in keys) if k))
	base_dir = resolve_sidecar_data_dir(data_dir)
	map_path = base_dir / "session_map.json"
	if not conv_id or not clean_keys:
		with _state_lock(base_dir):
			return _read_json_unlocked(map_path, _default_session_map())

	now_ts = time.time()
	with _state_lock(base_dir):
		store = _read_json_unlocked(map_path, _default_session_map())
		key_map = store.get("keys")
		if not isinstance(key_map, dict):
			key_map = {}

		old_conv_ids: set[str] = set()
		for k in clean_keys:
			existing = key_map.get(k)
			if isinstance(existing, dict):
				old_id = str(existing.get("conversation_id") or "").strip()
				if old_id and old_id != conv_id:
					old_conv_ids.add(old_id)

		if old_conv_ids:
			for existing_key, entry in list(key_map.items()):
				if isinstance(entry, dict) and str(entry.get("conversation_id") or "").strip() in old_conv_ids:
					key_map[existing_key] = {"conversation_id": conv_id, "updated_at": now_ts}

		for k in clean_keys:
			key_map[k] = {"conversation_id": conv_id, "updated_at": now_ts}

		store["version"] = 1
		store["keys"] = key_map
		store["updated_at"] = now_ts
		_write_json_atomic_unlocked(map_path, store)
		return store


def resolve_session(
	keys: Sequence[str],
	*,
	data_dir: str | Path | None = None,
) -> str | None:
	"""Return the first matching conversation_id for ``keys``, or None."""
	clean_keys = [k for k in (normalize_session_key(x) for x in keys) if k]
	if not clean_keys:
		return None
	base_dir = resolve_sidecar_data_dir(data_dir)
	map_path = base_dir / "session_map.json"
	with _state_lock(base_dir):
		store = _read_json_unlocked(map_path, _default_session_map())
		key_map = store.get("keys")
		if not isinstance(key_map, dict):
			return None
		for k in clean_keys:
			entry = key_map.get(k)
			if isinstance(entry, dict):
				conv_id = str(entry.get("conversation_id") or "").strip()
				if conv_id:
					return conv_id
	return None


def unbind_conversation(
	conversation_id: str,
	*,
	data_dir: str | Path | None = None,
) -> int:
	"""Remove all key mappings pointing to ``conversation_id`` and return removed count."""
	conv_id = str(conversation_id or "").strip()
	if not conv_id:
		return 0
	base_dir = resolve_sidecar_data_dir(data_dir)
	map_path = base_dir / "session_map.json"
	with _state_lock(base_dir):
		store = _read_json_unlocked(map_path, _default_session_map())
		key_map = store.get("keys")
		if not isinstance(key_map, dict):
			return 0
		to_delete = [
			k
			for k, entry in key_map.items()
			if isinstance(entry, dict) and str(entry.get("conversation_id") or "").strip() == conv_id
		]
		if not to_delete:
			return 0
		for k in to_delete:
			key_map.pop(k, None)
		store["version"] = 1
		store["keys"] = key_map
		store["updated_at"] = time.time()
		_write_json_atomic_unlocked(map_path, store)
		return len(to_delete)


def _default_agent_actions() -> dict[str, Any]:
	return {"version": 1, "actions": {}}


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
	now: float | None = None,
	data_dir: str | Path | None = None,
) -> None:
	"""Record an agent-created Shop Action Item ID to suppress self-trigger loops."""
	clean_name = str(action_name or "").strip()
	if not clean_name:
		return
	now_ts = float(now if now is not None else time.time())
	base_dir = resolve_sidecar_data_dir(data_dir)
	ledger_path = base_dir / "agent_created_actions.json"
	with _state_lock(base_dir):
		store = _read_json_unlocked(ledger_path, _default_agent_actions())
		raw_actions = store.get("actions")
		actions = dict(raw_actions) if isinstance(raw_actions, dict) else {}
		actions[clean_name] = {"created_at": now_ts, "fingerprint": fingerprint}
		store["version"] = 1
		store["actions"] = _prune_agent_actions(actions, now_ts)
		_write_json_atomic_unlocked(ledger_path, store)


def is_agent_created_action(
	action_name: str,
	*,
	now: float | None = None,
	data_dir: str | Path | None = None,
) -> bool:
	"""Return True if ``action_name`` was recorded by the agent within the active TTL."""
	clean_name = str(action_name or "").strip()
	if not clean_name:
		return False
	now_ts = float(now if now is not None else time.time())
	cutoff = now_ts - AGENT_ACTION_TTL_SECONDS
	base_dir = resolve_sidecar_data_dir(data_dir)
	ledger_path = base_dir / "agent_created_actions.json"
	with _state_lock(base_dir):
		store = _read_json_unlocked(ledger_path, _default_agent_actions())
		actions = store.get("actions")
		if not isinstance(actions, dict):
			return False
		entry = actions.get(clean_name)
		if not isinstance(entry, dict):
			return False
		try:
			return float(entry.get("created_at") or 0.0) >= cutoff
		except (TypeError, ValueError):
			return False


def _default_nonces() -> dict[str, Any]:
	return {"version": 1, "nonces": {}}


def _prune_nonces(nonces: dict[str, Any], now_ts: float) -> dict[str, dict[str, Any]]:
	valid: list[tuple[str, dict[str, Any]]] = []
	for nonce_id, entry in nonces.items():
		if not isinstance(nonce_id, str) or not nonce_id.strip() or not isinstance(entry, dict):
			continue
		try:
			expires_at = float(entry.get("expires_at") or 0.0)
			issued_at = float(entry.get("issued_at") or 0.0)
		except (TypeError, ValueError):
			continue
		if expires_at > now_ts:
			valid.append(
				(
					nonce_id.strip(),
					{
						"kind": str(entry.get("kind") or ""),
						"target_key": str(entry.get("target_key") or ""),
						"issued_at": issued_at,
						"expires_at": expires_at,
					},
				)
			)
	valid.sort(key=lambda pair: pair[1]["issued_at"], reverse=True)
	return dict(valid[:NONCE_MAX_ENTRIES])


def issue_event_nonce(
	kind: str,
	target_key: str,
	*,
	ttl_seconds: int = 86400,
	now: float | None = None,
	data_dir: str | Path | None = None,
) -> str:
	"""Mint and persist a short-lived UUID4 nonce for a sidecar-dispatched prompt."""
	now_ts = float(now if now is not None else time.time())
	event_id = str(uuid.uuid4())
	base_dir = resolve_sidecar_data_dir(data_dir)
	nonces_path = base_dir / "dispatched_nonces.json"
	with _state_lock(base_dir):
		store = _read_json_unlocked(nonces_path, _default_nonces())
		raw_nonces = store.get("nonces")
		nonces = dict(raw_nonces) if isinstance(raw_nonces, dict) else {}
		nonces[event_id] = {
			"kind": str(kind or ""),
			"target_key": str(target_key or ""),
			"issued_at": now_ts,
			"expires_at": now_ts + max(1, int(ttl_seconds)),
		}
		store["version"] = 1
		store["nonces"] = _prune_nonces(nonces, now_ts)
		_write_json_atomic_unlocked(nonces_path, store)
	return event_id


def verify_event_nonce(
	event_id: str,
	*,
	now: float | None = None,
	data_dir: str | Path | None = None,
) -> bool:
	"""Return True iff ``event_id`` exists in dispatched_nonces.json and has not expired."""
	clean_id = str(event_id or "").strip()
	if not clean_id:
		return False
	now_ts = float(now if now is not None else time.time())
	base_dir = resolve_sidecar_data_dir(data_dir)
	nonces_path = base_dir / "dispatched_nonces.json"
	with _state_lock(base_dir):
		store = _read_json_unlocked(nonces_path, _default_nonces())
		nonces = store.get("nonces")
		if not isinstance(nonces, dict):
			return False
		entry = nonces.get(clean_id)
		if not isinstance(entry, dict):
			return False
		try:
			return float(entry.get("expires_at") or 0.0) > now_ts
		except (TypeError, ValueError):
			return False


def _default_listener_state() -> dict[str, Any]:
	return {
		"version": 1,
		"initialized": False,
		"rebalance_initialized": False,
		"action_fingerprints": {},
		"rebalance_fingerprints": {},
		"last_morning_rebalance_date": "",
	}


def load_listener_state(*, data_dir: str | Path | None = None) -> dict[str, Any]:
	"""Load the persisted listener watermark and fingerprint state."""
	base_dir = resolve_sidecar_data_dir(data_dir)
	state_path = base_dir / "listener_state.json"
	with _state_lock(base_dir):
		raw = _read_json_unlocked(state_path, _default_listener_state())
	state = _default_listener_state()
	state["initialized"] = bool(raw.get("initialized", False))
	state["rebalance_initialized"] = bool(raw.get("rebalance_initialized", False))
	if isinstance(raw.get("action_fingerprints"), dict):
		state["action_fingerprints"] = {
			str(k): str(v) for k, v in raw["action_fingerprints"].items() if str(k).strip()
		}
	if isinstance(raw.get("rebalance_fingerprints"), dict):
		state["rebalance_fingerprints"] = {
			str(k): str(v) for k, v in raw["rebalance_fingerprints"].items() if str(k).strip()
		}
	state["last_morning_rebalance_date"] = str(raw.get("last_morning_rebalance_date") or "")
	return state


def save_listener_state(
	state: dict[str, Any],
	*,
	data_dir: str | Path | None = None,
) -> None:
	"""Atomically persist the listener watermark and fingerprint state."""
	base_dir = resolve_sidecar_data_dir(data_dir)
	state_path = base_dir / "listener_state.json"
	payload = {
		"version": 1,
		"initialized": bool(state.get("initialized", False)),
		"rebalance_initialized": bool(state.get("rebalance_initialized", False)),
		"action_fingerprints": dict(state.get("action_fingerprints") or {}),
		"rebalance_fingerprints": dict(state.get("rebalance_fingerprints") or {}),
		"last_morning_rebalance_date": str(state.get("last_morning_rebalance_date") or ""),
	}
	with _state_lock(base_dir):
		_write_json_atomic_unlocked(state_path, payload)
