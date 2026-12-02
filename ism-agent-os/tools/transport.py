"""Low-level HTTP REST transport for Frappe."""

from __future__ import annotations

import http.client
import json
import logging
import re
import select
import threading
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

from .config import IsmConfig

_DEFAULT_URLOPEN = urllib.request.urlopen
_LOGGER = logging.getLogger(__name__)
_MAX_POOL_PER_HOST = 8
_DEFAULT_MAX_RESPONSE_BYTES = 50 * 1024 * 1024
_METHOD_NAME_RE = re.compile(r"^[A-Za-z0-9_.]+$")
_SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_SENSITIVE_REDIRECT_HEADERS = frozenset({"authorization", "x-frappe-site-name"})


def _url_origin(url: str) -> tuple[str, str, int | None]:
	parsed = urllib.parse.urlsplit(url)
	scheme = parsed.scheme.lower()
	host = (parsed.hostname or "").lower()
	port = parsed.port
	if port is None:
		if scheme == "https":
			port = 443
		elif scheme == "http":
			port = 80
	return (scheme, host, port)


class _FrappeCrossOriginRedirectHandler(urllib.request.HTTPRedirectHandler):
	"""Strip Frappe auth and site headers when following a 3xx redirect to a different origin."""

	def redirect_request(
		self,
		req: urllib.request.Request,
		fp: Any,
		code: int,
		msg: str,
		headers: Any,
		newurl: str,
	) -> urllib.request.Request | None:
		new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
		if new_req is None:
			return None
		resolved_new = urllib.parse.urljoin(req.full_url, newurl)
		if _url_origin(req.full_url) != _url_origin(resolved_new):
			for hdr in list(new_req.headers.keys()):
				if hdr.lower() in _SENSITIVE_REDIRECT_HEADERS:
					new_req.headers.pop(hdr, None)
			for hdr in list(new_req.unredirected_hdrs.keys()):
				if hdr.lower() in _SENSITIVE_REDIRECT_HEADERS:
					new_req.unredirected_hdrs.pop(hdr, None)
		return new_req


class IsmApiError(Exception):
	"""Raised when Frappe returns an API or REST transport error."""

	def __init__(self, message: str, status_code: int = 500, details: Any = None) -> None:
		super().__init__(message)
		self.status_code = status_code
		self.details = details


class FrappeTransport:
	"""Handles authenticated requests over Frappe REST (/api/method/* and /api/resource/*)."""

	def __init__(self, config: IsmConfig) -> None:
		self.config = config
		self._pool_lock = threading.Lock()
		self._pool: dict[tuple[str, str, int], list[http.client.HTTPConnection]] = {}
		self._bytes_opener = urllib.request.build_opener(_FrappeCrossOriginRedirectHandler)

	def close(self) -> None:
		"""Close all pooled HTTP(S) keep-alive connections."""
		with self._pool_lock:
			conns = [c for bucket in self._pool.values() for c in bucket]
			self._pool.clear()
		for conn in conns:
			_close_connection_quietly(conn, "transport pool shutdown")

	def _acquire_connection(self, scheme: str, host: str, port: int) -> tuple[http.client.HTTPConnection, bool]:
		key = (scheme, host, port)
		while True:
			with self._pool_lock:
				bucket = self._pool.get(key)
				if not bucket:
					break
				conn = bucket.pop()
			conn.timeout = self.config.timeout
			if conn.sock is not None:
				try:
					conn.sock.settimeout(self.config.timeout)
				except OSError:
					_close_connection_quietly(conn, "stale pooled connection acquisition")
					continue
				if _is_pooled_socket_stale(conn):
					_close_connection_quietly(conn, "stale EOF pooled connection acquisition")
					continue
			return conn, True
		if scheme == "https":
			return http.client.HTTPSConnection(host, port, timeout=self.config.timeout), False
		return http.client.HTTPConnection(host, port, timeout=self.config.timeout), False

	def _release_connection(
		self,
		scheme: str,
		host: str,
		port: int,
		conn: http.client.HTTPConnection,
		reusable: bool,
	) -> None:
		if not reusable:
			_close_connection_quietly(conn, "non-reusable connection release")
			return
		key = (scheme, host, port)
		with self._pool_lock:
			bucket = self._pool.setdefault(key, [])
			if len(bucket) < _MAX_POOL_PER_HOST:
				bucket.append(conn)
				return
		_close_connection_quietly(conn, "full connection pool eviction")

	def call_rest_method(
		self,
		method: str,
		args: dict[str, Any],
		*,
		http_method: str = "POST",
		retryable: bool | None = None,
	) -> Any:
		"""Invoke a whitelisted Frappe method over POST or GET /api/method/{method}."""
		if not isinstance(method, str) or not _METHOD_NAME_RE.fullmatch(method) or ".." in method:
			raise IsmApiError(f"Invalid REST method path: {method!r}", status_code=400)
		verb = http_method.upper()
		if verb == "GET":
			query: dict[str, str] = {}
			for k, v in (args or {}).items():
				if v is None:
					continue
				if isinstance(v, bool):
					query[k] = "1" if v else "0"
				elif isinstance(v, (dict, list)):
					query[k] = json.dumps(v)
				else:
					query[k] = str(v)
			qs = urllib.parse.urlencode(query)
			url = f"{self.config.base_url}/api/method/{method}" + (f"?{qs}" if qs else "")
			res = self.request_json(url, "GET", retryable=True if retryable is None else retryable)
		else:
			res = self.request_json(f"{self.config.base_url}/api/method/{method}", "POST", args, retryable=retryable)
		if isinstance(res, dict) and "message" in res:
			return res["message"]
		return res

	def rest_list_documents(
		self,
		doctype: str,
		filters: Optional[dict[str, Any] | list[Any]] = None,
		fields: Optional[list[str]] = None,
		limit: int = 20,
		order_by: Optional[str] = None,
	) -> Any:
		"""Query a Frappe DocType list over GET /api/resource/{doctype}."""
		query: dict[str, str] = {"limit_page_length": str(limit)}
		if filters is not None:
			query["filters"] = json.dumps(filters)
		if fields is not None:
			query["fields"] = json.dumps(fields)
		if order_by:
			query["order_by"] = order_by
		encoded_dt = urllib.parse.quote(doctype, safe="")
		qs = urllib.parse.urlencode(query)
		res = self.request_json(f"{self.config.base_url}/api/resource/{encoded_dt}?{qs}", "GET")
		return res.get("data", res)

	def rest_get_document(self, doctype: str, name: str) -> Any:
		"""Fetch a single Frappe document over GET /api/resource/{doctype}/{name}."""
		url = f"{self.config.base_url}/api/resource/{_encode_part(doctype)}/{_encode_part(name)}"
		res = self.request_json(url, "GET")
		return res.get("data", res)

	def rest_create_document(self, doctype: str, data: dict[str, Any]) -> Any:
		"""Create a Frappe document over POST /api/resource/{doctype}."""
		url = f"{self.config.base_url}/api/resource/{_encode_part(doctype)}"
		res = self.request_json(url, "POST", data)
		return res.get("data", res)

	def rest_update_document(self, doctype: str, name: str, data: dict[str, Any]) -> Any:
		"""Update an existing Frappe document over PUT /api/resource/{doctype}/{name}."""
		url = f"{self.config.base_url}/api/resource/{_encode_part(doctype)}/{_encode_part(name)}"
		res = self.request_json(url, "PUT", data)
		return res.get("data", res)

	def request_json(
		self,
		url: str,
		http_method: str,
		body: dict[str, Any] | None = None,
		*,
		retryable: bool | None = None,
	) -> dict[str, Any]:
		"""Send an authenticated JSON request with safe keep-alive disconnect retry."""
		safe_url = _sanitize_url_for_log(url)
		try:
			parsed = urllib.parse.urlsplit(url)
		except ValueError as exc:
			raise IsmApiError(f"Unsupported or invalid request URL: {safe_url}", status_code=400) from exc
		scheme = parsed.scheme.lower()
		if (
			scheme not in ("http", "https")
			or not parsed.hostname
			or parsed.username is not None
			or parsed.password is not None
			or "@" in parsed.netloc
		):
			raise IsmApiError(f"Unsupported or invalid request URL: {safe_url}", status_code=400)

		headers = {
			"Accept": "application/json",
			"Content-Type": "application/json",
			"Connection": "keep-alive",
		}
		if self.config.auth_header:
			headers["Authorization"] = self.config.auth_header
		if self.config.site:
			headers["X-Frappe-Site-Name"] = self.config.site

		data = json.dumps(body).encode("utf-8") if body is not None else None
		verb = http_method.upper()
		is_retryable = verb in _SAFE_HTTP_METHODS if retryable is None else bool(retryable)
		use_pool = urllib.request.urlopen is _DEFAULT_URLOPEN

		if not use_pool:
			req = urllib.request.Request(url, data=data, headers=headers, method=http_method)
			max_attempts = 2 if is_retryable else 1
			for attempt in range(max_attempts):
				try:
					with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
						status = getattr(resp, "status", 200) or 200
						return _decode_json_body(resp.read(), status, safe_url)
				except http.client.RemoteDisconnected as exc:
					if attempt + 1 < max_attempts:
						continue
					raise IsmApiError(f"Connection closed by {safe_url}: {exc}", status_code=503) from exc
				except urllib.error.HTTPError as exc:
					raw_err = exc.read().decode("utf-8", errors="replace")
					raise IsmApiError(_format_http_error(exc.code, raw_err), status_code=exc.code, details=raw_err) from exc
				except urllib.error.URLError as exc:
					raise IsmApiError(f"Connection failed to {safe_url}: {exc.reason}", status_code=503) from exc
			return {}

		host = parsed.hostname or ""
		port = parsed.port or (443 if scheme == "https" else 80)
		path = parsed.path or "/"
		if parsed.query:
			path = f"{path}?{parsed.query}"

		for attempt in range(2):
			conn: http.client.HTTPConnection | None = None
			try:
				conn, _reused = self._acquire_connection(scheme, host, port)
				conn.request(http_method, path, body=data, headers=headers)
				resp = conn.getresponse()
				raw_bytes = resp.read()
				conn_hdr = (resp.getheader("Connection") or "").lower()
				reusable = (not resp.will_close) and (conn_hdr != "close")
				self._release_connection(scheme, host, port, conn, reusable=reusable)

				if resp.status >= 400:
					raw_err = raw_bytes.decode("utf-8", errors="replace")
					raise IsmApiError(_format_http_error(resp.status, raw_err), status_code=resp.status, details=raw_err)

				return _decode_json_body(raw_bytes, resp.status, safe_url)
			except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
				if conn is not None:
					self._release_connection(scheme, host, port, conn, reusable=False)
				# Option A: never retry non-idempotent POST/PUT on disconnect (fresh or reused),
				# since the server may have already committed the mutation before dropping.
				if attempt == 0 and is_retryable:
					continue
				raise IsmApiError(f"Connection closed by {safe_url}: {exc}", status_code=503) from exc
			except IsmApiError:
				raise
			except (OSError, http.client.HTTPException) as exc:
				if conn is not None:
					self._release_connection(scheme, host, port, conn, reusable=False)
				raise IsmApiError(f"Connection failed to {safe_url}: {exc}", status_code=503) from exc
		return {}

	def request_bytes(
		self,
		url: str,
		http_method: str = "GET",
		*,
		accept: str = "*/*",
		retryable: bool | None = None,
		max_bytes: int = _DEFAULT_MAX_RESPONSE_BYTES,
	) -> tuple[bytes, dict[str, str]]:
		"""Send an authenticated HTTP request returning raw bytes and lowercased response headers."""
		safe_url = _sanitize_url_for_log(url)
		cap = int(max_bytes)
		if cap <= 0:
			raise IsmApiError("Invalid max_bytes limit.", status_code=400)
		try:
			parsed = urllib.parse.urlsplit(url)
		except ValueError as exc:
			raise IsmApiError(f"Unsupported or invalid request URL: {safe_url}", status_code=400) from exc
		scheme = parsed.scheme.lower()
		if (
			scheme not in ("http", "https")
			or not parsed.hostname
			or parsed.username is not None
			or parsed.password is not None
			or "@" in parsed.netloc
		):
			raise IsmApiError(f"Unsupported or invalid request URL: {safe_url}", status_code=400)

		headers = {"Accept": accept}
		if self.config.auth_header:
			headers["Authorization"] = self.config.auth_header
		if self.config.site:
			headers["X-Frappe-Site-Name"] = self.config.site

		verb = http_method.upper()
		is_retryable = verb in _SAFE_HTTP_METHODS if retryable is None else bool(retryable)
		req = urllib.request.Request(url, headers=headers, method=verb)
		open_fn = self._bytes_opener.open if urllib.request.urlopen is _DEFAULT_URLOPEN else urllib.request.urlopen
		max_attempts = 2 if is_retryable else 1
		for attempt in range(max_attempts):
			try:
				with open_fn(req, timeout=self.config.timeout) as resp:
					raw_headers = {str(k).lower(): str(v) for k, v in (getattr(resp, "headers", None) or {}).items()}
					raw_bytes = resp.read(cap + 1)
					if len(raw_bytes) > cap:
						raise IsmApiError(
							f"Response from {safe_url} exceeded maximum size of {cap} bytes.",
							status_code=413,
						)
					return raw_bytes, raw_headers
			except IsmApiError:
				raise
			except (http.client.RemoteDisconnected, http.client.BadStatusLine, ConnectionResetError, BrokenPipeError) as exc:
				if attempt + 1 < max_attempts:
					continue
				raise IsmApiError(f"Connection closed by {safe_url}: {exc}", status_code=503) from exc
			except urllib.error.HTTPError as exc:
				raw_err = exc.read().decode("utf-8", errors="replace")
				raise IsmApiError(_format_http_error(exc.code, raw_err), status_code=exc.code, details=raw_err) from exc
			except urllib.error.URLError as exc:
				raise IsmApiError(f"Connection failed to {safe_url}: {exc.reason}", status_code=503) from exc
			except (TimeoutError, OSError, http.client.HTTPException) as exc:
				raise IsmApiError(f"Connection failed to {safe_url}: {exc}", status_code=503) from exc
		return b"", {}


def _is_pooled_socket_stale(conn: http.client.HTTPConnection) -> bool:
	"""Return True if an idle pooled socket is already readable/EOF or errored."""
	sock = getattr(conn, "sock", None)
	if sock is None:
		return False
	fileno = getattr(sock, "fileno", None)
	if not callable(fileno):
		return False
	try:
		fd = fileno()
		if not isinstance(fd, int) or fd < 0:
			return False
		readable, _, errored = select.select([sock], [], [sock], 0)
		return bool(readable or errored)
	except (OSError, ValueError):
		return True


def _close_connection_quietly(conn: http.client.HTTPConnection, context: str) -> None:
	"""Close an HTTPConnection, logging expected socket/HTTP cleanup errors."""
	try:
		conn.close()
	except (OSError, http.client.HTTPException) as exc:
		_LOGGER.debug("Failed to close HTTP connection during %s: %s", context, exc, exc_info=True)


def _encode_part(value: str) -> str:
	return urllib.parse.quote(value, safe="")


def _sanitize_url_for_log(url: str) -> str:
	"""Strip embedded userinfo, query parameters, and fragment from a URL for safe error messages."""
	try:
		parsed = urllib.parse.urlsplit(url)
	except ValueError:
		return "<invalid-url>"
	if not parsed.netloc:
		return urllib.parse.urlunsplit((parsed.scheme, "", parsed.path, "", ""))
	host_port = parsed.netloc.rsplit("@", 1)[-1]
	return urllib.parse.urlunsplit((parsed.scheme, host_port, parsed.path, "", ""))


def _decode_json_body(raw_bytes: bytes, status_code: int, safe_url: str) -> dict[str, Any]:
	"""Decode UTF-8 response bytes with replacement and parse JSON into an API error on failure."""
	raw = raw_bytes.decode("utf-8", errors="replace")
	if not raw:
		return {}
	try:
		return json.loads(raw)
	except json.JSONDecodeError as exc:
		raise IsmApiError(
			f"Invalid JSON response (HTTP {status_code}) from {safe_url}: {exc.msg}",
			status_code=status_code,
			details=raw,
		) from exc


def _extract_server_messages(server_messages: Any) -> list[str]:
	msgs = json.loads(server_messages) if isinstance(server_messages, str) else server_messages
	if not isinstance(msgs, list):
		return []
	extracted: list[str] = []
	for item in msgs:
		if isinstance(item, str):
			try:
				inner = json.loads(item)
			except json.JSONDecodeError:
				extracted.append(item)
			else:
				extracted.append(str(inner.get("message", item)) if isinstance(inner, dict) else str(inner))
		elif isinstance(item, dict):
			extracted.append(str(item.get("message", item)))
		else:
			extracted.append(str(item))
	return extracted


def _format_http_error(status_code: int, raw_body: str) -> str:
	try:
		parsed = json.loads(raw_body)
		if isinstance(parsed, dict):
			if parsed.get("_server_messages"):
				try:
					extracted = _extract_server_messages(parsed["_server_messages"])
				except (json.JSONDecodeError, TypeError, ValueError):
					extracted = []
				if extracted:
					return f"HTTP {status_code}: " + "; ".join(extracted)
			if parsed.get("exception"):
				return f"HTTP {status_code}: {parsed['exception']}"
			if parsed.get("message"):
				return f"HTTP {status_code}: {parsed['message']}"
	except (json.JSONDecodeError, TypeError, ValueError):
		pass
	return f"HTTP {status_code}: {raw_body[:300]}"
