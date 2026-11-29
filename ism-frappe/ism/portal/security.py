# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt
from __future__ import annotations

import json
from typing import Any

__all__ = ["safe_json_for_script"]


def safe_json_for_script(payload: Any) -> str:
	"""Serialize JSON safely for inline <script> embedding."""
	raw = json.dumps(payload, default=str, ensure_ascii=False)
	for old, new in (("</", "<\\/"), ("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
		raw = raw.replace(old, new)
	return raw
