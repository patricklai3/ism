"""Pure-Python technician assignment optimizer & day rebalancer for ISM Agent OS.

Owns the rolling leave-normalized FRT fairness ledger, 4-stage multi-objective scorer
(Hard Gate -> Sticky Continuity -> Role/Tier Stratification -> Blended Cost with Waiter P80 risk),
leave-conflict detection/alerting, and day rebalancing simulation.
Zero Frappe server or third-party dependencies.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

DEFAULT_ASSIGNMENT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "rules" / "technician_assignment.json"

VALID_POLICY_MODES: tuple[str, ...] = ("Tiered Waterfall", "Equal Balance", "Weighted Share")
DAY_NAMES: tuple[str, ...] = (
	"Monday",
	"Tuesday",
	"Wednesday",
	"Thursday",
	"Friday",
	"Saturday",
	"Sunday",
)
INACTIVE_WORK_STATUSES: frozenset[str] = frozenset({"Cancelled", "No Show"})
REBALANCEABLE_STATUSES: frozenset[str] = frozenset({"Draft", "Scheduled", "Confirmed"})
Z_80 = 0.8416212335729143


@dataclass(frozen=True)
class TechnicianAssignmentConfig:
	"""Editable technician assignment policy & weights loaded from rules/technician_assignment.json."""

	assignment_policy_mode: str = "Tiered Waterfall"
	fairness_window_days: int = 7
	tier_spillover_threshold_pct: float = 85.0
	auto_rebalance_skew_threshold_pct: float = 25.0
	fairness_weight: float = 0.55
	skill_conservation_weight: float = 0.25
	skill_preference_weight: float = 0.12
	schedule_packing_weight: float = 0.08
	default_sigma: float = 0.25

	def validate(self) -> None:
		if self.assignment_policy_mode not in VALID_POLICY_MODES:
			raise ValueError(
				f"assignment_policy_mode must be one of {VALID_POLICY_MODES}, got {self.assignment_policy_mode!r}."
			)
		if self.fairness_window_days < 1 or self.fairness_window_days > 30:
			raise ValueError("fairness_window_days must be between 1 and 30.")
		if not (0.0 <= self.tier_spillover_threshold_pct <= 100.0):
			raise ValueError("tier_spillover_threshold_pct must be between 0 and 100.")
		if not (0.0 <= self.auto_rebalance_skew_threshold_pct <= 100.0):
			raise ValueError("auto_rebalance_skew_threshold_pct must be between 0 and 100.")
		for name, val in (
			("fairness_weight", self.fairness_weight),
			("skill_conservation_weight", self.skill_conservation_weight),
			("skill_preference_weight", self.skill_preference_weight),
			("schedule_packing_weight", self.schedule_packing_weight),
		):
			if val < 0.0:
				raise ValueError(f"{name} must be >= 0.")
		if not (0.01 <= self.default_sigma <= 2.0):
			raise ValueError("default_sigma must be between 0.01 and 2.0.")


def load_technician_assignment_config(
	path: str | Path | None = None,
) -> TechnicianAssignmentConfig:
	"""Load and validate TechnicianAssignmentConfig from JSON (defaults to rules/technician_assignment.json)."""
	cfg_path = Path(path) if path is not None else DEFAULT_ASSIGNMENT_CONFIG_PATH
	if not cfg_path.is_file():
		cfg = TechnicianAssignmentConfig()
		cfg.validate()
		return cfg

	raw = json.loads(cfg_path.read_text(encoding="utf-8"))
	if not isinstance(raw, dict):
		raise TypeError(f"Technician assignment config must be a JSON object: {cfg_path}")

	cfg = TechnicianAssignmentConfig(
		assignment_policy_mode=str(raw.get("assignment_policy_mode", "Tiered Waterfall")),
		fairness_window_days=int(raw.get("fairness_window_days", 7)),
		tier_spillover_threshold_pct=float(raw.get("tier_spillover_threshold_pct", 85.0)),
		auto_rebalance_skew_threshold_pct=float(raw.get("auto_rebalance_skew_threshold_pct", 25.0)),
		fairness_weight=float(raw.get("fairness_weight", 0.55)),
		skill_conservation_weight=float(raw.get("skill_conservation_weight", 0.25)),
		skill_preference_weight=float(raw.get("skill_preference_weight", 0.12)),
		schedule_packing_weight=float(raw.get("schedule_packing_weight", 0.08)),
		default_sigma=float(raw.get("default_sigma", 0.25)),
	)
	cfg.validate()
	return cfg


# --- Primitive Date / Time / Shift / Leave Helpers ---


def _flt(val: Any, default: float = 0.0) -> float:
	if val is None or val == "":
		return default
	try:
		return float(val)
	except (TypeError, ValueError):
		return default


def _cint(val: Any, default: int = 0) -> int:
	if val is None or val == "":
		return default
	if isinstance(val, bool):
		return 1 if val else 0
	try:
		return int(float(val))
	except (TypeError, ValueError):
		return default


def _parse_date(val: Any) -> date:
	if isinstance(val, datetime):
		return val.date()
	if isinstance(val, date):
		return val
	text = str(val or "").strip()[:10]
	return date.fromisoformat(text)


def _parse_td(val: Any) -> timedelta | None:
	if val is None or val == "":
		return None
	if isinstance(val, timedelta):
		return val
	if isinstance(val, time):
		return timedelta(hours=val.hour, minutes=val.minute, seconds=val.second)
	text = str(val).strip()
	if not text:
		return None
	parts = text.split(":")
	if len(parts) < 2:
		return None
	h = int(parts[0])
	m = int(parts[1])
	s = int(float(parts[2])) if len(parts) >= 3 else 0
	return timedelta(hours=h, minutes=m, seconds=s)


def _fmt_td(td: timedelta) -> str:
	total_secs = max(0, round(td.total_seconds()))
	h = total_secs // 3600
	m = (total_secs % 3600) // 60
	s = total_secs % 60
	return f"{h:02d}:{m:02d}:{s:02d}"


def _td_to_time(td: timedelta) -> time:
	total_secs = max(0, round(td.total_seconds()))
	total_secs = min(total_secs, 23 * 3600 + 59 * 60 + 59)
	h = total_secs // 3600
	m = (total_secs % 3600) // 60
	s = total_secs % 60
	return time(hour=h, minute=m, second=s)


def _extract_shop_hours(shop_hours: Mapping[str, Any] | None) -> dict[str, Any]:
	sh = shop_hours or {}
	op_start = _parse_td(sh.get("operating_hours_start")) or timedelta(hours=8)
	op_end = _parse_td(sh.get("operating_hours_end")) or timedelta(hours=17)
	if op_end <= op_start:
		op_start, op_end = timedelta(hours=8), timedelta(hours=17)
	b_start = _parse_td(sh.get("break_start"))
	b_end = _parse_td(sh.get("break_end"))
	if b_start is not None and b_end is not None:
		if not (op_start < b_start < b_end < op_end):
			b_start, b_end = None, None
	else:
		b_start, b_end = None, None
	holidays = frozenset(str(d).strip()[:10] for d in (sh.get("holiday_dates") or ()) if str(d or "").strip())
	return {
		"op_start": op_start,
		"op_end": op_end,
		"break_start": b_start,
		"break_end": b_end,
		"holiday_dates": holidays,
	}


def calculate_working_span(
	scheduled_date: str | date,
	scheduled_time: str | timedelta,
	duration_minutes: float,
	shop_hours: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
	"""Calculate break-aware, holiday-aware multi-day working segments mirroring ism/scheduling/time_utils.py."""
	sh = _extract_shop_hours(shop_hours)
	op_start: timedelta = sh["op_start"]
	op_end: timedelta = sh["op_end"]
	b_start: timedelta | None = sh["break_start"]
	b_end: timedelta | None = sh["break_end"]
	holidays: frozenset[str] = sh["holiday_dates"]

	cur_date = _parse_date(scheduled_date)
	cur_time = _parse_td(scheduled_time) or op_start
	remaining_secs = max(0.0, float(duration_minutes or 0) * 60.0)
	segments: list[dict[str, Any]] = []

	def _is_hol(d: date) -> bool:
		return d.isoformat() in holidays

	# Advance if starting on holiday or past op_end
	safety = 0
	while safety < 60 and (_is_hol(cur_date) or cur_time >= op_end):
		cur_date += timedelta(days=1)
		cur_time = op_start
		safety += 1

	cur_time = max(cur_time, op_start)
	if b_start is not None and b_end is not None and b_start <= cur_time < b_end:
		cur_time = b_end

	if remaining_secs <= 0:
		return {
			"completion_date": cur_date.isoformat(),
			"completion_time": _fmt_td(cur_time),
			"segments": [
				{
					"date": cur_date.isoformat(),
					"start_time": _fmt_td(cur_time),
					"end_time": _fmt_td(cur_time),
					"minutes": 0.0,
				}
			],
		}

	days_checked = 0
	while remaining_secs > 1e-6 and days_checked < 60:
		if _is_hol(cur_date):
			cur_date += timedelta(days=1)
			cur_time = op_start
			days_checked += 1
			continue

		if b_start is not None and b_end is not None:
			day_windows = [(op_start, b_start), (b_end, op_end)]
		else:
			day_windows = [(op_start, op_end)]

		for w_start, w_end in day_windows:
			if remaining_secs <= 1e-6:
				break
			if cur_time >= w_end:
				continue
			seg_start = max(cur_time, w_start)
			avail = (w_end - seg_start).total_seconds()
			if avail <= 0:
				continue
			used = min(remaining_secs, avail)
			seg_end = seg_start + timedelta(seconds=used)
			segments.append(
				{
					"date": cur_date.isoformat(),
					"start_time": _fmt_td(seg_start),
					"end_time": _fmt_td(seg_end),
					"minutes": round(used / 60.0, 4),
				}
			)
			remaining_secs -= used
			cur_time = seg_end

		if remaining_secs > 1e-6:
			cur_date += timedelta(days=1)
			cur_time = op_start
			days_checked += 1

	last_seg = segments[-1] if segments else {
		"date": cur_date.isoformat(),
		"end_time": _fmt_td(cur_time),
	}
	return {
		"completion_date": last_seg["date"],
		"completion_time": last_seg["end_time"],
		"segments": segments,
	}


def entry_datetimes(
	entry: Mapping[str, Any],
	shop_hours: Mapping[str, Any] | None = None,
) -> tuple[datetime, datetime]:
	sched_d = _parse_date(entry["scheduled_date"])
	sched_td = _parse_td(entry.get("scheduled_time")) or timedelta(hours=8)
	start_dt = datetime.combine(sched_d, _td_to_time(sched_td))

	comp_raw = entry.get("completion_date")
	comp_t_raw = entry.get("completion_time")
	if comp_raw and comp_t_raw:
		end_dt = datetime.combine(_parse_date(comp_raw), _td_to_time(_parse_td(comp_t_raw) or sched_td))
		if end_dt > start_dt:
			return start_dt, end_dt

	span = calculate_working_span(
		sched_d,
		sched_td,
		_cint(entry.get("estimated_duration") or 60, 60),
		shop_hours=shop_hours,
	)
	end_d = _parse_date(span["completion_date"])
	end_td = _parse_td(span["completion_time"]) or sched_td
	return start_dt, datetime.combine(end_d, _td_to_time(end_td))


def intervals_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
	return a_start < b_end and b_start < a_end


def get_technician_shift_window(
	profile: Mapping[str, Any] | None,
	target_date: str | date,
	shop_hours: Mapping[str, Any] | None = None,
) -> dict[str, timedelta | None] | None:
	"""Return effective shift window {shift_start, shift_end, break_start, break_end} or None if off."""
	sh = _extract_shop_hours(shop_hours)
	d = _parse_date(target_date)
	day_name = DAY_NAMES[d.weekday()]

	weekly = (profile or {}).get("weekly_schedule")
	row: Mapping[str, Any] | None = None
	if isinstance(weekly, Mapping):
		cand = weekly.get(day_name)
		if isinstance(cand, Mapping):
			row = cand
	elif isinstance(weekly, Sequence) and not isinstance(weekly, (str, bytes)):
		for item in weekly:
			if isinstance(item, Mapping) and str(item.get("day_of_week") or "") == day_name:
				row = item
				break

	if row is not None:
		if not _cint(row.get("is_working_day", 1)):
			return None
		s_start = _parse_td(row.get("shift_start")) or sh["op_start"]
		s_end = _parse_td(row.get("shift_end")) or sh["op_end"]
		if s_end <= s_start:
			return None
		b_start = _parse_td(row.get("break_start")) or sh["break_start"]
		b_end = _parse_td(row.get("break_end")) or sh["break_end"]
		if b_start is not None and b_end is not None and not (s_start < b_start < b_end < s_end):
			b_start, b_end = None, None
		return {
			"shift_start": s_start,
			"shift_end": s_end,
			"break_start": b_start,
			"break_end": b_end,
		}

	return {
		"shift_start": sh["op_start"],
		"shift_end": sh["op_end"],
		"break_start": sh["break_start"],
		"break_end": sh["break_end"],
	}


def apply_leave_to_shift_window(
	shift: Mapping[str, timedelta | None] | None,
	leaves: Sequence[Mapping[str, Any]],
	target_date: str | date,
) -> dict[str, timedelta | None] | None:
	"""Subtract full-day or half-day (AM/PM) approved leave from a technician's shift window."""
	if not shift or shift.get("shift_start") is None or shift.get("shift_end") is None:
		return None

	d = _parse_date(target_date)
	s_start: timedelta = shift["shift_start"]  # type: ignore[assignment]
	s_end: timedelta = shift["shift_end"]  # type: ignore[assignment]
	b_start = shift.get("break_start")
	b_end = shift.get("break_end")

	for lv in leaves or ():
		f_d = _parse_date(lv["from_date"])
		t_d = _parse_date(lv["to_date"])
		if not (f_d <= d <= t_d):
			continue

		is_half = bool(_cint(lv.get("half_day")))
		hd_date_raw = lv.get("half_day_date")
		hd_date = _parse_date(hd_date_raw) if hd_date_raw else None
		applies_half = is_half and (hd_date == d or (hd_date is None and f_d == t_d == d))
		if not applies_half:
			return None

		period = str(lv.get("ism_half_day_period") or "Afternoon").strip()
		if b_start is not None and b_end is not None and s_start < b_start < b_end < s_end:
			am_end = b_start
			pm_start = b_end
		else:
			mid = s_start + (s_end - s_start) / 2
			am_end = mid
			pm_start = mid

		if period.lower() == "morning":
			s_start = max(s_start, pm_start)
		else:
			s_end = min(s_end, am_end)

		if s_end <= s_start:
			return None
		if b_start is not None and b_end is not None and not (s_start < b_start < b_end < s_end):
			b_start, b_end = None, None

	return {
		"shift_start": s_start,
		"shift_end": s_end,
		"break_start": b_start,
		"break_end": b_end,
	}


def is_interval_within_shift(
	start_td: timedelta,
	end_td: timedelta,
	shift: Mapping[str, timedelta | None] | None,
) -> bool:
	if not shift or shift.get("shift_start") is None or shift.get("shift_end") is None:
		return False
	s_start: timedelta = shift["shift_start"]  # type: ignore[assignment]
	s_end: timedelta = shift["shift_end"]  # type: ignore[assignment]
	if start_td < s_start or end_td > s_end:
		return False
	b_start = shift.get("break_start")
	b_end = shift.get("break_end")
	return not (b_start is not None and b_end is not None and b_end > b_start and start_td < b_end and b_start < end_td)


def _shift_net_minutes(shift: Mapping[str, timedelta | None] | None) -> float:
	if not shift or shift.get("shift_start") is None or shift.get("shift_end") is None:
		return 0.0
	s_start: timedelta = shift["shift_start"]  # type: ignore[assignment]
	s_end: timedelta = shift["shift_end"]  # type: ignore[assignment]
	if s_end <= s_start:
		return 0.0
	secs = (s_end - s_start).total_seconds()
	b_start = shift.get("break_start")
	b_end = shift.get("break_end")
	if b_start is not None and b_end is not None and b_end > b_start:
		ov_s = max(s_start, b_start)
		ov_e = min(s_end, b_end)
		if ov_e > ov_s:
			secs -= (ov_e - ov_s).total_seconds()
	return max(0.0, secs / 60.0)


def calculate_technician_available_hours(
	profile: Mapping[str, Any] | None,
	leaves: Sequence[Mapping[str, Any]],
	start_date: str | date,
	end_date: str | date,
	shop_hours: Mapping[str, Any] | None = None,
) -> float:
	"""Sum leave-adjusted, holiday-excluded working shift hours across [start_date, end_date]."""
	sh = _extract_shop_hours(shop_hours)
	holidays: frozenset[str] = sh["holiday_dates"]
	cur = _parse_date(start_date)
	end_d = _parse_date(end_date)
	total_mins = 0.0
	while cur <= end_d:
		if cur.isoformat() not in holidays:
			raw_shift = get_technician_shift_window(profile, cur, shop_hours=shop_hours)
			eff_shift = apply_leave_to_shift_window(raw_shift, leaves, cur)
			total_mins += _shift_net_minutes(eff_shift)
		cur += timedelta(days=1)
	return round(total_mins / 60.0, 4)


def compute_entry_target_day_minutes(
	entry: Mapping[str, Any],
	target_date: str | date,
	shop_hours: Mapping[str, Any] | None = None,
) -> int:
	"""Return scheduled working minutes of entry falling on target_date."""
	iso_target = _parse_date(target_date).isoformat()
	sched_str = _parse_date(entry["scheduled_date"]).isoformat()
	comp_raw = entry.get("completion_date")
	comp_str = _parse_date(comp_raw).isoformat() if comp_raw else None
	dur_mins = max(0, _cint(entry.get("estimated_duration") or 0))
	if dur_mins <= 0:
		return 0
	if sched_str == iso_target and (comp_str == iso_target):
		return dur_mins
	if comp_str and (iso_target < sched_str or iso_target > comp_str):
		return 0
	span = calculate_working_span(
		sched_str,
		entry.get("scheduled_time") or "08:00:00",
		dur_mins,
		shop_hours=shop_hours,
	)
	day_mins = sum(float(seg.get("minutes") or 0.0) for seg in span.get("segments") or () if seg.get("date") == iso_target)
	return round(day_mins)


# --- Skill & Scarcity Helpers ---


def _normalize_required_skills(reqs: Any) -> list[tuple[str, int]]:
	out: list[tuple[str, int]] = []
	for item in reqs or ():
		if isinstance(item, (list, tuple)) and len(item) >= 2:
			skill = str(item[0] or "").strip()
			diff = _cint(item[1], 1)
			if skill and diff > 0:
				out.append((skill, diff))
		elif isinstance(item, Mapping):
			skill = str(item.get("skill") or "").strip()
			diff = _cint(item.get("difficulty") or item.get("required_difficulty") or 1, 1)
			if skill and diff > 0:
				out.append((skill, diff))
	return out


def is_technician_qualified(
	profile: Mapping[str, Any] | None,
	required_skills: Sequence[tuple[str, int]],
) -> bool:
	if not profile or not _cint(profile.get("is_active", 1)):
		return False
	skills_map = profile.get("skills") or {}
	for skill_name, req_diff in required_skills:
		comp = skills_map.get(skill_name)
		if not comp or _cint(comp.get("max_difficulty") or 0) < req_diff:
			return False
	return True


def worst_skill_role(
	profile: Mapping[str, Any],
	required_skills: Sequence[tuple[str, int]],
) -> str:
	if not required_skills:
		return "Standard"
	skills_map = profile.get("skills") or {}
	rank = {"Preferred": 0, "Standard": 1, "Backup": 2}
	worst = "Preferred"
	for skill_name, _ in required_skills:
		role = str((skills_map.get(skill_name) or {}).get("skill_role") or "Standard").strip()
		if rank.get(role, 1) > rank.get(worst, 1):
			worst = role
	return worst


def compute_skill_scarcity_weights(
	skills: Sequence[Mapping[str, Any]],
	technicians: Sequence[Mapping[str, Any]],
) -> dict[str, float]:
	"""Compute scarcity_weight * (total_active_techs / max(1, holder_count)) per skill."""
	base_weights: dict[str, float] = {}
	for row in skills or ():
		name = str(row.get("name") or "").strip()
		if name:
			base_weights[name] = max(0.1, _flt(row.get("scarcity_weight"), 1.0))

	active_techs = [t for t in (technicians or ()) if _cint(t.get("is_active", 1))]
	total_techs = max(1, len(active_techs))
	holders: dict[str, int] = {}
	for t in active_techs:
		for s_name, comp in (t.get("skills") or {}).items():
			if _cint((comp or {}).get("max_difficulty") or 0) > 0:
				holders[s_name] = holders.get(s_name, 0) + 1
				base_weights.setdefault(s_name, 1.0)

	return {
		s_name: round(base_w * (total_techs / max(1, holders.get(s_name, 0))), 4)
		for s_name, base_w in base_weights.items()
	}


# --- Fairness Ledger ---


def _unwrap_dataset(raw_dataset: Mapping[str, Any]) -> Mapping[str, Any]:
	if isinstance(raw_dataset.get("data"), Mapping) and "technicians" in raw_dataset["data"]:
		return raw_dataset["data"]
	return raw_dataset


def _index_leaves_by_emp(leaves: Sequence[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
	out: dict[str, list[dict[str, Any]]] = {}
	for lv in leaves or ():
		emp = str(lv.get("employee") or "").strip()
		if emp:
			out.setdefault(emp, []).append(dict(lv))
	return out


def _entry_frt_hours(entry: Mapping[str, Any]) -> float:
	"""Return non-negative FRT hours for an entry (0.0 for comebacks; falls back to estimated_duration)."""
	if _cint(entry.get("is_comeback") or 0):
		return 0.0
	frt_val = _flt(entry.get("frt_hours"), -1.0)
	if frt_val < 0.0:
		return max(0.0, _flt(entry.get("estimated_duration"), 0.0) / 60.0)
	return max(0.0, frt_val)


def compute_fairness_ledger(
	dataset: Mapping[str, Any],
	config: TechnicianAssignmentConfig | None = None,
	*,
	exclude_entry: str | None = None,
	entries_override: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
	"""Compute rolling leave-normalized FRT fairness ledger for all active technicians."""
	data = _unwrap_dataset(dataset)
	cfg = config or TechnicianAssignmentConfig()
	target_date_str = str(data.get("date") or "").strip()
	if not target_date_str:
		raise ValueError("dataset.date is required to compute fairness ledger.")
	t_date = _parse_date(target_date_str)
	w_days = max(1, min(30, int(cfg.fairness_window_days)))
	window_start = t_date - timedelta(days=w_days - 1)
	shop_hours = data.get("shop_hours") or {}
	holidays = _extract_shop_hours(shop_hours)["holiday_dates"]

	technicians = [t for t in (data.get("technicians") or ()) if _cint(t.get("is_active", 1))]
	if not technicians:
		return {}

	leaves_by_emp = _index_leaves_by_emp(data.get("leaves") or ())
	entries = entries_override if entries_override is not None else (data.get("window_entries") or ())

	frt_by_emp: dict[str, float] = {str(t["employee"]): 0.0 for t in technicians}
	day_mins_by_emp: dict[str, int] = {str(t["employee"]): 0 for t in technicians}

	for se in entries:
		se_name = str(se.get("name") or "")
		if exclude_entry and se_name == exclude_entry:
			continue
		tech = str(se.get("assigned_technician") or "").strip()
		if not tech or tech not in frt_by_emp:
			continue
		status = str(se.get("status") or "").strip()
		if status in INACTIVE_WORK_STATUSES:
			continue

		sched_d = _parse_date(se["scheduled_date"])
		comp_raw = se.get("completion_date")
		if comp_raw:
			comp_d = _parse_date(comp_raw)
		elif sched_d < t_date:
			span = calculate_working_span(
				sched_d,
				se.get("scheduled_time") or "08:00:00",
				max(0, _cint(se.get("estimated_duration") or 0)),
				shop_hours=shop_hours,
			)
			comp_d = _parse_date(span["completion_date"])
		else:
			comp_d = sched_d

		# Rolling FRT window (excluding comebacks)
		if not _cint(se.get("is_comeback") or 0) and sched_d <= t_date and comp_d >= window_start:
			frt_by_emp[tech] += _entry_frt_hours(se)

		# Target-day utilization (includes all non-inactive entries occupying target_date)
		if sched_d <= t_date and comp_d >= t_date:
			day_mins_by_emp[tech] += compute_entry_target_day_minutes(se, t_date, shop_hours=shop_hours)

	ledger: dict[str, dict[str, Any]] = {}
	for t in technicians:
		emp_id = str(t["employee"])
		emp_leaves = leaves_by_emp.get(emp_id, ())
		avail_hours = calculate_technician_available_hours(
			t,
			emp_leaves,
			window_start,
			t_date,
			shop_hours=shop_hours,
		)
		if t_date.isoformat() in holidays:
			day_shift_mins = 0.0
		else:
			raw_day_shift = get_technician_shift_window(t, t_date, shop_hours=shop_hours)
			eff_day_shift = apply_leave_to_shift_window(raw_day_shift, emp_leaves, t_date)
			day_shift_mins = _shift_net_minutes(eff_day_shift)

		assigned_frt = round(frt_by_emp.get(emp_id, 0.0), 4)
		weight = max(0.01, _flt(t.get("target_load_weight"), 1.0))
		norm_load = round(assigned_frt / max(avail_hours, 1.0), 6)
		weighted_load = round(assigned_frt / max(avail_hours * weight, 1.0), 6)
		day_sched_mins = day_mins_by_emp.get(emp_id, 0)
		day_util_pct = round((day_sched_mins / day_shift_mins) * 100.0, 2) if day_shift_mins > 0 else 0.0

		ledger[emp_id] = {
			"employee": emp_id,
			"assignment_tier": max(1, _cint(t.get("assignment_tier") or 1)),
			"target_load_weight": weight,
			"assigned_frt_hours": assigned_frt,
			"available_shift_hours": avail_hours,
			"normalized_load": norm_load,
			"weighted_load": weighted_load,
			"target_day_scheduled_minutes": day_sched_mins,
			"target_day_shift_minutes": round(day_shift_mins),
			"target_day_util_pct": day_util_pct,
		}

	return ledger


# --- 4-Stage Multi-Objective Scorer ---


def _resolve_sticky_candidates_from_context(
	*,
	entry: Mapping[str, Any],
	ro_context: Mapping[str, Mapping[str, Any]],
) -> list[tuple[str, str, str]]:
	"""Return ordered [(sticky_type, label, employee_id), ...] derived from ro_context."""
	candidates: list[tuple[str, str, str]] = []
	seen: set[str] = set()

	def _add(s_type: str, label: str, emp_id: str | None) -> None:
		clean = str(emp_id or "").strip()
		if clean and clean not in seen:
			seen.add(clean)
			candidates.append((s_type, label, clean))

	if _cint(entry.get("is_comeback") or 0) and entry.get("original_technician"):
		_add("comeback", "Comeback Rework", str(entry["original_technician"]))

	ro_name = str(entry.get("repair_order") or "").strip()
	if not ro_name or ro_name not in ro_context:
		return candidates

	ctx = ro_context[ro_name]
	services = ctx.get("services") or ()
	prior_entries = [
		pe
		for pe in (ctx.get("prior_entries") or ())
		if str(pe.get("name") or "") != str(entry.get("name") or "")
	]

	for svc in services:
		if _cint(svc.get("is_comeback") or 0) and svc.get("original_technician"):
			_add("comeback", "Comeback Rework", str(svc["original_technician"]))

	ro_status = str(ctx.get("status") or "").strip()
	is_parts_hold = ro_status == "Waiting on Parts" or _cint(ctx.get("manual_parts_hold") or 0) == 1

	prior_diag = [
		pe
		for pe in prior_entries
		if str(pe.get("entry_type") or "").strip() == "Diagnostic"
		and str(pe.get("status") or "").strip() in ("Completed", "In Progress")
		and str(pe.get("assigned_technician") or "").strip()
	]
	prior_non_diag = [
		pe
		for pe in prior_entries
		if str(pe.get("entry_type") or "").strip() != "Diagnostic"
		and str(pe.get("status") or "").strip() in ("Completed", "In Progress")
		and str(pe.get("assigned_technician") or "").strip()
	]
	svc_techs = [
		str(svc["assigned_technician"]).strip()
		for svc in services
		if str(svc.get("assigned_technician") or "").strip()
	]

	if is_parts_hold:
		for pe in prior_non_diag:
			_add("parts_hold", "Parts-Hold Resume", str(pe["assigned_technician"]))
		for t in svc_techs:
			_add("parts_hold", "Parts-Hold Resume", t)
		for pe in prior_diag:
			_add("parts_hold", "Parts-Hold Resume", str(pe["assigned_technician"]))
	elif prior_non_diag:
		for pe in prior_non_diag:
			_add("parts_hold", "Parts-Hold Resume", str(pe["assigned_technician"]))

	for pe in prior_diag:
		_add("diagnostic_followup", "Diagnostic->Repair Follow-Up", str(pe["assigned_technician"]))

	return candidates


def _compute_overqualification_raw(
	profile: Mapping[str, Any],
	reqs: Sequence[tuple[str, int]],
	skill_weights: Mapping[str, float],
) -> float:
	skills_map = profile.get("skills") or {}
	req_map = dict(reqs)
	score = 0.0

	for skill_name, req_diff in reqs:
		comp = skills_map.get(skill_name) or {}
		max_diff = _cint(comp.get("max_difficulty") or 0)
		surplus = max(0, max_diff - req_diff)
		if surplus > 0:
			score += surplus * _flt(skill_weights.get(skill_name), 1.0)

	for skill_name, comp in skills_map.items():
		if skill_name in req_map:
			continue
		max_diff = _cint((comp or {}).get("max_difficulty") or 0)
		if max_diff > 0:
			score += (max_diff ** 1.35) * _flt(skill_weights.get(skill_name), 1.0)

	return round(score, 6)


def _compute_preference_cost(
	profile: Mapping[str, Any],
	reqs: Sequence[tuple[str, int]],
) -> float:
	if not reqs:
		return 0.0
	skills_map = profile.get("skills") or {}
	roles = [str((skills_map.get(skill) or {}).get("skill_role") or "Standard").strip() for skill, _ in reqs]
	if all(r == "Preferred" for r in roles):
		return 0.0
	if any(r == "Preferred" for r in roles):
		return 0.5
	return 1.0


def _net_gap_minutes(
	gap_start: timedelta,
	gap_end: timedelta,
	break_start: timedelta | None,
	break_end: timedelta | None,
) -> float:
	if gap_end <= gap_start:
		return 0.0
	gap_secs = (gap_end - gap_start).total_seconds()
	if break_start is not None and break_end is not None and break_end > break_start:
		ov_s = max(gap_start, break_start)
		ov_e = min(gap_end, break_end)
		if ov_e > ov_s:
			gap_secs -= (ov_e - ov_s).total_seconds()
	return max(0.0, gap_secs / 60.0)


def _compute_packing_and_waiter_cost(
	*,
	iso_date: str,
	cand_start_td: timedelta,
	cand_end_td: timedelta,
	eff_shift: Mapping[str, timedelta | None] | None,
	tech_day_entries: Sequence[Mapping[str, Any]],
	waiter_preference: str,
	default_sigma: float,
) -> tuple[float, bool]:
	if not tech_day_entries:
		return 0.0, False

	bs = eff_shift.get("break_start") if eff_shift else None
	be = eff_shift.get("break_end") if eff_shift else None
	target_d = _parse_date(iso_date)

	prev_entry: Mapping[str, Any] | None = None
	prev_end_td: timedelta | None = None
	next_start_td: timedelta | None = None

	for item in tech_day_entries:
		ex_start_dt: datetime = item["start_dt"]
		ex_end_dt: datetime = item["end_dt"]

		if ex_end_dt.date() == target_d:
			item_end_td = timedelta(hours=ex_end_dt.hour, minutes=ex_end_dt.minute, seconds=ex_end_dt.second)
			if item_end_td <= cand_start_td and (prev_end_td is None or item_end_td > prev_end_td):
				prev_end_td = item_end_td
				prev_entry = item

		if ex_start_dt.date() == target_d:
			item_start_td = timedelta(hours=ex_start_dt.hour, minutes=ex_start_dt.minute, seconds=ex_start_dt.second)
			if item_start_td >= cand_end_td and (next_start_td is None or item_start_td < next_start_td):
				next_start_td = item_start_td

	gap_penalty = 0.0
	if prev_end_td is not None:
		gap_before = _net_gap_minutes(prev_end_td, cand_start_td, bs, be)
		if 15.0 <= gap_before <= 30.0:
			gap_penalty += 0.35
		elif 0.0 < gap_before < 15.0:
			gap_penalty += 0.25

	if next_start_td is not None:
		gap_after = _net_gap_minutes(cand_end_td, next_start_td, bs, be)
		if 15.0 <= gap_after <= 30.0:
			gap_penalty += 0.35
		elif 0.0 < gap_after < 15.0:
			gap_penalty += 0.25

	waiter_risk = False
	if str(waiter_preference or "").strip().lower() == "waiter" and prev_entry is not None:
		prev_start_dt: datetime = prev_entry["start_dt"]
		prev_dur = max(1.0, _flt(prev_entry.get("estimated_duration"), 60.0))
		p80_mult = math.exp(Z_80 * default_sigma)
		p80_dur = prev_dur * p80_mult
		# Approximate P80 end on target_date
		if prev_start_dt.date() == target_d:
			prev_start_td = timedelta(hours=prev_start_dt.hour, minutes=prev_start_dt.minute, seconds=prev_start_dt.second)
			prev_p80_end_td = prev_start_td + timedelta(minutes=p80_dur)
			if bs is not None and be is not None and prev_start_td < bs and prev_p80_end_td > bs:
				prev_p80_end_td += be - bs
		else:
			extra_mins = max(0.0, p80_dur - prev_dur)
			prev_p80_end_td = (prev_end_td or cand_start_td) + timedelta(minutes=extra_mins)

		if prev_p80_end_td > cand_start_td:
			waiter_risk = True
			gap_penalty += 0.85

	return round(min(1.0, gap_penalty), 6), waiter_risk


def select_technician_for_slot(
	entry: Mapping[str, Any],
	*,
	technicians: Sequence[Mapping[str, Any]],
	leaves_by_emp: Mapping[str, Sequence[Mapping[str, Any]]],
	blocking_entries: Sequence[Mapping[str, Any]],
	ledger: Mapping[str, Mapping[str, Any]],
	skill_weights: Mapping[str, float],
	ro_context: Mapping[str, Mapping[str, Any]],
	shop_hours: Mapping[str, Any],
	config: TechnicianAssignmentConfig,
	policy_mode: str | None = None,
) -> dict[str, Any]:
	"""Run the 4-stage multi-objective technician selection pipeline for one Schedule Entry."""
	mode = policy_mode or config.assignment_policy_mode
	if mode not in VALID_POLICY_MODES:
		raise ValueError(f"Invalid policy_mode {mode!r}; expected one of {VALID_POLICY_MODES}.")

	se_name = str(entry.get("name") or "")
	iso_date = _parse_date(entry["scheduled_date"]).isoformat()
	sched_time = str(entry.get("scheduled_time") or "08:00:00")
	dur_mins = max(1, _cint(entry.get("estimated_duration") or 60))
	reqs = _normalize_required_skills(entry.get("required_skills"))
	waiter_pref = str(entry.get("waiter_preference") or "Drop-Off")

	sh = _extract_shop_hours(shop_hours)
	holidays: frozenset[str] = sh["holiday_dates"]
	span = calculate_working_span(iso_date, sched_time, dur_mins, shop_hours=shop_hours)
	segments = span.get("segments") or []
	cand_start_dt, cand_end_dt = entry_datetimes(entry, shop_hours=shop_hours)

	profiles: dict[str, Mapping[str, Any]] = {
		str(t["employee"]): t for t in technicians if _cint(t.get("is_active", 1))
	}

	# Index blocking intervals per technician (excluding self)
	blocking_by_tech: dict[str, list[dict[str, Any]]] = {}
	for b in blocking_entries:
		b_name = str(b.get("name") or "")
		if se_name and b_name == se_name:
			continue
		if str(b.get("status") or "").strip() in INACTIVE_WORK_STATUSES:
			continue
		b_tech = str(b.get("assigned_technician") or "").strip()
		if not b_tech or b_tech not in profiles:
			continue
		b_start, b_end = entry_datetimes(b, shop_hours=shop_hours)
		blocking_by_tech.setdefault(b_tech, []).append(
			{
				"name": b_name,
				"start_dt": b_start,
				"end_dt": b_end,
				"estimated_duration": _cint(b.get("estimated_duration") or 60),
			}
		)

	# --- STAGE 1: Hard Feasibility Gate ---
	feasible_ids: list[str] = []
	excluded: dict[str, str] = {}
	eff_shift_on_iso: dict[str, dict[str, timedelta | None] | None] = {}

	for emp_id in sorted(profiles.keys()):
		prof = profiles[emp_id]
		if not is_technician_qualified(prof, reqs):
			excluded[emp_id] = "unqualified"
			continue

		emp_leaves = leaves_by_emp.get(emp_id, ())
		shift_ok = True
		for seg in segments:
			seg_date = seg["date"]
			if seg_date in holidays:
				shift_ok = False
				break
			raw_shift = get_technician_shift_window(prof, seg_date, shop_hours=shop_hours)
			eff_shift = apply_leave_to_shift_window(raw_shift, emp_leaves, seg_date)
			if seg_date == iso_date:
				eff_shift_on_iso[emp_id] = eff_shift
			if not is_interval_within_shift(_parse_td(seg["start_time"]) or timedelta(), _parse_td(seg["end_time"]) or timedelta(), eff_shift):
				shift_ok = False
				break
		if not shift_ok:
			excluded[emp_id] = "shift_or_leave"
			continue

		overlap = any(
			intervals_overlap(cand_start_dt, cand_end_dt, item["start_dt"], item["end_dt"])
			for item in blocking_by_tech.get(emp_id, ())
		)
		if overlap:
			excluded[emp_id] = "schedule_overlap"
			continue

		feasible_ids.append(emp_id)

	if not feasible_ids:
		return {
			"assigned_technician": None,
			"assignment_mode": "Auto",
			"assignment_reason": "No feasible technician available.",
			"reason_details": {
				"feasible_count": 0,
				"excluded": excluded,
				"required_skills": [[s, d] for s, d in reqs],
				"policy_mode": mode,
			},
		}

	# --- STAGE 2: Sticky Continuity ---
	sticky_candidates = _resolve_sticky_candidates_from_context(entry=entry, ro_context=ro_context)
	for sticky_type, sticky_label, sticky_emp in sticky_candidates:
		if sticky_emp in feasible_ids:
			return {
				"assigned_technician": sticky_emp,
				"assignment_mode": "Sticky Continuity",
				"assignment_reason": f"Sticky Continuity ({sticky_label})",
				"reason_details": {
					"feasible_count": len(feasible_ids),
					"excluded": excluded,
					"sticky_type": sticky_type,
					"sticky_label": sticky_label,
					"required_skills": [[s, d] for s, d in reqs],
					"policy_mode": mode,
				},
			}

	# --- STAGE 3: Role Gate & Policy Stratification ---
	primary_ids: list[str] = []
	backup_ids: list[str] = []
	for emp_id in feasible_ids:
		w_role = worst_skill_role(profiles[emp_id], reqs)
		if w_role in ("Preferred", "Standard"):
			primary_ids.append(emp_id)
		else:
			backup_ids.append(emp_id)

	shop_cap = config.tier_spillover_threshold_pct

	def _under_soft_cap(emp_id: str) -> bool:
		prof = profiles[emp_id]
		raw_cap = prof.get("daily_soft_cap_pct")
		cap = _flt(raw_cap) if (raw_cap is not None and _flt(raw_cap) > 0.0) else shop_cap
		util = _flt((ledger.get(emp_id) or {}).get("target_day_util_pct"), 0.0)
		return util < cap

	active_pool: list[str] = []
	role_group = "Primary"
	selected_tier: int | None = None
	spillover_used = False
	cap_bypassed = False

	if mode == "Tiered Waterfall":
		if primary_ids:
			primary_tiers = sorted({max(1, _cint(profiles[e].get("assignment_tier") or 1)) for e in primary_ids})
			min_primary_tier = primary_tiers[0]
			for tier in primary_tiers:
				tier_cands = [
					e
					for e in primary_ids
					if max(1, _cint(profiles[e].get("assignment_tier") or 1)) == tier and _under_soft_cap(e)
				]
				if tier_cands:
					active_pool = tier_cands
					selected_tier = tier
					role_group = "Primary"
					spillover_used = tier > min_primary_tier
					break
			if not active_pool:
				for tier in primary_tiers:
					tier_cands = [e for e in primary_ids if max(1, _cint(profiles[e].get("assignment_tier") or 1)) == tier]
					if tier_cands:
						active_pool = tier_cands
						selected_tier = tier
						role_group = "Primary"
						cap_bypassed = True
						break
		if not active_pool and backup_ids:
			role_group = "Backup"
			backup_tiers = sorted({max(1, _cint(profiles[e].get("assignment_tier") or 1)) for e in backup_ids})
			for tier in backup_tiers:
				tier_cands = [
					e
					for e in backup_ids
					if max(1, _cint(profiles[e].get("assignment_tier") or 1)) == tier and _under_soft_cap(e)
				]
				if tier_cands:
					active_pool = tier_cands
					selected_tier = tier
					break
			if not active_pool:
				for tier in backup_tiers:
					tier_cands = [e for e in backup_ids if max(1, _cint(profiles[e].get("assignment_tier") or 1)) == tier]
					if tier_cands:
						active_pool = tier_cands
						selected_tier = tier
						cap_bypassed = True
						break
	else:
		if primary_ids:
			active_pool = list(primary_ids)
			role_group = "Primary"
		else:
			active_pool = list(backup_ids)
			role_group = "Backup"

	# --- STAGE 4: Blended Multi-Objective Cost (Lower Cost Wins) ---
	w_f = config.fairness_weight
	w_c = config.skill_conservation_weight
	w_p = config.skill_preference_weight
	w_k = config.schedule_packing_weight

	load_key = "weighted_load" if mode == "Weighted Share" else "normalized_load"
	raw_loads = {e: _flt((ledger.get(e) or {}).get(load_key), 0.0) for e in active_pool}
	min_load = min(raw_loads.values())
	max_load = max(raw_loads.values())
	load_span = max_load - min_load

	raw_overquals = {e: _compute_overqualification_raw(profiles[e], reqs, skill_weights) for e in active_pool}
	min_oq = min(raw_overquals.values())
	max_oq = max(raw_overquals.values())
	oq_span = max_oq - min_oq

	day_segs = [seg for seg in segments if seg["date"] == iso_date]
	if day_segs:
		cand_start_td = _parse_td(day_segs[0]["start_time"]) or timedelta(hours=8)
		cand_end_td = _parse_td(day_segs[-1]["end_time"]) or cand_start_td
	else:
		cand_start_td = _parse_td(sched_time) or timedelta(hours=8)
		cand_end_td = cand_start_td + timedelta(minutes=dur_mins)

	scored: list[dict[str, Any]] = []
	for emp_id in active_pool:
		norm_load = 0.0 if load_span <= 1e-9 else (raw_loads[emp_id] - min_load) / load_span
		overqual_cost = 0.0 if oq_span <= 1e-9 else (raw_overquals[emp_id] - min_oq) / oq_span
		pref_cost = _compute_preference_cost(profiles[emp_id], reqs)
		pack_cost, waiter_risk = _compute_packing_and_waiter_cost(
			iso_date=iso_date,
			cand_start_td=cand_start_td,
			cand_end_td=cand_end_td,
			eff_shift=eff_shift_on_iso.get(emp_id),
			tech_day_entries=blocking_by_tech.get(emp_id, ()),
			waiter_preference=waiter_pref,
			default_sigma=config.default_sigma,
		)
		total_cost = round(
			w_f * norm_load + w_c * overqual_cost + w_p * pref_cost + w_k * pack_cost,
			6,
		)
		scored.append(
			{
				"employee": emp_id,
				"total_cost": total_cost,
				"raw_load": round(raw_loads[emp_id], 6),
				"norm_load": round(norm_load, 6),
				"overqual_raw": raw_overquals[emp_id],
				"overqual_cost": round(overqual_cost, 6),
				"pref_cost": round(pref_cost, 6),
				"pack_cost": round(pack_cost, 6),
				"waiter_spillover_risk": waiter_risk,
			}
		)

	scored.sort(key=lambda r: (r["total_cost"], r["raw_load"], r["overqual_raw"], r["employee"]))
	winner = scored[0]
	winner_emp = winner["employee"]
	tier_str = f" T{selected_tier}" if selected_tier is not None else ""
	spill_str = " (spillover)" if spillover_used else (" (soft-cap bypass)" if cap_bypassed else "")
	reason = (
		f"{mode}{tier_str} [{role_group}]{spill_str}: cost={winner['total_cost']:.3f} "
		f"(load={winner['raw_load']:.2f}, oq={winner['overqual_raw']:.2f}, pref={winner['pref_cost']:.2f}, pack={winner['pack_cost']:.2f})"
	)
	return {
		"assigned_technician": winner_emp,
		"assignment_mode": "Rebalanced",
		"assignment_reason": reason,
		"reason_details": {
			"feasible_count": len(feasible_ids),
			"excluded": excluded,
			"policy_mode": mode,
			"role_group": role_group,
			"selected_tier": selected_tier,
			"spillover_used": spillover_used,
			"cap_bypassed": cap_bypassed,
			"required_skills": [[s, d] for s, d in reqs],
			"winner": winner,
			"candidates": scored,
		},
	}


# --- Day Rebalancing & Leave-Conflict Analysis ---


def _detect_leave_conflicts(
	target_entries: Sequence[Mapping[str, Any]],
	profiles: Mapping[str, Mapping[str, Any]],
	leaves_by_emp: Mapping[str, Sequence[Mapping[str, Any]]],
	shop_hours: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
	"""Return {schedule_entry: conflict_dict} for target_date entries whose assigned tech has a shift/leave conflict."""
	conflicts: dict[str, dict[str, Any]] = {}
	for entry in target_entries:
		se_name = str(entry.get("name") or "")
		tech = str(entry.get("assigned_technician") or "").strip()
		status = str(entry.get("status") or "").strip()
		if not se_name or not tech or status in INACTIVE_WORK_STATUSES:
			continue
		emp_leaves = leaves_by_emp.get(tech)
		if not emp_leaves:
			continue
		prof = profiles.get(tech)
		span = calculate_working_span(
			entry["scheduled_date"],
			entry.get("scheduled_time") or "08:00:00",
			_cint(entry.get("estimated_duration") or 60),
			shop_hours=shop_hours,
		)
		conflict_dates: list[str] = []
		leave_names: list[str] = []
		for seg in span.get("segments") or ():
			seg_date = seg["date"]
			day_leaves = [
				lv
				for lv in emp_leaves
				if _parse_date(lv["from_date"]).isoformat() <= seg_date <= _parse_date(lv["to_date"]).isoformat()
			]
			if not day_leaves:
				continue
			raw_shift = get_technician_shift_window(prof, seg_date, shop_hours=shop_hours)
			eff_shift = apply_leave_to_shift_window(raw_shift, day_leaves, seg_date)
			if eff_shift == raw_shift:
				continue
			seg_start = _parse_td(seg["start_time"]) or timedelta()
			seg_end = _parse_td(seg["end_time"]) or timedelta()
			if is_interval_within_shift(seg_start, seg_end, eff_shift):
				continue
			if eff_shift is not None and raw_shift is not None:
				raw_start, raw_end = raw_shift["shift_start"], raw_shift["shift_end"]
				eff_start, eff_end = eff_shift["shift_start"], eff_shift["shift_end"]
				overlaps_removed = (
					(raw_start is not None and eff_start is not None and eff_start > raw_start and seg_start < eff_start and seg_end > raw_start)
					or (raw_end is not None and eff_end is not None and eff_end < raw_end and seg_end > eff_end and seg_start < raw_end)
				)
				if not overlaps_removed:
					continue
			if seg_date not in conflict_dates:
				conflict_dates.append(seg_date)
			for lv in day_leaves:
				lv_name = str(lv.get("name") or "").strip()
				if lv_name and lv_name not in leave_names:
					leave_names.append(lv_name)
		if conflict_dates:
			conflicts[se_name] = {
				"schedule_entry": se_name,
				"repair_order": entry.get("repair_order") or None,
				"assigned_technician": tech,
				"scheduled_date": _parse_date(entry["scheduled_date"]).isoformat(),
				"scheduled_time": str(entry.get("scheduled_time") or ""),
				"status": status,
				"assignment_locked": _cint(entry.get("assignment_locked") or 0),
				"conflict_dates": conflict_dates,
				"leave_names": leave_names,
			}
	return conflicts


def _compute_spread_pct(
	ledger: Mapping[str, Mapping[str, Any]],
	profiles: Mapping[str, Mapping[str, Any]],
	on_duty_emp_ids: Sequence[str],
	policy_mode: str,
) -> float:
	if len(on_duty_emp_ids) < 2:
		return 0.0
	if policy_mode == "Tiered Waterfall":
		by_tier: dict[int, list[float]] = {}
		for emp_id in on_duty_emp_ids:
			if emp_id not in ledger or emp_id not in profiles:
				continue
			tier = max(1, _cint(profiles[emp_id].get("assignment_tier") or 1))
			by_tier.setdefault(tier, []).append(_flt(ledger[emp_id].get("target_day_util_pct"), 0.0))
		max_spread = 0.0
		for utils in by_tier.values():
			if len(utils) >= 2:
				spread = max(utils) - min(utils)
				max_spread = max(max_spread, spread)
		return round(max_spread, 2)

	utils = [_flt(ledger[e].get("target_day_util_pct"), 0.0) for e in on_duty_emp_ids if e in ledger]
	if len(utils) < 2:
		return 0.0
	return round(max(utils) - min(utils), 2)


def _ledger_add_or_sub(
	sim_ledger: dict[str, dict[str, Any]],
	emp_id: str,
	frt_delta: float,
	day_mins_delta: int,
) -> None:
	row = sim_ledger.get(emp_id)
	if not row:
		return
	new_frt = max(0.0, round(_flt(row["assigned_frt_hours"]) + frt_delta, 4))
	avail_h = _flt(row["available_shift_hours"])
	weight = max(0.01, _flt(row["target_load_weight"], 1.0))
	new_day_mins = max(0, int(row["target_day_scheduled_minutes"]) + day_mins_delta)
	day_shift_mins = int(row["target_day_shift_minutes"])

	row["assigned_frt_hours"] = new_frt
	row["normalized_load"] = round(new_frt / max(avail_h, 1.0), 6)
	row["weighted_load"] = round(new_frt / max(avail_h * weight, 1.0), 6)
	row["target_day_scheduled_minutes"] = new_day_mins
	row["target_day_util_pct"] = round((new_day_mins / day_shift_mins) * 100.0, 2) if day_shift_mins > 0 else 0.0


def run_rebalance_analysis(
	dataset: Mapping[str, Any],
	*,
	config: TechnicianAssignmentConfig | None = None,
	policy_mode: str | None = None,
	entry_names: Sequence[str] | None = None,
) -> dict[str, Any]:
	"""Simulate multi-objective day rebalancing and leave-conflict resolution without mutating Frappe."""
	data = _unwrap_dataset(dataset)
	cfg = config or load_technician_assignment_config()
	mode = policy_mode or cfg.assignment_policy_mode
	if mode not in VALID_POLICY_MODES:
		raise ValueError(f"Invalid policy_mode {mode!r}; expected one of {VALID_POLICY_MODES}.")

	iso_date = _parse_date(data["date"]).isoformat()
	shop_hours = data.get("shop_hours") or {}
	skills = data.get("skills") or []
	technicians = [t for t in (data.get("technicians") or ()) if _cint(t.get("is_active", 1))]
	profiles = {str(t["employee"]): t for t in technicians}
	leaves_by_emp = _index_leaves_by_emp(data.get("leaves") or ())
	window_entries = [dict(e) for e in (data.get("window_entries") or ())]
	ro_context = data.get("ro_context") or {}

	allowed_set: set[str] | None = (
		{str(n).strip() for n in entry_names if str(n or "").strip()} if entry_names is not None else None
	)

	# Partition target_date entries (scheduled_date == iso_date and active)
	target_entries: list[dict[str, Any]] = []
	for e in window_entries:
		if str(e.get("status") or "").strip() in INACTIVE_WORK_STATUSES:
			continue
		if _parse_date(e["scheduled_date"]).isoformat() == iso_date:
			target_entries.append(e)

	before_ledger = compute_fairness_ledger(data, cfg)
	on_duty_ids = [
		e for e, row in before_ledger.items() if int(row.get("target_day_shift_minutes") or 0) > 0
	]
	before_spread = _compute_spread_pct(before_ledger, profiles, on_duty_ids, mode)

	# Detect leave conflicts (merge pre-flagged from API with local computation)
	conflicts_map = _detect_leave_conflicts(target_entries, profiles, leaves_by_emp, shop_hours)
	for c in data.get("leave_conflicts") or ():
		se_n = str(c.get("schedule_entry") or "")
		if se_n and se_n not in conflicts_map:
			conflicts_map[se_n] = dict(c)

	locked_entries: list[dict[str, Any]] = []
	unlocked_entries: list[dict[str, Any]] = []
	leave_conflict_alerts: list[dict[str, Any]] = []
	context_notes: list[dict[str, Any]] = []

	for e in target_entries:
		se_name = str(e["name"])
		status = str(e.get("status") or "").strip()
		is_locked = bool(_cint(e.get("assignment_locked") or 0))
		is_rebal_status = status in REBALANCEABLE_STATUSES
		in_filter = allowed_set is None or se_name in allowed_set

		ro_name = str(e.get("repair_order") or "").strip()
		if ro_name and ro_name in ro_context:
			ctx = ro_context[ro_name]
			if str(ctx.get("status") or "") == "Waiting on Parts" or _cint(ctx.get("manual_parts_hold") or 0):
				context_notes.append(
					{
						"schedule_entry": se_name,
						"repair_order": ro_name,
						"note": "RO is Waiting on Parts / manual_parts_hold — verify parts arrival before reassigning.",
						"ro_status": ctx.get("status"),
						"manual_parts_hold": _cint(ctx.get("manual_parts_hold") or 0),
					}
				)

		if is_locked or not is_rebal_status or not in_filter:
			locked_entries.append(e)
			if se_name in conflicts_map and (is_locked or not is_rebal_status):
				conf = conflicts_map[se_name]
				leave_conflict_alerts.append(
					{
						"alert_type": "locked_conflict",
						"dedup_key": f"leave_conflict:locked:{se_name}",
						"schedule_entry": se_name,
						"repair_order": e.get("repair_order") or None,
						"assigned_technician": conf.get("assigned_technician"),
						"status": status,
						"assignment_locked": 1 if is_locked else 0,
						"conflict_dates": conf.get("conflict_dates") or [iso_date],
						"leave_names": conf.get("leave_names") or [],
						"message": (
							f"Locked/active entry {se_name} is assigned to {conf.get('assigned_technician')} "
							f"who has a leave conflict on {', '.join(conf.get('conflict_dates') or [iso_date])}."
						),
					}
				)
		else:
			unlocked_entries.append(e)

	if not unlocked_entries or not technicians:
		return {
			"success": True,
			"date": iso_date,
			"policy_mode": mode,
			"config": asdict(cfg),
			"before_spread_pct": before_spread,
			"after_spread_pct": before_spread,
			"exceeds_skew_threshold": before_spread >= cfg.auto_rebalance_skew_threshold_pct,
			"locked_count": len(locked_entries),
			"unlocked_count": len(unlocked_entries),
			"changes": [],
			"unchanged": [],
			"leave_conflict_alerts": leave_conflict_alerts,
			"context_notes": context_notes,
			"fairness_ledger_before": before_ledger,
			"fairness_ledger_after": before_ledger,
			"apply_payload": {"target_date": iso_date, "assignments": []},
		}

	skill_weights = compute_skill_scarcity_weights(skills, technicians)

	# Build simulated ledger & blocking schedule by removing unlocked entries first
	unlocked_names = {str(e["name"]) for e in unlocked_entries}
	sim_ledger: dict[str, dict[str, Any]] = {emp_id: dict(row) for emp_id, row in before_ledger.items()}
	entry_meta: dict[str, tuple[float, int]] = {}

	for e in unlocked_entries:
		se_name = str(e["name"])
		frt = _entry_frt_hours(e)
		day_mins = compute_entry_target_day_minutes(e, iso_date, shop_hours=shop_hours)
		entry_meta[se_name] = (frt, day_mins)

		curr_tech = str(e.get("assigned_technician") or "").strip()
		if curr_tech in sim_ledger:
			_ledger_add_or_sub(sim_ledger, curr_tech, -frt, -day_mins)

	# Blocking entries fixed during simulation = all window entries NOT in unlocked_names
	sim_blocking: list[dict[str, Any]] = [
		dict(e) for e in window_entries if str(e.get("name") or "") not in unlocked_names
	]

	# Order unlocked entries: leave conflicts -> comebacks -> scarcest qualified count -> longest duration -> earliest time -> name
	def _qualified_count(entry: Mapping[str, Any]) -> int:
		reqs = _normalize_required_skills(entry.get("required_skills"))
		return sum(1 for t in technicians if is_technician_qualified(t, reqs))

	ordered_unlocked = sorted(
		unlocked_entries,
		key=lambda e: (
			0 if str(e["name"]) in conflicts_map else 1,
			0 if _cint(e.get("is_comeback") or 0) else 1,
			_qualified_count(e),
			-_cint(e.get("estimated_duration") or 60),
			_parse_td(e.get("scheduled_time")) or timedelta(hours=8),
			str(e["name"]),
		),
	)

	changes: list[dict[str, Any]] = []
	unchanged: list[dict[str, Any]] = []
	apply_assignments: list[dict[str, Any]] = []

	for e in ordered_unlocked:
		se_name = str(e["name"])
		orig_tech = str(e.get("assigned_technician") or "").strip() or None
		frt, day_mins = entry_meta[se_name]

		decision = select_technician_for_slot(
			e,
			technicians=technicians,
			leaves_by_emp=leaves_by_emp,
			blocking_entries=sim_blocking,
			ledger=sim_ledger,
			skill_weights=skill_weights,
			ro_context=ro_context,
			shop_hours=shop_hours,
			config=cfg,
			policy_mode=mode,
		)
		chosen = decision.get("assigned_technician")

		if not chosen:
			# No feasible replacement; keep original in simulation so downstream blocks don't double-book
			if se_name in conflicts_map:
				conf = conflicts_map[se_name]
				leave_conflict_alerts.append(
					{
						"alert_type": "unresolvable_conflict",
						"dedup_key": f"leave_conflict:unresolvable:{se_name}",
						"schedule_entry": se_name,
						"repair_order": e.get("repair_order") or None,
						"assigned_technician": orig_tech,
						"status": e.get("status"),
						"assignment_locked": 0,
						"conflict_dates": conf.get("conflict_dates") or [iso_date],
						"leave_names": conf.get("leave_names") or [],
						"message": (
							f"Unlocked entry {se_name} has a leave conflict for {orig_tech} "
							f"and no feasible replacement technician is available."
						),
					}
				)
			unchanged.append(
				{
					"schedule_entry": se_name,
					"repair_order": e.get("repair_order") or None,
					"assigned_technician": orig_tech,
					"reason": decision.get("assignment_reason") or "No feasible technician available.",
				}
			)
			if orig_tech and orig_tech in sim_ledger:
				_ledger_add_or_sub(sim_ledger, orig_tech, frt, day_mins)
			sim_blocking.append(dict(e))
			continue

		sim_entry = dict(e)
		sim_entry["assigned_technician"] = chosen
		sim_blocking.append(sim_entry)
		if chosen in sim_ledger:
			_ledger_add_or_sub(sim_ledger, chosen, frt, day_mins)

		if chosen != orig_tech:
			reason_text = str(decision.get("assignment_reason") or "Rebalanced")
			if se_name in conflicts_map:
				reason_text = f"Leave conflict recovery ({orig_tech} on leave) — {reason_text}"
			changes.append(
				{
					"schedule_entry": se_name,
					"repair_order": e.get("repair_order") or None,
					"scheduled_time": str(e.get("scheduled_time") or ""),
					"from_tech": orig_tech,
					"to_tech": chosen,
					"assignment_mode": decision.get("assignment_mode") or "Rebalanced",
					"reason": reason_text,
					"leave_conflict_resolved": se_name in conflicts_map,
				}
			)
			apply_assignments.append(
				{
					"schedule_entry": se_name,
					"to_tech": chosen,
					"reason": reason_text,
				}
			)
		else:
			unchanged.append(
				{
					"schedule_entry": se_name,
					"repair_order": e.get("repair_order") or None,
					"assigned_technician": orig_tech,
					"reason": "Already optimal",
				}
			)

	after_spread = _compute_spread_pct(sim_ledger, profiles, on_duty_ids, mode)

	return {
		"success": True,
		"date": iso_date,
		"policy_mode": mode,
		"config": asdict(cfg),
		"before_spread_pct": before_spread,
		"after_spread_pct": after_spread,
		"exceeds_skew_threshold": before_spread >= cfg.auto_rebalance_skew_threshold_pct,
		"locked_count": len(locked_entries),
		"unlocked_count": len(unlocked_entries),
		"changes": changes,
		"unchanged": unchanged,
		"leave_conflict_alerts": leave_conflict_alerts,
		"context_notes": context_notes,
		"fairness_ledger_before": before_ledger,
		"fairness_ledger_after": sim_ledger,
		"apply_payload": {
			"target_date": iso_date,
			"assignments": apply_assignments,
		},
	}
