"""Zero-dependency stdlib REST client for a local or remote Paperclip control plane."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

_DEFAULT_URLOPEN = urllib.request.urlopen
_SAFE_RETRY_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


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


class _CrossOriginAuthStripRedirectHandler(urllib.request.HTTPRedirectHandler):
	"""Strip Authorization headers when following a 3xx redirect to a different origin."""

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
				if hdr.lower() == "authorization":
					new_req.headers.pop(hdr, None)
			for hdr in list(new_req.unredirected_hdrs.keys()):
				if hdr.lower() == "authorization":
					new_req.unredirected_hdrs.pop(hdr, None)
		return new_req


class PaperclipApiError(RuntimeError):
	"""Raised when a Paperclip REST API request fails."""

	def __init__(
		self,
		message: str,
		*,
		status_code: int = 0,
		details: Any = None,
	) -> None:
		super().__init__(message)
		self.status_code = status_code
		self.details = details


@dataclass(frozen=True)
class PaperclipConfig:
	"""Connection settings for Paperclip REST API (default http://localhost:3100)."""

	url: str = "http://localhost:3100"
	api_token: str = field(default="", repr=False)
	company_id: str = ""
	run_id: str = ""
	timeout: int = 20
	max_retries: int = 2

	@property
	def base_url(self) -> str:
		return self.url.rstrip("/")


class PaperclipClient:
	"""Minimal HTTP+JSON client for Paperclip companies, agents, issues, interactions, approvals, and wakeups."""

	def __init__(self, config: PaperclipConfig) -> None:
		self.config = config
		self._opener = urllib.request.build_opener(_CrossOriginAuthStripRedirectHandler)

	def _headers(self) -> dict[str, str]:
		headers = {
			"Accept": "application/json",
			"Content-Type": "application/json",
		}
		if self.config.api_token:
			headers["Authorization"] = f"Bearer {self.config.api_token}"
		if self.config.run_id:
			headers["X-Paperclip-Run-Id"] = self.config.run_id
		return headers

	def request(
		self,
		method: str,
		path: str,
		*,
		params: Mapping[str, Any] | None = None,
		body: Mapping[str, Any] | None = None,
		retryable: bool | None = None,
	) -> Any:
		url = f"{self.config.base_url}/{path.lstrip('/')}"
		if params:
			clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
			if clean:
				url = f"{url}?{urllib.parse.urlencode(clean)}"

		verb = method.upper()
		is_retryable = verb in _SAFE_RETRY_METHODS if retryable is None else bool(retryable)
		data = json.dumps(body).encode("utf-8") if body is not None else None
		attempts = max(1, int(self.config.max_retries) + 1) if is_retryable else 1
		open_fn = self._opener.open if urllib.request.urlopen is _DEFAULT_URLOPEN else urllib.request.urlopen
		last_exc: PaperclipApiError | None = None

		for attempt in range(attempts):
			req = urllib.request.Request(url, data=data, headers=self._headers(), method=verb)
			try:
				with open_fn(req, timeout=self.config.timeout) as resp:
					status = getattr(resp, "status", 200) or 200
					raw = resp.read().decode("utf-8", errors="replace").strip()
					try:
						return json.loads(raw) if raw else {}
					except json.JSONDecodeError as exc:
						err = PaperclipApiError(
							f"Paperclip {verb} {path} returned invalid JSON: {raw[:240]}",
							status_code=status,
						)
						if is_retryable and attempt + 1 < attempts:
							last_exc = err
							time.sleep(0.25 * (2**attempt))
							continue
						raise err from exc
			except urllib.error.HTTPError as exc:
				raw_err = exc.read().decode("utf-8", errors="replace").strip()
				details: Any = raw_err
				try:
					details = json.loads(raw_err) if raw_err else {}
				except json.JSONDecodeError:
					pass
				err = PaperclipApiError(
					f"Paperclip {verb} {path} failed with HTTP {exc.code}: {raw_err[:240]}",
					status_code=exc.code,
					details=details,
				)
				# Never retry 409 Conflict (atomic checkout semantics) or other 4xx except 429
				if is_retryable and exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
					last_exc = err
					time.sleep(0.25 * (2**attempt))
					continue
				raise err from exc
			except urllib.error.URLError as exc:
				err = PaperclipApiError(f"Paperclip connection error ({url}): {exc.reason}", status_code=0)
				if is_retryable and attempt + 1 < attempts:
					last_exc = err
					time.sleep(0.25 * (2**attempt))
					continue
				raise err from exc
			except (TimeoutError, OSError, http.client.HTTPException) as exc:
				err = PaperclipApiError(f"Paperclip transport error ({url}): {exc}", status_code=0)
				if is_retryable and attempt + 1 < attempts:
					last_exc = err
					time.sleep(0.25 * (2**attempt))
					continue
				raise err from exc

		if last_exc is not None:
			raise last_exc
		return {}

	def health(self) -> Any:
		return self.request("GET", "/api/health")

	def list_companies(self) -> list[dict[str, Any]]:
		res = self.request("GET", "/api/companies")
		return _unwrap_list(res)

	def create_company(self, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("POST", "/api/companies", body=payload)
		return _unwrap_obj(res)

	def get_company(self, company_id: str) -> dict[str, Any]:
		res = self.request("GET", f"/api/companies/{company_id}")
		return _unwrap_obj(res)

	def list_agents(self, company_id: str) -> list[dict[str, Any]]:
		res = self.request("GET", f"/api/companies/{company_id}/agents")
		return _unwrap_list(res)

	def create_agent(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("POST", f"/api/companies/{company_id}/agents", body=payload)
		return _unwrap_obj(res)

	def update_agent(self, agent_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("PATCH", f"/api/agents/{agent_id}", body=payload)
		return _unwrap_obj(res)

	def list_issues(
		self,
		company_id: str,
		*,
		status: str | None = None,
		parent_id: str | None = None,
	) -> list[dict[str, Any]]:
		res = self.request(
			"GET",
			f"/api/companies/{company_id}/issues",
			params={"status": status, "parentId": parent_id},
		)
		return _unwrap_list(res)

	def get_issue(self, issue_id: str) -> dict[str, Any]:
		res = self.request("GET", f"/api/issues/{issue_id}")
		return _unwrap_obj(res)

	def create_issue(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("POST", f"/api/companies/{company_id}/issues", body=payload)
		return _unwrap_obj(res)

	def update_issue(self, issue_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("PATCH", f"/api/issues/{issue_id}", body=payload)
		return _unwrap_obj(res)

	def add_comment(self, issue_id: str, body: str, metadata: Mapping[str, Any] | None = None) -> dict[str, Any]:
		payload: dict[str, Any] = {"body": body}
		if metadata:
			payload["metadata"] = dict(metadata)
		res = self.request("POST", f"/api/issues/{issue_id}/comments", body=payload)
		return _unwrap_obj(res)

	def create_interaction(self, issue_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		has_idempotency_key = bool(str(payload.get("idempotencyKey") or "").strip())
		res = self.request(
			"POST",
			f"/api/issues/{issue_id}/interactions",
			body=payload,
			retryable=has_idempotency_key,
		)
		return _unwrap_obj(res)

	def create_approval(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("POST", f"/api/companies/{company_id}/approvals", body=payload)
		return _unwrap_obj(res)

	def list_company_skills(self, company_id: str) -> list[dict[str, Any]]:
		res = self.request("GET", f"/api/companies/{company_id}/skills")
		return _unwrap_list(res)

	def get_company_skill_file(self, company_id: str, skill_id: str, path: str = "SKILL.md") -> dict[str, Any]:
		res = self.request(
			"GET",
			f"/api/companies/{company_id}/skills/{skill_id}/files",
			params={"path": path},
		)
		return _unwrap_obj(res)

	def create_company_skill(self, company_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
		res = self.request("POST", f"/api/companies/{company_id}/skills", body=payload)
		return _unwrap_obj(res)

	def update_company_skill(
		self,
		company_id: str,
		skill_id: str,
		payload: Mapping[str, Any],
	) -> dict[str, Any]:
		res = self.request("PATCH", f"/api/companies/{company_id}/skills/{skill_id}", body=payload)
		return _unwrap_obj(res)

	def update_company_skill_file(
		self,
		company_id: str,
		skill_id: str,
		path: str,
		content: str,
	) -> dict[str, Any]:
		res = self.request(
			"PATCH",
			f"/api/companies/{company_id}/skills/{skill_id}/files",
			body={"path": path, "content": content},
		)
		return _unwrap_obj(res)

	def get_agent_skills(self, agent_id: str) -> dict[str, Any]:
		res = self.request("GET", f"/api/agents/{agent_id}/skills")
		return _unwrap_obj(res)

	def sync_agent_skills(
		self,
		agent_id: str,
		desired_skills: list[str],
		*,
		mode: str = "replace",
	) -> dict[str, Any]:
		res = self.request(
			"POST",
			f"/api/agents/{agent_id}/skills/sync",
			body={"mode": mode, "desiredSkills": list(desired_skills)},
		)
		return _unwrap_obj(res)

	def wake_agent(
		self,
		agent_id: str,
		*,
		wake_reason: str,
		issue_id: str | None = None,
		context: Mapping[str, Any] | None = None,
	) -> dict[str, Any]:
		payload: dict[str, Any] = {
			"source": "on_demand",
			"triggerDetail": "external_bridge",
			"reason": wake_reason,
		}
		if issue_id:
			payload["issueId"] = issue_id
		if context:
			payload["payload"] = dict(context)
		try:
			res = self.request("POST", f"/api/agents/{agent_id}/wakeup", body=payload)
			return _unwrap_obj(res)
		except PaperclipApiError as exc:
			if exc.status_code == 404:
				res = self.request("POST", f"/api/agents/{agent_id}/heartbeat/invoke", body=payload)
				return _unwrap_obj(res)
			raise


def _unwrap_list(res: Any) -> list[dict[str, Any]]:
	if isinstance(res, list):
		return [r for r in res if isinstance(r, dict)]
	if isinstance(res, dict):
		for key in ("data", "items", "companies", "agents", "issues", "skills"):
			val = res.get(key)
			if isinstance(val, list):
				return [r for r in val if isinstance(r, dict)]
	return []


def _unwrap_obj(res: Any) -> dict[str, Any]:
	if isinstance(res, dict):
		for key in ("data", "company", "agent", "issue", "comment", "interaction", "approval", "skill"):
			val = res.get(key)
			if isinstance(val, dict):
				return val
		return res
	return {}
