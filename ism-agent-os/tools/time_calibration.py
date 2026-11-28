"""Pure-Python operational time calibration engine for ISM Agent OS.

Owns RO-to-observation allocation, log-space Bayesian posterior shrinkage,
same-corner overlap learning, and alternating Gauss-Seidel ridge deconvolution.
Zero numpy/scipy or Frappe server dependencies.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Optional, Sequence

DEFAULT_CALIBRATION_CONFIG_PATH = Path(__file__).resolve().parent.parent / "rules" / "time_calibration.json"

DEFAULT_SIGMA = 0.30
SIGMA_CLAMP_MIN = 0.10
SIGMA_CLAMP_MAX = 0.80
ALPHA_CLAMP_MIN = 0.35
ALPHA_CLAMP_MAX = 1.00
MANUAL_ALPHA_CLAMP_MIN = 0.25
MANUAL_ALPHA_CLAMP_MAX = 1.00

ALLOC_SINGLE_JOB = "Single-Job Direct"
ALLOC_TECH_SCOPED = "Tech-Scoped Prorated"
ALLOC_RO_WIDE = "RO-Wide Prorated"
ALLOC_SUPPLEMENT_POST_APPROVAL = "Supplement Post-Approval"

DIAGNOSTIC_CORRECTION_PREFIX = "00"


@dataclass(frozen=True)
class TimeCalibrationConfig:
	"""Editable time calibration hyperparameters loaded from rules/time_calibration.json."""

	lookback_days: int = 365
	prior_strength: float = 5.0
	overlap_prior_strength: float = 5.0
	half_life_days: int = 180
	min_ratio: float = 0.20
	max_ratio: float = 4.00
	drift_alert_pct: float = 25.0
	drift_min_effective_samples: float = 3.0
	min_valid_session_hours: float = 5.0 / 60.0
	max_single_session_hours: float = 8.5
	sigma_clamp_min: float = SIGMA_CLAMP_MIN
	sigma_clamp_max: float = SIGMA_CLAMP_MAX
	alpha_clamp_min: float = ALPHA_CLAMP_MIN
	alpha_clamp_max: float = ALPHA_CLAMP_MAX
	outer_iterations: int = 10
	inner_sweeps: int = 25

	def validate(self) -> None:
		if self.lookback_days < 1 or self.lookback_days > 3650:
			raise ValueError("lookback_days must be between 1 and 3650.")
		if self.prior_strength < 0.5 or self.prior_strength > 50.0:
			raise ValueError("prior_strength must be between 0.5 and 50.0.")
		if self.overlap_prior_strength < 0.5 or self.overlap_prior_strength > 50.0:
			raise ValueError("overlap_prior_strength must be between 0.5 and 50.0.")
		if self.half_life_days < 14 or self.half_life_days > 1095:
			raise ValueError("half_life_days must be between 14 and 1095.")
		if not (0.05 <= self.min_ratio <= 0.90):
			raise ValueError("min_ratio must be between 0.05 and 0.90.")
		if not (1.20 <= self.max_ratio <= 10.0):
			raise ValueError("max_ratio must be between 1.20 and 10.0.")
		if self.min_ratio >= self.max_ratio:
			raise ValueError("min_ratio must be less than max_ratio.")
		if not (5.0 <= self.drift_alert_pct <= 100.0):
			raise ValueError("drift_alert_pct must be between 5.0 and 100.0.")
		if self.drift_min_effective_samples < 0.0:
			raise ValueError("drift_min_effective_samples cannot be negative.")
		if self.min_valid_session_hours <= 0.0:
			raise ValueError("min_valid_session_hours must be > 0.")
		if not (1.0 <= self.max_single_session_hours <= 24.0):
			raise ValueError("max_single_session_hours must be between 1.0 and 24.0.")
		if not (0.05 <= self.sigma_clamp_min < self.sigma_clamp_max <= 1.5):
			raise ValueError("sigma_clamp_min/max bounds are invalid.")
		if not (0.10 <= self.alpha_clamp_min < self.alpha_clamp_max <= 1.0):
			raise ValueError("alpha_clamp_min/max bounds are invalid.")
		if self.outer_iterations < 1 or self.inner_sweeps < 1:
			raise ValueError("outer_iterations and inner_sweeps must be >= 1.")


def load_time_calibration_config(path: Optional[str | Path] = None) -> TimeCalibrationConfig:
	"""Load and validate TimeCalibrationConfig from JSON (defaults to rules/time_calibration.json)."""
	cfg_path = Path(path) if path is not None else DEFAULT_CALIBRATION_CONFIG_PATH
	if not cfg_path.is_file():
		cfg = TimeCalibrationConfig()
		cfg.validate()
		return cfg

	raw = json.loads(cfg_path.read_text(encoding="utf-8"))
	if not isinstance(raw, dict):
		raise ValueError(f"Time calibration config must be a JSON object: {cfg_path}")

	cfg = TimeCalibrationConfig(
		lookback_days=int(raw.get("lookback_days", 365)),
		prior_strength=float(raw.get("prior_strength", 5.0)),
		overlap_prior_strength=float(raw.get("overlap_prior_strength", 5.0)),
		half_life_days=int(raw.get("half_life_days", 180)),
		min_ratio=float(raw.get("min_ratio", 0.20)),
		max_ratio=float(raw.get("max_ratio", 4.00)),
		drift_alert_pct=float(raw.get("drift_alert_pct", 25.0)),
		drift_min_effective_samples=float(raw.get("drift_min_effective_samples", 3.0)),
		min_valid_session_hours=float(raw.get("min_valid_session_hours", 5.0 / 60.0)),
		max_single_session_hours=float(raw.get("max_single_session_hours", 8.5)),
		sigma_clamp_min=float(raw.get("sigma_clamp_min", SIGMA_CLAMP_MIN)),
		sigma_clamp_max=float(raw.get("sigma_clamp_max", SIGMA_CLAMP_MAX)),
		alpha_clamp_min=float(raw.get("alpha_clamp_min", ALPHA_CLAMP_MIN)),
		alpha_clamp_max=float(raw.get("alpha_clamp_max", ALPHA_CLAMP_MAX)),
		outer_iterations=int(raw.get("outer_iterations", 10)),
		inner_sweeps=int(raw.get("inner_sweeps", 25)),
	)
	cfg.validate()
	return cfg


# ---------------------------------------------------------------------------
# Pure Helpers
# ---------------------------------------------------------------------------


def _flt(val: Any, precision: Optional[int] = None) -> float:
	if val is None or val == "" or isinstance(val, bool):
		num = 0.0
	else:
		try:
			num = float(val)
		except (TypeError, ValueError):
			num = 0.0
	if not math.isfinite(num):
		num = 0.0
	return round(num, precision) if precision is not None else num


def _cint(val: Any) -> int:
	if val is None or val == "":
		return 0
	if isinstance(val, bool):
		return int(val)
	try:
		return int(float(val))
	except (TypeError, ValueError):
		return 0


def _parse_dt(val: Any) -> Optional[datetime]:
	if val is None or val == "":
		return None
	if isinstance(val, datetime):
		return val.replace(tzinfo=None)
	text = str(val).strip()
	if not text:
		return None
	text = text.replace("T", " ").rstrip("Z")
	for fmt in (
		"%Y-%m-%d %H:%M:%S.%f",
		"%Y-%m-%d %H:%M:%S",
		"%Y-%m-%d %H:%M",
		"%Y-%m-%d",
	):
		try:
			return datetime.strptime(text, fmt)
		except ValueError:
			continue
	try:
		return datetime.fromisoformat(text).replace(tzinfo=None)
	except ValueError:
		return None


def _parse_td(val: Any) -> Optional[timedelta]:
	if val is None or val == "":
		return None
	if isinstance(val, timedelta):
		return val
	parts = str(val).strip().split(":")
	if len(parts) < 2:
		return None
	try:
		h = int(parts[0])
		m = int(parts[1])
		s = int(float(parts[2])) if len(parts) > 2 else 0
		return timedelta(hours=h, minutes=m, seconds=s)
	except ValueError:
		return None


def is_diagnostic_service(service_row: dict[str, Any], pkg_meta: Optional[dict[str, Any]] = None) -> bool:
	"""Return True when a service/package is diagnostic or explicitly excluded from calibration."""
	if pkg_meta and _cint(pkg_meta.get("exclude_from_time_calibration")) == 1:
		return True
	if _cint(service_row.get("exclude_from_time_calibration")) == 1:
		return True

	code = str(
		service_row.get("correction_code")
		or (pkg_meta.get("correction_code") if pkg_meta else "")
		or ""
	).strip()
	if code.startswith(DIAGNOSTIC_CORRECTION_PREFIX):
		return True

	for candidate in (
		service_row.get("service_title", ""),
		service_row.get("package_name", ""),
		pkg_meta.get("package_name", "") if pkg_meta else "",
	):
		if candidate and "diagnostic" in str(candidate).lower():
			return True

	return False


def _subtract_intervals(
	base_start: datetime,
	base_end: datetime,
	exclude_intervals: Sequence[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
	if base_end <= base_start:
		return []
	if not exclude_intervals:
		return [(base_start, base_end)]

	clipped: list[tuple[datetime, datetime]] = []
	for ex_s, ex_e in exclude_intervals:
		if ex_s is None or ex_e is None or ex_e <= ex_s:
			continue
		s = max(base_start, ex_s)
		e = min(base_end, ex_e)
		if e > s:
			clipped.append((s, e))

	if not clipped:
		return [(base_start, base_end)]

	clipped.sort(key=lambda pair: (pair[0], pair[1]))
	merged: list[tuple[datetime, datetime]] = [clipped[0]]
	for s, e in clipped[1:]:
		prev_s, prev_e = merged[-1]
		if s <= prev_e:
			merged[-1] = (prev_s, max(prev_e, e))
		else:
			merged.append((s, e))

	result: list[tuple[datetime, datetime]] = []
	cursor = base_start
	for ex_s, ex_e in merged:
		if ex_s > cursor:
			result.append((cursor, ex_s))
		cursor = max(cursor, ex_e)
	if cursor < base_end:
		result.append((cursor, base_end))
	return result


def _calculate_net_working_hours(
	start_dt: datetime,
	end_dt: datetime,
	*,
	shop_hours: Optional[dict[str, Any]] = None,
	max_single_session_hours: float = 8.5,
) -> tuple[float, bool, str]:
	if end_dt <= start_dt:
		return (0.0, False, "")

	shop = shop_hours or {}
	op_start = _parse_td(shop.get("operating_hours_start")) or timedelta(hours=8)
	op_end = _parse_td(shop.get("operating_hours_end")) or timedelta(hours=17)
	break_start = _parse_td(shop.get("break_start"))
	break_end = _parse_td(shop.get("break_end"))
	holidays = set(shop.get("holiday_dates") or ())

	def _lunch_overlap(seg_s: datetime, seg_e: datetime, day_date: date) -> float:
		if break_start is None or break_end is None or break_end <= break_start:
			return 0.0
		midnight = datetime.combine(day_date, time.min)
		ov_s = max(seg_s, midnight + break_start)
		ov_e = min(seg_e, midnight + break_end)
		return max(0.0, (ov_e - ov_s).total_seconds() / 3600.0)

	raw_hours = (end_dt - start_dt).total_seconds() / 3600.0
	spans_overnight = start_dt.date() != end_dt.date()
	needs_review = False
	flag_reason = ""

	if not spans_overnight:
		net_hours = max(0.0, raw_hours - _lunch_overlap(start_dt, end_dt, start_dt.date()))
	else:
		needs_review = True
		flag_reason = "Overnight / Multi-Day Session"
		net_hours = 0.0
		cur_date = start_dt.date()
		end_date = end_dt.date()
		while cur_date <= end_date:
			if str(cur_date) not in holidays:
				midnight = datetime.combine(cur_date, time.min)
				win_s = max(start_dt, midnight + op_start)
				win_e = min(end_dt, midnight + op_end)
				if win_e > win_s:
					seg_h = (win_e - win_s).total_seconds() / 3600.0
					seg_h -= _lunch_overlap(win_s, win_e, cur_date)
					net_hours += max(0.0, seg_h)
			cur_date += timedelta(days=1)

	if net_hours > max_single_session_hours:
		needs_review = True
		if not flag_reason:
			flag_reason = "Oversized Session"

	return (round(net_hours, 4), needs_review, flag_reason)


# ---------------------------------------------------------------------------
# Pure Mathematical Estimators
# ---------------------------------------------------------------------------


def compute_bayesian_package_posterior(
	*,
	frt_minutes: float,
	observations: Sequence[dict[str, Any]],
	prior_sigma: float = DEFAULT_SIGMA,
	prior_strength: float = 5.0,
	half_life_days: int = 180,
	drift_alert_pct: float = 25.0,
	drift_min_samples: float = 3.0,
	sigma_clamp_min: float = SIGMA_CLAMP_MIN,
	sigma_clamp_max: float = SIGMA_CLAMP_MAX,
) -> dict[str, Any]:
	"""Compute log-space Bayesian posterior median, sigma, realization ratio, and drift alert.

	Same-corner bundled observations (`same_group_job_count >= 2`) are excluded to protect
	solo package baselines from teardown overlap drag.
	"""
	frt_min = _flt(frt_minutes)
	if frt_min <= 0:
		return {
			"calibrated_median_minutes": 0.0,
			"calibrated_sigma": 0.0,
			"frt_realization_ratio": 0.0,
			"effective_sample_count": 0.0,
			"drift_alert": 0,
		}

	n0 = max(0.0, _flt(prior_strength))
	half_life = max(1.0, float(half_life_days))
	sigma_0 = max(sigma_clamp_min, min(sigma_clamp_max, _flt(prior_sigma) or DEFAULT_SIGMA))

	weighted_logs: list[tuple[float, float]] = []
	total_weight = 0.0

	for obs in observations or ():
		if _cint(obs.get("same_group_job_count", 1)) >= 2:
			continue

		t_min = _flt(obs.get("allocated_minutes"))
		if t_min <= 0:
			t_hours = _flt(obs.get("allocated_hours"))
			t_min = t_hours * 60.0 if t_hours > 0 else 0.0
		if t_min <= 0:
			continue

		conf = _flt(obs.get("confidence_score", 1.0))
		if conf <= 0:
			continue

		age_days = max(0.0, _flt(obs.get("age_days", 0.0)))
		decay = 2.0 ** (-age_days / half_life)
		w_r = conf * decay
		if w_r <= 0:
			continue

		weighted_logs.append((w_r, math.log(t_min)))
		total_weight += w_r

	if total_weight <= 0:
		return {
			"calibrated_median_minutes": 0.0,
			"calibrated_sigma": 0.0,
			"frt_realization_ratio": 0.0,
			"effective_sample_count": 0.0,
			"drift_alert": 0,
		}

	log_frt = math.log(frt_min)
	denom = n0 + total_weight
	mu_post = (n0 * log_frt + sum(w * log_t for w, log_t in weighted_logs)) / denom
	calibrated_median_minutes = math.exp(mu_post)

	sq_dev = sum(w * ((log_t - mu_post) ** 2) for w, log_t in weighted_logs)
	var_post = (n0 * (sigma_0**2) + sq_dev) / denom
	sigma_post = math.sqrt(max(0.0, var_post))
	calibrated_sigma = max(sigma_clamp_min, min(sigma_clamp_max, sigma_post))

	ratio = calibrated_median_minutes / frt_min
	drift_alert = 1 if (abs(ratio - 1.0) * 100.0 >= _flt(drift_alert_pct) and total_weight >= drift_min_samples) else 0

	return {
		"calibrated_median_minutes": _flt(calibrated_median_minutes, 1),
		"calibrated_sigma": _flt(calibrated_sigma, 3),
		"frt_realization_ratio": _flt(ratio, 2),
		"effective_sample_count": _flt(total_weight, 2),
		"drift_alert": drift_alert,
	}


def compute_overlap_group_posterior(
	*,
	buckets: Sequence[dict[str, Any]],
	overlap_prior_strength: float = 5.0,
	half_life_days: int = 180,
	alpha_clamp_min: float = ALPHA_CLAMP_MIN,
	alpha_clamp_max: float = ALPHA_CLAMP_MAX,
) -> dict[str, Any]:
	"""Compute shrunk same-corner overlap factor alpha_g in [0.35, 1.0] from clean bundle buckets."""
	m0 = max(0.0, _flt(overlap_prior_strength))
	half_life = max(1.0, float(half_life_days))

	weighted_sum = 0.0
	total_weight = 0.0
	valid_count = 0

	for bucket in buckets or ():
		obs_h = _flt(bucket.get("observed_bucket_hours"))
		pri_h = _flt(bucket.get("primary_baseline_hours"))
		sec_h = _flt(bucket.get("secondary_baseline_hours"))
		if obs_h <= 0 or pri_h <= 0 or sec_h <= 0:
			continue

		raw_alpha = (obs_h - pri_h) / sec_h
		alpha_hat = max(alpha_clamp_min, min(alpha_clamp_max, raw_alpha))

		age_days = max(0.0, _flt(bucket.get("age_days", 0.0)))
		decay = 2.0 ** (-age_days / half_life)
		if decay <= 0:
			continue

		weighted_sum += decay * alpha_hat
		total_weight += decay
		valid_count += 1

	if total_weight <= 0:
		return {
			"calibrated_overlap_factor": alpha_clamp_max,
			"bundle_sample_count": 0,
			"effective_bundle_weight": 0.0,
		}

	alpha_g = (m0 * alpha_clamp_max + weighted_sum) / (m0 + total_weight)
	alpha_g = max(alpha_clamp_min, min(alpha_clamp_max, alpha_g))

	return {
		"calibrated_overlap_factor": _flt(alpha_g, 3),
		"bundle_sample_count": valid_count,
		"effective_bundle_weight": _flt(total_weight, 2),
	}


def solve_alternating_ridge_deconvolution(
	*,
	pools: Sequence[dict[str, Any]],
	package_frts: dict[str, float],
	package_prior_sigmas: Optional[dict[str, float]] = None,
	initial_alphas: Optional[dict[str, float]] = None,
	manual_alphas: Optional[dict[str, float]] = None,
	prior_strength: float = 5.0,
	overlap_prior_strength: float = 5.0,
	half_life_days: int = 180,
	min_ratio: float = 0.20,
	max_ratio: float = 4.00,
	drift_alert_pct: float = 25.0,
	drift_min_samples: float = 3.0,
	sigma_clamp_min: float = SIGMA_CLAMP_MIN,
	sigma_clamp_max: float = SIGMA_CLAMP_MAX,
	alpha_clamp_min: float = ALPHA_CLAMP_MIN,
	alpha_clamp_max: float = ALPHA_CLAMP_MAX,
	outer_iterations: int = 10,
	inner_sweeps: int = 25,
) -> dict[str, Any]:
	"""Alternating Gauss-Seidel ridge deconvolution solver for bundled RO pools.

	Models each clean RO/tech pool `r` as:
		sum_{b in buckets(r)} (mu_{b,1} + alpha_{g(b)} * sum_{m >= 2} mu_{b,m}) ~= T_r
	with recency decay d_r = 2^(-age_days / H), package ridge penalty lambda_j = prior_strength
	toward FRT_j, and overlap scalar ridge penalty m_0 = overlap_prior_strength toward 1.0.
	"""
	valid_frts = {str(pkg): _flt(h) for pkg, h in (package_frts or {}).items() if _flt(h) > 0}
	prior_sigmas = {
		pkg: max(sigma_clamp_min, min(sigma_clamp_max, _flt((package_prior_sigmas or {}).get(pkg, DEFAULT_SIGMA))))
		for pkg in valid_frts
	}
	lam = max(1e-6, _flt(prior_strength))
	m0 = max(1e-6, _flt(overlap_prior_strength))
	half_life = max(1.0, float(half_life_days))
	min_r = max(0.05, _flt(min_ratio))
	max_r = max(min_r, _flt(max_ratio))

	manual_map = {
		str(g).strip().upper(): _flt(v)
		for g, v in (manual_alphas or {}).items()
		if str(g or "").strip() and _flt(v) > 0
	}
	alphas: dict[str, float] = {}
	for g, v in (initial_alphas or {}).items():
		code = str(g or "").strip().upper()
		if code:
			alphas[code] = max(alpha_clamp_min, min(alpha_clamp_max, _flt(v) or alpha_clamp_max))
	for g, v in manual_map.items():
		alphas[g] = v

	prepared_pools: list[dict[str, Any]] = []
	observed_packages: set[str] = set()
	observed_groups: set[str] = set()

	for pool in pools or ():
		total_h = _flt(pool.get("total_hours"))
		raw_items = list(pool.get("items") or [])
		if total_h <= 0 or not raw_items:
			continue

		if pool.get("decay_weight") is not None:
			decay = _flt(pool["decay_weight"])
		else:
			age_days = max(0.0, _flt(pool.get("age_days", 0.0)))
			decay = 2.0 ** (-age_days / half_life)
		if decay <= 0:
			continue

		buckets: dict[str, list[int]] = {}
		norm_items: list[dict[str, Any]] = []
		for idx, it in enumerate(raw_items):
			pkg = str(it.get("package") or "").strip() or None
			if pkg and pkg not in valid_frts:
				pkg = None
			if pkg:
				observed_packages.add(pkg)

			grp = str(it.get("overlap_group") or "").strip().upper() or None
			bkey = str(it.get("bucket_key") or "").strip() or None
			if bkey and not grp and ":" in bkey:
				grp = bkey.split(":", 1)[0].strip().upper() or None

			item_frt = valid_frts[pkg] if pkg else _flt(it.get("frt_hours"))
			entry = {
				"package": pkg,
				"frt_hours": item_frt,
				"overlap_group": grp,
				"bucket_key": bkey,
				"explicit_primary": it.get("is_overlap_primary"),
				"is_secondary": False,
			}
			norm_items.append(entry)
			if bkey:
				buckets.setdefault(bkey, []).append(idx)

		for _bkey, indices in buckets.items():
			if len(indices) < 2:
				continue
			grp = norm_items[indices[0]]["overlap_group"]
			if grp:
				observed_groups.add(grp)
				alphas.setdefault(grp, manual_map.get(grp, alpha_clamp_max))

			explicit_primaries = [i for i in indices if _cint(norm_items[i]["explicit_primary"]) == 1]
			if len(explicit_primaries) == 1:
				primary_idx = explicit_primaries[0]
			else:
				primary_idx = max(indices, key=lambda i: (norm_items[i]["frt_hours"], -i))

			for i in indices:
				norm_items[i]["is_secondary"] = i != primary_idx

		prepared_pools.append(
			{
				"total_hours": total_h,
				"decay": decay,
				"items": norm_items,
			}
		)

	if not prepared_pools or not observed_packages:
		return {
			"packages": {},
			"overlap_groups": {},
			"pools_processed": len(prepared_pools),
		}

	active_packages = sorted(observed_packages)
	mu: dict[str, float] = {pkg: valid_frts[pkg] for pkg in active_packages}

	pkg_to_pools: dict[str, list[int]] = {pkg: [] for pkg in active_packages}
	for p_idx, pool in enumerate(prepared_pools):
		seen_in_pool: set[str] = set()
		for it in pool["items"]:
			pkg = it["package"]
			if pkg and pkg not in seen_in_pool:
				seen_in_pool.add(pkg)
				pkg_to_pools[pkg].append(p_idx)

	def _build_design_rows() -> tuple[list[dict[str, float]], list[float]]:
		a_rows: list[dict[str, float]] = []
		y_targets: list[float] = []
		for pool in prepared_pools:
			coeff_map: dict[str, float] = {}
			adhoc_const = 0.0
			for it in pool["items"]:
				grp = it["overlap_group"]
				c = alphas.get(grp, alpha_clamp_max) if (it["is_secondary"] and grp) else 1.0
				pkg = it["package"]
				if pkg:
					coeff_map[pkg] = coeff_map.get(pkg, 0.0) + c
				else:
					adhoc_const += c * it["frt_hours"]
			a_rows.append(coeff_map)
			y_targets.append(max(0.0, pool["total_hours"] - adhoc_const))
		return (a_rows, y_targets)

	n_outer = max(1, int(outer_iterations))
	n_inner = max(1, int(inner_sweeps))

	for outer_idx in range(n_outer):
		prev_mu = dict(mu)
		prev_alphas = dict(alphas)

		a_rows, y_targets = _build_design_rows()
		pool_preds = [
			sum(coeff * mu[pkg] for pkg, coeff in a_rows[p_idx].items())
			for p_idx in range(len(prepared_pools))
		]

		for _sweep in range(n_inner):
			max_delta = 0.0
			for pkg in active_packages:
				p_indices = pkg_to_pools[pkg]
				if not p_indices:
					continue
				frt_j = valid_frts[pkg]
				cur_mu = mu[pkg]
				h_jj = lam
				rhs = lam * frt_j

				for p_idx in p_indices:
					a_rj = a_rows[p_idx].get(pkg, 0.0)
					if a_rj == 0.0:
						continue
					d_r = prepared_pools[p_idx]["decay"]
					pred_without_j = pool_preds[p_idx] - a_rj * cur_mu
					residual = y_targets[p_idx] - pred_without_j
					h_jj += d_r * a_rj * a_rj
					rhs += d_r * a_rj * residual

				lo = min_r * frt_j
				hi = max_r * frt_j
				new_mu = max(lo, min(hi, rhs / h_jj))
				delta = new_mu - cur_mu
				if abs(delta) > 0.0:
					mu[pkg] = new_mu
					if abs(delta) > max_delta:
						max_delta = abs(delta)
					for p_idx in p_indices:
						a_rj = a_rows[p_idx].get(pkg, 0.0)
						if a_rj != 0.0:
							pool_preds[p_idx] += a_rj * delta

			if max_delta < 1e-6:
				break

		for grp in sorted(observed_groups):
			if grp in manual_map:
				alphas[grp] = manual_map[grp]
				continue

			num = m0 * alpha_clamp_max
			den = m0
			for pool in prepared_pools:
				s_rg = 0.0
				other_pred = 0.0
				for it in pool["items"]:
					pkg = it["package"]
					est_h = mu[pkg] if pkg else it["frt_hours"]
					if it["is_secondary"] and it["overlap_group"] == grp:
						s_rg += est_h
					else:
						it_grp = it["overlap_group"]
						c = alphas.get(it_grp, alpha_clamp_max) if (it["is_secondary"] and it_grp) else 1.0
						other_pred += c * est_h

				if s_rg <= 0.0:
					continue
				d_r = pool["decay"]
				e_rg = pool["total_hours"] - other_pred
				num += d_r * s_rg * e_rg
				den += d_r * s_rg * s_rg

			alpha_new = num / den if den > 0 else alpha_clamp_max
			alphas[grp] = max(alpha_clamp_min, min(alpha_clamp_max, alpha_new))

		if outer_idx >= 2:
			max_mu_chg = max((abs(mu[p] - prev_mu[p]) for p in active_packages), default=0.0)
			max_alpha_chg = max(
				(abs(alphas.get(g, alpha_clamp_max) - prev_alphas.get(g, alpha_clamp_max)) for g in observed_groups),
				default=0.0,
			)
			if max_mu_chg < 1e-4 and max_alpha_chg < 1e-4:
				break

	pool_final_preds: list[float] = []
	for pool in prepared_pools:
		pred = 0.0
		for it in pool["items"]:
			pkg = it["package"]
			est_h = mu[pkg] if pkg else it["frt_hours"]
			grp = it["overlap_group"]
			c = alphas.get(grp, alpha_clamp_max) if (it["is_secondary"] and grp) else 1.0
			pred += c * est_h
		pool_final_preds.append(pred)

	pkg_results: dict[str, dict[str, Any]] = {}
	for pkg in active_packages:
		frt_j = valid_frts[pkg]
		mu_j = mu[pkg]
		sigma_0 = prior_sigmas[pkg]

		eff_w = 0.0
		sq_log_resid = 0.0
		for p_idx in pkg_to_pools[pkg]:
			pool = prepared_pools[p_idx]
			k_r = max(1, len(pool["items"]))
			w_rj = pool["decay"] * (1.0 / float(k_r))
			eff_w += w_rj

			pred_r = pool_final_preds[p_idx]
			if pred_r > 0 and pool["total_hours"] > 0:
				log_resid = math.log(pool["total_hours"] / pred_r)
				sq_log_resid += w_rj * (log_resid**2)

		var_post = (lam * (sigma_0**2) + sq_log_resid) / (lam + eff_w)
		sigma_post = max(sigma_clamp_min, min(sigma_clamp_max, math.sqrt(max(0.0, var_post))))

		median_min = _flt(mu_j * 60.0, 1)
		ratio = _flt(mu_j / frt_j, 2)
		drift = 1 if (abs(ratio - 1.0) * 100.0 >= _flt(drift_alert_pct) and eff_w >= drift_min_samples) else 0

		pkg_results[pkg] = {
			"calibrated_hours": _flt(mu_j, 4),
			"calibrated_median_minutes": median_min,
			"calibrated_sigma": _flt(sigma_post, 3),
			"frt_realization_ratio": ratio,
			"effective_sample_count": _flt(eff_w, 2),
			"drift_alert": drift,
		}

	group_results: dict[str, dict[str, Any]] = {}
	for grp in sorted(observed_groups):
		sample_count = 0
		eff_bundle_weight = 0.0
		for pool in prepared_pools:
			has_sec = any(it["is_secondary"] and it["overlap_group"] == grp for it in pool["items"])
			if has_sec:
				sample_count += 1
				eff_bundle_weight += pool["decay"]
		cal_alpha = _flt(alphas.get(grp, alpha_clamp_max), 3)
		eff_alpha = _flt(manual_map[grp], 3) if grp in manual_map else cal_alpha
		group_results[grp] = {
			"calibrated_overlap_factor": cal_alpha,
			"effective_overlap_factor": eff_alpha,
			"bundle_sample_count": sample_count,
			"effective_bundle_weight": _flt(eff_bundle_weight, 2),
		}

	return {
		"packages": pkg_results,
		"overlap_groups": group_results,
		"pools_processed": len(prepared_pools),
	}


# ---------------------------------------------------------------------------
# In-Memory RO Allocator & End-to-End Analysis
# ---------------------------------------------------------------------------


def _resolve_overlap_bucket(
	svc: dict[str, Any],
	pkg_meta: Optional[dict[str, Any]],
) -> tuple[Optional[str], Optional[str], Optional[str]]:
	group = str(
		svc.get("derived_overlap_group")
		or (pkg_meta.get("overlap_group") if pkg_meta else "")
		or (pkg_meta.get("derived_overlap_group") if pkg_meta else "")
		or ""
	).strip().upper() or None
	if not group:
		code = str(svc.get("correction_code") or (pkg_meta.get("correction_code") if pkg_meta else "") or "").strip()
		if len(code) >= 4 and code[:4].isdigit():
			group = code[:4]

	label = str(
		svc.get("derived_overlap_label")
		or (pkg_meta.get("derived_overlap_label") if pkg_meta else "")
		or group
		or ""
	).strip() or group

	if not group:
		return (None, None, None)

	pos = str(svc.get("service_position") or "None").strip() or "None"
	return (group, label, f"{group}:{pos}")


def _compute_base_weight_and_frt(
	svc: dict[str, Any],
	pkg_meta: Optional[dict[str, Any]],
	default_labor_rate: float,
) -> tuple[float, float]:
	pkg_cal_min = _flt(pkg_meta.get("calibrated_median_minutes")) if pkg_meta else 0.0
	pkg_frt_h = _flt(pkg_meta.get("standard_labor_hours")) if pkg_meta else 0.0
	row_frt_h = _flt(svc.get("labor_hours"))
	row_labor_amt = _flt(svc.get("labor_amount"))
	imputed_h = (row_labor_amt / default_labor_rate) if (row_labor_amt > 0 and default_labor_rate > 0) else 0.0

	if pkg_cal_min > 0:
		base_weight = pkg_cal_min / 60.0
	elif pkg_frt_h > 0:
		base_weight = pkg_frt_h
	elif row_frt_h > 0:
		base_weight = row_frt_h
	elif imputed_h > 0:
		base_weight = imputed_h
	else:
		base_weight = 0.0

	if pkg_frt_h > 0:
		frt_hours = pkg_frt_h
	elif row_frt_h > 0:
		frt_hours = row_frt_h
	elif imputed_h > 0:
		frt_hours = imputed_h
	else:
		frt_hours = 0.0

	return (base_weight, frt_hours)


def _resolve_supplement_approved_at(
	ro: dict[str, Any],
	concrete_supplements: Sequence[dict[str, Any]],
	earliest_pickup: Optional[datetime],
) -> Optional[datetime]:
	auth_times = [dt for s in concrete_supplements if (dt := _parse_dt(s.get("authorized_at"))) is not None]
	if auth_times:
		return min(auth_times)

	log_times: list[datetime] = []
	for log in ro.get("approval_logs") or ():
		dt = _parse_dt(log.get("approval_datetime"))
		if dt is None:
			continue
		if earliest_pickup is None or dt > earliest_pickup:
			log_times.append(dt)
	return min(log_times) if log_times else None


def _detect_mid_job_supplement_mixed(
	ro: dict[str, Any],
	pre_sup_concrete: Sequence[dict[str, Any]],
	concrete_supplements: Sequence[dict[str, Any]],
	sessions: Sequence[dict[str, Any]],
) -> bool:
	if not pre_sup_concrete or not concrete_supplements or not sessions:
		return False

	anchors: list[datetime] = []
	for sup in concrete_supplements:
		dt = _parse_dt(sup.get("authorized_at")) or _parse_dt(sup.get("creation"))
		if dt is not None:
			anchors.append(dt)

	earliest_pickup = min((s["from_time"] for s in sessions if s.get("from_time") is not None), default=None)
	for log in ro.get("approval_logs") or ():
		dt = _parse_dt(log.get("approval_datetime"))
		if dt is not None and earliest_pickup is not None and dt > earliest_pickup:
			anchors.append(dt)

	for sess in sessions:
		f_dt = sess["from_time"]
		t_dt = sess["to_time"]
		if f_dt is None or t_dt is None:
			continue
		for ts in anchors:
			if f_dt < ts < t_dt:
				return True
	return False


def allocate_ro_pools(
	ro: dict[str, Any],
	*,
	pkg_map: dict[str, dict[str, Any]],
	overlap_factors: dict[str, float],
	default_labor_rate: float,
	shop_hours: Optional[dict[str, Any]],
	config: TimeCalibrationConfig,
	ref_now: datetime,
	cross_ro_tech_logs: Optional[dict[str, list[tuple[str, datetime, datetime]]]] = None,
) -> dict[str, Any]:
	"""Allocate a completed RO's closed time logs into clean pools, solo observations, and flagged items."""
	ro_name = str(ro.get("name") or "")
	all_services = list(ro.get("services") or ())
	approved_completed = [
		s for s in all_services if s.get("status") == "Approved" and _cint(s.get("is_completed")) == 1
	]
	concrete_services = [
		s for s in approved_completed if not is_diagnostic_service(s, pkg_map.get(s.get("service_package") or ""))
	]
	if not concrete_services:
		return {"clean_pools": [], "solo_observations": [], "flagged_items": [], "discovered_groups": {}}

	pre_sup_concrete = [
		s
		for s in all_services
		if s.get("status") == "Approved"
		and _cint(s.get("is_supplement")) == 0
		and not is_diagnostic_service(s, pkg_map.get(s.get("service_package") or ""))
	]
	concrete_supplements = [s for s in concrete_services if _cint(s.get("is_supplement")) == 1]

	# Extract closed sessions; record any explicitly excluded or needs_review sessions
	raw_sessions: list[dict[str, Any]] = []
	flagged_items: list[dict[str, Any]] = []
	ro_has_excluded_or_review_log = False
	ro_log_flag_reason = ""

	for tl in ro.get("time_logs") or ():
		if str(tl.get("session_status") or "Closed").strip() == "Open":
			continue
		f_dt = _parse_dt(tl.get("from_time"))
		t_dt = _parse_dt(tl.get("to_time"))
		t_hrs = _flt(tl.get("time_in_hours"))
		if (not f_dt or not t_dt or t_dt <= f_dt) and t_hrs <= 0:
			continue

		is_excluded = _cint(tl.get("exclude_from_calibration")) == 1
		is_review = _cint(tl.get("needs_review")) == 1 or _cint(tl.get("spans_overnight")) == 1
		reason = str(tl.get("flag_reason") or "").strip()
		if is_excluded:
			reason = reason or "Excluded from Calibration"
		elif is_review:
			reason = reason or "Session Needs Review"

		if is_excluded or is_review:
			ro_has_excluded_or_review_log = True
			if not ro_log_flag_reason:
				ro_log_flag_reason = reason
			flagged_items.append(
				{
					"repair_order": ro_name,
					"time_log": tl.get("name"),
					"technician": tl.get("technician"),
					"from_time": tl.get("from_time"),
					"to_time": tl.get("to_time"),
					"time_in_hours": round(t_hrs, 3),
					"needs_review": 1 if is_review else 0,
					"exclude_from_calibration": 1 if is_excluded else 0,
					"flag_reason": reason,
				}
			)

		raw_sessions.append(
			{
				"name": tl.get("name"),
				"from_time": f_dt,
				"to_time": t_dt,
				"time_in_hours": t_hrs,
				"technician": tl.get("technician") or None,
				"needs_review": is_review,
				"exclude_from_calibration": is_excluded,
				"flag_reason": reason,
			}
		)

	# Legacy fallback for ROs completed before time_logs existed
	if not raw_sessions and _flt(ro.get("total_bay_hours")) > 0:
		p_up = _parse_dt(ro.get("picked_up_at"))
		p_dk = _parse_dt(ro.get("parked_at"))
		if p_up and p_dk and p_dk > p_up:
			raw_sessions.append(
				{
					"name": None,
					"from_time": p_up,
					"to_time": p_dk,
					"time_in_hours": _flt(ro.get("total_bay_hours")),
					"technician": None,
					"needs_review": False,
					"exclude_from_calibration": False,
					"flag_reason": "",
				}
			)

	raw_sessions.sort(key=lambda s: (s["from_time"] or datetime.min, s["to_time"] or datetime.min))
	if not raw_sessions:
		return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}

	if ro_has_excluded_or_review_log:
		return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}

	# RO-level quality guards
	if _cint(ro.get("manual_parts_hold")) == 1:
		flagged_items.append({"repair_order": ro_name, "time_log": None, "flag_reason": "Manual Parts Hold Active"})
		return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}

	earliest_pickup = min((s["from_time"] for s in raw_sessions if s["from_time"] is not None), default=None)
	is_diag_to_supplement = False
	clip_start_at: Optional[datetime] = None
	if concrete_supplements and not pre_sup_concrete:
		sup_approved_at = _resolve_supplement_approved_at(ro, concrete_supplements, earliest_pickup)
		if sup_approved_at is not None:
			is_diag_to_supplement = True
			clip_start_at = sup_approved_at

	if _detect_mid_job_supplement_mixed(ro, pre_sup_concrete, concrete_supplements, raw_sessions):
		flagged_items.append({"repair_order": ro_name, "time_log": None, "flag_reason": "Mid-Job Supplement Mixed"})
		return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}

	# Evaluate net hours per session
	eval_sessions: list[dict[str, Any]] = []
	for sess in raw_sessions:
		f_dt = sess["from_time"]
		t_dt = sess["to_time"]
		if clip_start_at is not None and f_dt and t_dt:
			eff_start = max(f_dt, clip_start_at)
			if t_dt <= eff_start:
				continue
			overlaps: list[tuple[datetime, datetime]] = []
			if sess["technician"] and cross_ro_tech_logs:
				for other_ro, os_dt, oe_dt in cross_ro_tech_logs.get(sess["technician"], ()):
					if other_ro != ro_name and os_dt < t_dt and oe_dt > eff_start:
						overlaps.append((os_dt, oe_dt))
			segments = _subtract_intervals(eff_start, t_dt, overlaps)
			net_h = 0.0
			for seg_s, seg_e in segments:
				seg_h, seg_rev, seg_reason = _calculate_net_working_hours(
					seg_s,
					seg_e,
					shop_hours=shop_hours,
					max_single_session_hours=config.max_single_session_hours,
				)
				net_h += seg_h
				if seg_rev:
					flagged_items.append(
						{
							"repair_order": ro_name,
							"time_log": sess["name"],
							"flag_reason": seg_reason or "Session Needs Review",
						}
					)
					return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}
		elif sess["time_in_hours"] > 0:
			net_h = sess["time_in_hours"]
			if net_h > config.max_single_session_hours:
				flagged_items.append(
					{
						"repair_order": ro_name,
						"time_log": sess["name"],
						"time_in_hours": round(net_h, 3),
						"flag_reason": "Oversized Session",
					}
				)
				return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}
		elif f_dt and t_dt:
			net_h, seg_rev, seg_reason = _calculate_net_working_hours(
				f_dt,
				t_dt,
				shop_hours=shop_hours,
				max_single_session_hours=config.max_single_session_hours,
			)
			if seg_rev:
				flagged_items.append(
					{
						"repair_order": ro_name,
						"time_log": sess["name"],
						"flag_reason": seg_reason or "Session Needs Review",
					}
				)
				return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}
		else:
			continue

		eval_sessions.append(
			{
				"from_time": max(f_dt, clip_start_at) if (clip_start_at and f_dt) else f_dt,
				"to_time": t_dt,
				"net_hours": round(net_h, 4),
				"technician": sess["technician"],
			}
		)

	ro_net_active_hours = round(sum(s["net_hours"] for s in eval_sessions), 4)
	if ro_net_active_hours < config.min_valid_session_hours:
		flagged_items.append(
			{
				"repair_order": ro_name,
				"time_log": None,
				"time_in_hours": round(ro_net_active_hours, 3),
				"flag_reason": "Session Too Short",
			}
		)
		return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}

	# Resolve base weights, FRT hours, and overlap buckets
	service_meta: list[dict[str, Any]] = []
	discovered_groups: dict[str, str] = {}
	for svc in concrete_services:
		pkg_name = svc.get("service_package") or None
		pkg_meta = pkg_map.get(pkg_name) if pkg_name else None
		base_weight, frt_hours = _compute_base_weight_and_frt(svc, pkg_meta, default_labor_rate)
		if base_weight <= 0:
			flagged_items.append(
				{
					"repair_order": ro_name,
					"time_log": None,
					"flag_reason": "Zero-Weight Line Present",
				}
			)
			return {"clean_pools": [], "solo_observations": [], "flagged_items": flagged_items, "discovered_groups": {}}

		grp_code, grp_label, bucket_key = _resolve_overlap_bucket(svc, pkg_meta)
		if grp_code:
			discovered_groups[grp_code] = grp_label or grp_code
		service_meta.append(
			{
				"row": svc,
				"package": pkg_name,
				"base_weight": base_weight,
				"frt_hours": frt_hours,
				"overlap_group": grp_code,
				"overlap_bucket_key": bucket_key,
			}
		)

	# Multi-tech scoping check
	contributing = [s for s in eval_sessions if s["net_hours"] > 0]
	log_techs = {s["technician"] for s in contributing}
	svc_techs = {m["row"].get("assigned_technician") or None for m in service_meta}
	can_scope_per_tech = (
		bool(contributing)
		and None not in log_techs
		and None not in svc_techs
		and len(svc_techs) >= 2
		and svc_techs == log_techs
	)

	raw_pools: list[dict[str, Any]] = []
	if can_scope_per_tech:
		tech_hours: dict[str, float] = {}
		for sess in contributing:
			tech = str(sess["technician"])
			tech_hours[tech] = tech_hours.get(tech, 0.0) + sess["net_hours"]
		tech_items: dict[str, list[dict[str, Any]]] = {}
		for m in service_meta:
			tech = str(m["row"].get("assigned_technician"))
			tech_items.setdefault(tech, []).append(m)
		for tech, items in tech_items.items():
			raw_pools.append(
				{
					"technician": tech,
					"pool_hours": round(tech_hours.get(tech, 0.0), 4),
					"items": items,
					"method": ALLOC_SUPPLEMENT_POST_APPROVAL if is_diag_to_supplement else ALLOC_TECH_SCOPED,
				}
			)
	else:
		method = (
			ALLOC_SUPPLEMENT_POST_APPROVAL
			if is_diag_to_supplement
			else (ALLOC_SINGLE_JOB if len(service_meta) == 1 else ALLOC_RO_WIDE)
		)
		single_tech = next(iter(log_techs)) if len(log_techs) == 1 and None not in log_techs else None
		raw_pools.append(
			{
				"technician": single_tech,
				"pool_hours": ro_net_active_hours,
				"items": service_meta,
				"method": method,
			}
		)

	end_dts = [s["to_time"] for s in eval_sessions if s.get("to_time")]
	observed_at = max(end_dts) if end_dts else (_parse_dt(ro.get("parked_at")) or _parse_dt(ro.get("modified")) or ref_now)
	age_days = max(0.0, (ref_now - observed_at).total_seconds() / 86400.0)

	clean_pools: list[dict[str, Any]] = []
	solo_observations: list[dict[str, Any]] = []

	for pool in raw_pools:
		items = pool["items"]
		pool_hours = _flt(pool["pool_hours"], 4)
		pool_size = len(items)
		if pool_hours <= 0 or pool_size == 0:
			continue

		confidence = 1.0 if pool_size == 1 else (1.0 / float(pool_size))

		bucket_map: dict[str, list[int]] = {}
		for idx, item in enumerate(items):
			bkey = item["overlap_bucket_key"]
			if bkey:
				bucket_map.setdefault(bkey, []).append(idx)

		item_weights = [item["base_weight"] for item in items]
		item_primary = [1] * pool_size
		item_bucket_count = [1] * pool_size

		for _bkey, indices in bucket_map.items():
			if len(indices) < 2:
				continue
			grp = items[indices[0]]["overlap_group"]
			alpha = _flt(overlap_factors.get(grp or "", config.alpha_clamp_max))
			if alpha <= 0 or alpha > config.alpha_clamp_max:
				alpha = config.alpha_clamp_max
			primary_idx = max(indices, key=lambda i: (items[i]["base_weight"], -i))
			for i in indices:
				item_bucket_count[i] = len(indices)
				if i == primary_idx:
					item_primary[i] = 1
					item_weights[i] = items[i]["base_weight"]
				else:
					item_primary[i] = 0
					item_weights[i] = items[i]["base_weight"] * alpha

		total_weight = sum(item_weights)
		pool_has_outlier = False
		pool_entries: list[dict[str, Any]] = []
		pool_obs: list[dict[str, Any]] = []

		for idx, item in enumerate(items):
			weight = item_weights[idx]
			alloc_h = pool_hours * (weight / total_weight) if total_weight > 0 else (pool_hours / float(pool_size))
			frt_h = _flt(item["frt_hours"], 4)
			ratio = (alloc_h / frt_h) if (frt_h > 0 and alloc_h > 0) else 0.0
			if frt_h > 0 and alloc_h > 0 and (ratio < config.min_ratio or ratio > config.max_ratio):
				pool_has_outlier = True
				flagged_items.append(
					{
						"repair_order": ro_name,
						"time_log": None,
						"service_package": item["package"],
						"allocated_hours": round(alloc_h, 3),
						"frt_hours": round(frt_h, 3),
						"frt_ratio": round(ratio, 3),
						"flag_reason": "Outlier Ratio",
					}
				)
				break

			pool_entries.append(
				{
					"package": item["package"],
					"frt_hours": frt_h,
					"overlap_group": item["overlap_group"],
					"bucket_key": item["overlap_bucket_key"],
					"is_overlap_primary": item_primary[idx],
				}
			)
			if item["package"] and item_bucket_count[idx] < 2:
				pool_obs.append(
					{
						"service_package": item["package"],
						"allocated_hours": round(alloc_h, 4),
						"allocated_minutes": round(alloc_h * 60.0, 2),
						"confidence_score": confidence,
						"same_group_job_count": item_bucket_count[idx],
						"age_days": age_days,
					}
				)

		if not pool_has_outlier:
			clean_pools.append(
				{
					"repair_order": ro_name,
					"technician": pool["technician"],
					"allocation_method": pool["method"],
					"total_hours": pool_hours,
					"age_days": age_days,
					"items": pool_entries,
				}
			)
			solo_observations.extend(pool_obs)

	return {
		"clean_pools": clean_pools,
		"solo_observations": solo_observations,
		"flagged_items": flagged_items,
		"discovered_groups": discovered_groups,
	}


def run_time_calibration_analysis(
	dataset: dict[str, Any],
	*,
	config: Optional[TimeCalibrationConfig] = None,
	only_changed: bool = False,
) -> dict[str, Any]:
	"""Run end-to-end allocation + Bayesian + alternating ridge deconvolution on server inputs."""
	cfg = config or load_time_calibration_config()
	cfg.validate()

	# Unwrap standard ISM agent envelope if caller passed full response dict
	payload = dataset.get("data") if isinstance(dataset, dict) and isinstance(dataset.get("data"), dict) else dataset
	if not isinstance(payload, dict):
		raise ValueError("Calibration dataset must be a dictionary.")

	ref_now = _parse_dt(payload.get("as_of")) or datetime.now()
	default_sigma = _flt(payload.get("default_sigma")) or DEFAULT_SIGMA
	default_labor_rate = _flt(payload.get("default_labor_rate")) or 140.0
	shop_hours = payload.get("shop_hours") if isinstance(payload.get("shop_hours"), dict) else {}

	raw_packages = list(payload.get("service_packages") or ())
	raw_groups = list(payload.get("overlap_groups") or ())
	raw_ros = list(payload.get("repair_orders") or ())

	pkg_map: dict[str, dict[str, Any]] = {}
	package_frts: dict[str, float] = {}
	package_prior_sigmas: dict[str, float] = {}
	for p in raw_packages:
		name = str(p.get("name") or "").strip()
		if not name:
			continue
		pkg_map[name] = p
		if _cint(p.get("exclude_from_time_calibration")) == 1:
			continue
		if is_diagnostic_service(p, p):
			continue
		frt_h = _flt(p.get("standard_labor_hours"))
		if frt_h > 0:
			package_frts[name] = frt_h
			package_prior_sigmas[name] = _flt(p.get("prior_sigma")) or default_sigma

	existing_groups: dict[str, dict[str, Any]] = {}
	initial_alphas: dict[str, float] = {}
	manual_alphas: dict[str, float] = {}
	effective_alphas: dict[str, float] = {}
	group_labels: dict[str, str] = {}

	for g in raw_groups:
		code = str(g.get("group_code") or g.get("name") or "").strip().upper()
		if not code:
			continue
		existing_groups[code] = g
		group_labels[code] = str(g.get("group_label") or code)
		cal = _flt(g.get("calibrated_overlap_factor"))
		man = _flt(g.get("manual_overlap_factor"))
		eff = _flt(g.get("effective_overlap_factor"))
		if cal > 0:
			initial_alphas[code] = cal
		if man > 0:
			manual_alphas[code] = man
		effective_alphas[code] = man if man > 0 else (eff if eff > 0 else (cal if cal > 0 else cfg.alpha_clamp_max))

	# Build technician closed-log index across all ROs for cross-RO overlap clipping on supplement windows
	cross_ro_tech_logs: dict[str, list[tuple[str, datetime, datetime]]] = {}
	for ro in raw_ros:
		ro_name = str(ro.get("name") or "")
		for tl in ro.get("time_logs") or ():
			if str(tl.get("session_status") or "Closed").strip() == "Open":
				continue
			tech = tl.get("technician")
			f_dt = _parse_dt(tl.get("from_time"))
			t_dt = _parse_dt(tl.get("to_time"))
			if tech and f_dt and t_dt and t_dt > f_dt:
				cross_ro_tech_logs.setdefault(str(tech), []).append((ro_name, f_dt, t_dt))

	all_clean_pools: list[dict[str, Any]] = []
	solo_obs_by_pkg: dict[str, list[dict[str, Any]]] = {}
	flagged_time_logs: list[dict[str, Any]] = []

	for ro in raw_ros:
		alloc = allocate_ro_pools(
			ro,
			pkg_map=pkg_map,
			overlap_factors=effective_alphas,
			default_labor_rate=default_labor_rate,
			shop_hours=shop_hours,
			config=cfg,
			ref_now=ref_now,
			cross_ro_tech_logs=cross_ro_tech_logs,
		)
		all_clean_pools.extend(alloc["clean_pools"])
		flagged_time_logs.extend(alloc["flagged_items"])
		for obs in alloc["solo_observations"]:
			solo_obs_by_pkg.setdefault(obs["service_package"], []).append(obs)
		for g_code, g_label in alloc["discovered_groups"].items():
			group_labels.setdefault(g_code, g_label)

	# Run alternating ridge deconvolution jointly across all clean RO/tech pools
	deconv = solve_alternating_ridge_deconvolution(
		pools=all_clean_pools,
		package_frts=package_frts,
		package_prior_sigmas=package_prior_sigmas,
		initial_alphas=initial_alphas,
		manual_alphas=manual_alphas,
		prior_strength=cfg.prior_strength,
		overlap_prior_strength=cfg.overlap_prior_strength,
		half_life_days=cfg.half_life_days,
		min_ratio=cfg.min_ratio,
		max_ratio=cfg.max_ratio,
		drift_alert_pct=cfg.drift_alert_pct,
		drift_min_samples=cfg.drift_min_effective_samples,
		sigma_clamp_min=cfg.sigma_clamp_min,
		sigma_clamp_max=cfg.sigma_clamp_max,
		alpha_clamp_min=cfg.alpha_clamp_min,
		alpha_clamp_max=cfg.alpha_clamp_max,
		outer_iterations=cfg.outer_iterations,
		inner_sweeps=cfg.inner_sweeps,
	)

	# Build package results (combining deconvolution with solo Bayesian posterior stats where available)
	package_results: list[dict[str, Any]] = []
	drift_alerts: list[dict[str, Any]] = []
	apply_packages: list[dict[str, Any]] = []

	for pkg_name in sorted(deconv["packages"].keys()):
		stats = deconv["packages"][pkg_name]
		pkg_meta = pkg_map.get(pkg_name, {})
		frt_h = package_frts[pkg_name]
		frt_min = round(frt_h * 60.0, 1)

		cur_med = _flt(pkg_meta.get("calibrated_median_minutes"), 1)
		cur_sig = _flt(pkg_meta.get("calibrated_sigma"), 3)
		new_med = stats["calibrated_median_minutes"]
		new_sig = stats["calibrated_sigma"]
		changed = abs(new_med - cur_med) >= 0.1 or abs(new_sig - cur_sig) >= 0.001

		solo_post = None
		if pkg_name in solo_obs_by_pkg:
			solo_post = compute_bayesian_package_posterior(
				frt_minutes=frt_min,
				observations=solo_obs_by_pkg[pkg_name],
				prior_sigma=package_prior_sigmas[pkg_name],
				prior_strength=cfg.prior_strength,
				half_life_days=cfg.half_life_days,
				drift_alert_pct=cfg.drift_alert_pct,
				drift_min_samples=cfg.drift_min_effective_samples,
				sigma_clamp_min=cfg.sigma_clamp_min,
				sigma_clamp_max=cfg.sigma_clamp_max,
			)

		row = {
			"name": pkg_name,
			"package_name": pkg_meta.get("package_name") or pkg_name,
			"frt_minutes": frt_min,
			"current_calibrated_median_minutes": cur_med,
			"proposed_calibrated_median_minutes": new_med,
			"current_calibrated_sigma": cur_sig,
			"proposed_calibrated_sigma": new_sig,
			"frt_realization_ratio": stats["frt_realization_ratio"],
			"effective_sample_count": stats["effective_sample_count"],
			"solo_bayesian_median_minutes": solo_post["calibrated_median_minutes"] if solo_post else None,
			"drift_alert": bool(stats["drift_alert"]),
			"changed": changed,
		}
		if not only_changed or changed:
			package_results.append(row)

		if changed or cur_med == 0.0:
			apply_packages.append(
				{
					"name": pkg_name,
					"calibrated_median_minutes": new_med,
					"calibrated_sigma": new_sig,
				}
			)

		if row["drift_alert"]:
			pct = round((stats["frt_realization_ratio"] - 1.0) * 100.0, 1)
			direction = "slower" if pct > 0 else "faster"
			drift_alerts.append(
				{
					"service_package": pkg_name,
					"package_name": row["package_name"],
					"frt_minutes": frt_min,
					"proposed_calibrated_median_minutes": new_med,
					"frt_realization_ratio": stats["frt_realization_ratio"],
					"drift_pct": pct,
					"effective_sample_count": stats["effective_sample_count"],
					"suggested_dedup_key": f"frt_drift:{pkg_name}",
					"verdict": (
						f"{row['package_name']} averages {stats['frt_realization_ratio']:.2f}x FRT "
						f"({abs(pct):.1f}% {direction} than {frt_min:.0f}m FRT across "
						f"{stats['effective_sample_count']:.1f} effective samples)."
					),
				}
			)

	overlap_group_results: list[dict[str, Any]] = []
	apply_groups: list[dict[str, Any]] = []

	for grp_code in sorted(deconv["overlap_groups"].keys()):
		g_stats = deconv["overlap_groups"][grp_code]
		existing = existing_groups.get(grp_code, {})
		cur_cal = _flt(existing.get("calibrated_overlap_factor"), 3) or cfg.alpha_clamp_max
		man = _flt(existing.get("manual_overlap_factor"), 3)
		new_cal = g_stats["calibrated_overlap_factor"]
		is_new = grp_code not in existing_groups
		changed = is_new or (man <= 0 and abs(new_cal - cur_cal) >= 0.001)

		g_row = {
			"group_code": grp_code,
			"group_label": group_labels.get(grp_code, grp_code),
			"current_calibrated_overlap_factor": cur_cal if not is_new else None,
			"proposed_calibrated_overlap_factor": new_cal,
			"manual_overlap_factor": man if man > 0 else None,
			"effective_overlap_factor": g_stats["effective_overlap_factor"],
			"bundle_sample_count": g_stats["bundle_sample_count"],
			"effective_bundle_weight": g_stats["effective_bundle_weight"],
			"changed": changed,
		}
		if not only_changed or changed:
			overlap_group_results.append(g_row)

		if changed:
			apply_groups.append(
				{
					"group_code": grp_code,
					"group_label": g_row["group_label"],
					"calibrated_overlap_factor": new_cal,
				}
			)

	return {
		"success": True,
		"as_of": str(ref_now),
		"config_used": asdict(cfg),
		"summary": {
			"repair_orders_scanned": len(raw_ros),
			"clean_pools_processed": deconv["pools_processed"],
			"packages_calibrated": len(deconv["packages"]),
			"packages_to_apply": len(apply_packages),
			"overlap_groups_calibrated": len(deconv["overlap_groups"]),
			"overlap_groups_to_apply": len(apply_groups),
			"drift_alerts_count": len(drift_alerts),
			"flagged_time_logs_count": len(flagged_time_logs),
		},
		"package_results": package_results,
		"overlap_group_results": overlap_group_results,
		"drift_alerts": drift_alerts,
		"flagged_time_logs": flagged_time_logs,
		"apply_payload": {
			"packages": apply_packages,
			"overlap_groups": apply_groups,
		},
	}
