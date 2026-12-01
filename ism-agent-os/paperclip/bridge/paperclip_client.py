"""Zero-dependency stdlib REST client for a local or remote Paperclip control plane."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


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
	) -> Any:
		url = f"{self.config.base_url}/{path.lstrip('/')}"
		if params:
			clean = {k: str(v) for k, v in params.items() if v is not None and str(v) != ""}
			if clean:
				url = f"{url}?{urllib.parse.urlencode(clean)}"

		data = json.dumps(body).encode("utf-8") if body is not None else None
		attempts = max(1, int(self.config.max_retries) + 1)
		last_exc: PaperclipApiError | None = None

		for attempt in range(attempts):
			req = urllib.request.Request(url, data=data, headers=self._headers(), method=method.upper())
			try:
				with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
					raw = resp.read().decode("utf-8", errors="replace").strip()
					return json.loads(raw) if raw else {}
			except urllib.error.HTTPError as exc:
				raw_err = exc.read().decode("utf-8", errors="replace").strip()
				details: Any = raw_err
				try:
					details = json.loads(raw_err) if raw_err else {}
				except json.JSONDecodeError:
					pass
				err = PaperclipApiError(
					f"Paperclip {method.upper()} {path} failed with HTTP {exc.code}: {raw_err[:240]}",
					status_code=exc.code,
					details=details,
				)
				# Never retry 409 Conflict (atomic checkout semantics) or other 4xx except 429
				if exc.code in (429, 500, 502, 503, 504) and attempt + 1 < attempts:
					last_exc = err
					time.sleep(0.25 * (2**attempt))
					continue
				raise err from exc
			except urllib.error.URLError as exc:
				err = PaperclipApiError(f"Paperclip connection error ({url}): {exc.reason}", status_code=0)
				if attempt + 1 < attempts:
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
		res = self.request("POST", f"/api/issues/{issue_id}/interactions", body=payload)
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
