#!/usr/bin/env python3
"""Cross-platform installer for registering the ism-frappe-listener Antigravity sidecar."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

SIDECAR_ID = "ism-frappe-listener"


def _repo_agent_os_root() -> Path:
	return Path(__file__).resolve().parents[1]


def _default_config_dir() -> Path:
	return (Path.home() / ".gemini" / "config").resolve()


def _read_json_dict(path: Path) -> dict[str, Any]:
	if not path.is_file():
		return {}
	raw = path.read_text(encoding="utf-8")
	if not raw.strip():
		return {}
	data = json.loads(raw)
	if not isinstance(data, dict):
		raise TypeError(f"Expected JSON object in {path}")
	return data


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
	tmp_path = Path(tmp_name)
	try:
		with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
			json.dump(payload, fh, indent=2)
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


def build_sidecar_manifest(
	*,
	agent_os_root: Path,
	env_file: Path,
	python_exe: str = "python",
) -> dict[str, Any]:
	"""Build the sidecar.json manifest pointing directly at the repository listener.py."""
	listener_py = (agent_os_root / "sidecars" / SIDECAR_ID / "listener.py").resolve()
	return {
		"display_name": "ISM Frappe Action & Rebalance Listener",
		"description": "Zero-idle-token poller waking ISM Agent OS on Shop Action Items, technician leave conflicts, and day rebalance skew.",
		"command": python_exe,
		"args": [str(listener_py)],
		"restart_policy": "always",
		"env": {
			"PYTHONUNBUFFERED": "1",
			"ISM_AGENT_OS_ROOT": str(agent_os_root.resolve()),
			"ISM_ENV_FILE": str(env_file.resolve()),
		},
	}


def install_sidecar(
	*,
	config_dir: Path,
	project_id: str | None = None,
	env_file: Path | None = None,
	python_exe: str = "python",
	enable: bool = True,
	agent_os_root: Path | None = None,
) -> tuple[Path, Path]:
	"""Install sidecar.json and merge sidecars[SIDECAR_ID] into config.json safely."""
	root = (agent_os_root or _repo_agent_os_root()).resolve()
	resolved_env = (env_file or (root / ".env")).resolve()
	sidecar_dir = config_dir / "sidecars" / SIDECAR_ID
	manifest_path = sidecar_dir / "sidecar.json"
	config_path = config_dir / "config.json"

	config = _read_json_dict(config_path)
	sidecars = config.get("sidecars")
	if not isinstance(sidecars, dict):
		sidecars = {}
	existing = sidecars.get(SIDECAR_ID)
	entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}

	clean_project = (project_id or "").strip()
	if clean_project:
		entry["projectId"] = clean_project
	elif enable and not str(entry.get("projectId") or "").strip():
		raise ValueError("Provide --project-id <UUID> when enabling the sidecar for the first time.")

	entry["enabled"] = bool(enable)
	entry["schemaVersion"] = 1
	sidecars[SIDECAR_ID] = entry
	config["sidecars"] = sidecars

	manifest = build_sidecar_manifest(
		agent_os_root=root,
		env_file=resolved_env,
		python_exe=python_exe,
	)
	_write_json_atomic(manifest_path, manifest)
	_write_json_atomic(config_path, config)
	return manifest_path, config_path


def disable_sidecar(*, config_dir: Path) -> Path:
	"""Disable ism-frappe-listener in config.json without removing other settings."""
	config_path = config_dir / "config.json"
	config = _read_json_dict(config_path)
	sidecars = config.get("sidecars")
	if not isinstance(sidecars, dict):
		sidecars = {}
	existing = sidecars.get(SIDECAR_ID)
	entry: dict[str, Any] = dict(existing) if isinstance(existing, dict) else {}
	entry["enabled"] = False
	entry.setdefault("schemaVersion", 1)
	sidecars[SIDECAR_ID] = entry
	config["sidecars"] = sidecars
	_write_json_atomic(config_path, config)
	return config_path


def get_sidecar_status(*, config_dir: Path) -> dict[str, Any]:
	"""Inspect current sidecar.json and config.json registration state."""
	manifest_path = config_dir / "sidecars" / SIDECAR_ID / "sidecar.json"
	config_path = config_dir / "config.json"
	config = _read_json_dict(config_path)
	sidecars = config.get("sidecars") if isinstance(config.get("sidecars"), dict) else {}
	return {
		"sidecar_id": SIDECAR_ID,
		"manifest_path": str(manifest_path),
		"manifest_exists": manifest_path.is_file(),
		"config_path": str(config_path),
		"config_entry": sidecars.get(SIDECAR_ID),
	}


def _build_parser() -> argparse.ArgumentParser:
	parser = argparse.ArgumentParser(description="Install or manage the ISM Frappe Antigravity sidecar.")
	parser.add_argument("--project-id", default=None, help="Antigravity projectId UUID for ism-agent-os")
	parser.add_argument("--env-file", default=None, help="Path to ism-agent-os .env file")
	parser.add_argument("--python", default="python", help="Python executable for sidecar.json command")
	parser.add_argument("--config-dir", default=None, help="Override ~/.gemini/config directory")
	group = parser.add_mutually_exclusive_group()
	group.add_argument("--enable", action="store_true", help="Enable the sidecar in config.json (default)")
	group.add_argument("--disable", action="store_true", help="Disable the sidecar in config.json")
	group.add_argument("--status", action="store_true", help="Print current sidecar registration status")
	return parser


def main(argv: Sequence[str] | None = None) -> int:
	args = _build_parser().parse_args(list(argv) if argv is not None else None)
	config_dir = Path(args.config_dir).expanduser().resolve() if args.config_dir else _default_config_dir()

	if args.status:
		print(json.dumps(get_sidecar_status(config_dir=config_dir), indent=2))
		return 0

	if args.disable:
		config_path = disable_sidecar(config_dir=config_dir)
		print(f"Disabled {SIDECAR_ID} in {config_path}")
		return 0

	env_path = Path(args.env_file).expanduser().resolve() if args.env_file else None
	try:
		manifest_path, config_path = install_sidecar(
			config_dir=config_dir,
			project_id=args.project_id,
			env_file=env_path,
			python_exe=args.python,
			enable=True,
		)
	except (TypeError, ValueError) as exc:
		print(f"Error: {exc}", file=sys.stderr)
		return 1

	root = _repo_agent_os_root()
	print(f"Installed sidecar manifest: {manifest_path}")
	print(f"Updated Antigravity config: {config_path}")
	print("Verification:")
	print(f"  1. Dry-run once: python {root / 'sidecars' / SIDECAR_ID / 'listener.py'} --once --dry-run")
	print(
		f"  2. Reload Antigravity App and inspect logs under: "
		f"{Path.home() / '.gemini' / 'antigravity' / 'sidecar_data' / SIDECAR_ID / 'logs'}"
	)
	return 0


if __name__ == "__main__":
	sys.exit(main())
