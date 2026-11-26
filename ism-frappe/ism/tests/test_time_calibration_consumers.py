# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Integration tests for runtime time calibration consumers and Agent OS calibration APIs:
- estimation_service.py (estimate_repair_order, get_estimate)
- bookable_catalog.py (compute_packages_booking_requirements, list_bookable_packages)
- api/agent_calibration.py (get_time_calibration_inputs, apply_time_calibration)
"""

from __future__ import annotations

from datetime import datetime

import frappe

from ism.api.agent import apply_time_calibration, get_time_calibration_inputs
from ism.api.estimation_service import estimate_repair_order, get_estimate
from ism.scheduling.bookable_catalog import (
	compute_packages_booking_requirements,
	list_bookable_packages,
)
from ism.scheduling.estimation_light import (
	estimate_duration,
	estimate_total_duration,
	get_sigma_for_item,
)
from ism.tests.base import ISMTestCase, TEST_PREFIX

PUBLIC_CARD_KEYS = {
	"package_id",
	"title",
	"summary",
	"applicable_model",
	"applicable_generation",
	"sort_order",
	"price_display_mode",
	"currency",
	"price_min",
	"price_max",
	"price_display_label",
}

CALIBRATION_INTERNAL_KEYS = {
	"calibrated_median_minutes",
	"calibrated_sigma",
	"overlap_group",
	"correction_code",
	"is_symmetrical",
	"exclude_from_time_calibration",
}


class TestTimeCalibrationConsumers(ISMTestCase):
	"""End-to-end DB tests (no DB mocks) for runtime calibration consumers & Agent APIs."""

	def setUp(self):
		super().setUp()
		self.manifest = self.get_manifest()
		self.customer = self.create_test_customer()
		self.vehicle = self.create_test_vehicle(customer=self.customer.name)
		self._orig_user = frappe.session.user
		self._orig_settings = self._snapshot_ism_settings()

	def tearDown(self):
		try:
			frappe.set_user(self._orig_user or "Administrator")
			if self._orig_settings:
				self._set_ism_settings(**self._orig_settings)
		finally:
			super().tearDown()

	def _snapshot_ism_settings(self) -> dict:
		if not frappe.db.exists("DocType", "ISM Settings"):
			return {}
		doc = frappe.get_single("ISM Settings")
		return {
			"estimation_percentile": getattr(doc, "estimation_percentile", 0.80),
			"estimation_sigma": getattr(doc, "estimation_sigma", 0.30),
			"buffer_padding_minutes": getattr(doc, "buffer_padding_minutes", 0),
		}

	def _set_ism_settings(self, **kwargs):
		doc = frappe.get_single("ISM Settings")
		for key, val in kwargs.items():
			setattr(doc, key, val)
		doc.save(ignore_permissions=True)
		frappe.clear_cache(doctype="ISM Settings")

	def _create_overlap_group(self, code: str, manual_factor: float = 0.50, calibrated_factor: float = 1.0):
		clean_code = code.strip().upper()
		if frappe.db.exists("Service Overlap Group", clean_code):
			doc = frappe.get_doc("Service Overlap Group", clean_code)
			doc.calibrated_overlap_factor = calibrated_factor
			doc.manual_overlap_factor = manual_factor
			doc.save(ignore_permissions=True)
			return doc
		doc = frappe.get_doc(
			{
				"doctype": "Service Overlap Group",
				"group_code": clean_code,
				"group_label": f"Test Group {clean_code}",
				"calibrated_overlap_factor": calibrated_factor,
				"manual_overlap_factor": manual_factor,
			}
		).insert(ignore_permissions=True)
		self.track(doc)
		return doc

	def _create_package(self, suffix: str, **kwargs):
		pkg_name = f"{TEST_PREFIX}CalPkg_{suffix}_{frappe.generate_hash(length=5)}"
		payload = {
			"doctype": "Service Package",
			"package_name": pkg_name,
			"applicable_model": "Model 3",
			"standard_labor_hours": 1.0,
			"hourly_rate": 140.0,
			"service_rate": 140.0,
			"allow_self_serve_booking": 1,
			"customer_price_display_mode": "Exact Price",
		}
		payload.update(kwargs)
		doc = frappe.get_doc(payload).insert(ignore_permissions=True)
		self.track(doc)
		return doc

	def _create_role_user(self, suffix: str, roles: list[str]) -> str:
		email = f"{TEST_PREFIX.lower()}cal_{suffix}_{frappe.generate_hash(length=6)}@example.com"
		user = frappe.get_doc(
			{
				"doctype": "User",
				"email": email,
				"first_name": f"Test {suffix}",
				"enabled": 1,
				"send_welcome_email": 0,
				"roles": [{"role": r} for r in roles],
			}
		).insert(ignore_permissions=True)
		self.track(user)
		return user.name

	# ------------------------------------------------------------------
	# 1. Calibrated vs FRT fallback & billing labor_hours independence
	# ------------------------------------------------------------------

	def test_calibrated_vs_frt_fallback_and_billing_labor_hours_independence(self):
		"""Uncalibrated packages (calibrated_median_minutes=0) follow FRT/billing hours;
		calibrated packages use calibrated stats directly and ignore billing labor_hours edits."""
		self._set_ism_settings(
			estimation_percentile=0.80,
			estimation_sigma=0.30,
			buffer_padding_minutes=0,
		)

		pkg = self._create_package(
			"ControlArm",
			standard_labor_hours=1.0,
			correction_code="31011002",
			calibrated_median_minutes=0.0,
			calibrated_sigma=0.0,
		)

		ro = self.create_test_repair_order(customer=self.customer.name, vehicle=self.vehicle.name)
		ro.append(
			"services",
			{
				"service_package": pkg.name,
				"service_title": "Front Upper Control Arm - LH",
				"correction_code": "31011002",
				"service_position": "LH",
				"labor_hours": 1.0,
				"status": "Approved",
			},
		)
		ro.save(ignore_permissions=True)

		# Uncalibrated: uses FRT / labor_hours (60 min) with category sigma (Suspension -> 0.35)
		susp_sigma = get_sigma_for_item("Suspension", default_sigma=0.30)
		frt_ro = estimate_repair_order(ro.name)
		expected_frt = estimate_duration(60.0, sigma=susp_sigma, percentile=0.80)
		self.assertEqual(frt_ro["p_pure"], expected_frt)

		# Once calibrated values are written (e.g. by Agent OS), estimator uses them automatically
		frappe.db.set_value(
			"Service Package",
			pkg.name,
			{"calibrated_median_minutes": 120.0, "calibrated_sigma": 0.20},
		)
		cal_ro = estimate_repair_order(ro.name)
		expected_cal = estimate_duration(120.0, sigma=0.20, percentile=0.80)
		self.assertEqual(cal_ro["p_pure"], expected_cal)
		self.assertNotEqual(cal_ro["p_pure"], frt_ro["p_pure"])

		# Advisor edits billing labor_hours to 2.5h -> calibrated estimate MUST stay anchored to calibrated stats
		ro.services[0].labor_hours = 2.5
		ro.save(ignore_permissions=True)
		cal_after_billing_edit = estimate_repair_order(ro.name)
		self.assertEqual(cal_after_billing_edit["p_pure"], expected_cal)

		# Clearing calibrated_median_minutes back to 0 cleanly falls back to FRT/billing hours
		frappe.db.set_value(
			"Service Package",
			pkg.name,
			{"calibrated_median_minutes": 0.0, "calibrated_sigma": 0.0},
		)
		fallback_after_billing_edit = estimate_repair_order(ro.name)
		self.assertEqual(
			fallback_after_billing_edit["p_pure"],
			estimate_duration(150.0, sigma=susp_sigma, percentile=0.80),
		)

		# get_estimate with service_package kwarg
		uncal_single = get_estimate(service_package=pkg.name, flat_rate_minutes=60.0)
		self.assertEqual(uncal_single["p_pure"], estimate_duration(60.0, sigma=0.30, percentile=0.80))

		frappe.db.set_value(
			"Service Package",
			pkg.name,
			{"calibrated_median_minutes": 120.0, "calibrated_sigma": 0.20},
		)
		cal_single = get_estimate(service_package=pkg.name, flat_rate_minutes=60.0)
		self.assertEqual(cal_single["p_pure"], expected_cal)
		self.assertAlmostEqual(cal_single["sigma"], 0.20, places=4)

	def test_diagnostic_and_excluded_package_ignores_calibration(self):
		"""Diagnostic (00xx) or exclude_from_time_calibration=1 packages never use calibrated median."""
		self._set_ism_settings(
			estimation_percentile=0.80,
			estimation_sigma=0.30,
			buffer_padding_minutes=0,
		)
		diag_pkg = self._create_package(
			"HV_Diag",
			standard_labor_hours=1.0,
			correction_code="00100100",
			calibrated_median_minutes=180.0,
			calibrated_sigma=0.20,
		)
		excl_pkg = self._create_package(
			"Excluded_Job",
			standard_labor_hours=1.0,
			correction_code="31011005",
			exclude_from_time_calibration=1,
			calibrated_median_minutes=180.0,
			calibrated_sigma=0.20,
		)

		res_diag = get_estimate(service_package=diag_pkg.name, flat_rate_minutes=60.0)
		self.assertEqual(res_diag["p_pure"], estimate_duration(60.0, sigma=0.30, percentile=0.80))

		res_excl = get_estimate(service_package=excl_pkg.name, flat_rate_minutes=60.0)
		self.assertEqual(res_excl["p_pure"], estimate_duration(60.0, sigma=0.30, percentile=0.80))

	# ------------------------------------------------------------------
	# 2. Same-corner alpha_g discount vs opposite-side LH+RH independence
	# ------------------------------------------------------------------

	def test_overlap_discount_same_corner_vs_opposite_side_ro(self):
		"""Same-corner (group, LH) jobs get alpha_g discount; opposite-side (LH + RH) stay independent."""
		self._set_ism_settings(
			estimation_percentile=0.80,
			estimation_sigma=0.30,
			buffer_padding_minutes=0,
		)
		grp = self._create_overlap_group("9931", manual_factor=0.50)

		pkg_a = self._create_package(
			"SuspUpper",
			standard_labor_hours=1.0,
			overlap_group=grp.name,
			calibrated_median_minutes=60.0,
			calibrated_sigma=0.25,
		)
		pkg_b = self._create_package(
			"SuspLower",
			standard_labor_hours=1.0,
			overlap_group=grp.name,
			calibrated_median_minutes=60.0,
			calibrated_sigma=0.25,
		)

		ro_same = self.create_test_repair_order(customer=self.customer.name, vehicle=self.vehicle.name)
		ro_same.append(
			"services",
			{
				"service_package": pkg_a.name,
				"service_title": "Upper Link - LH",
				"service_position": "LH",
				"labor_hours": 1.0,
				"status": "Approved",
			},
		)
		ro_same.append(
			"services",
			{
				"service_package": pkg_b.name,
				"service_title": "Lower Link - LH",
				"service_position": "LH",
				"labor_hours": 1.0,
				"status": "Approved",
			},
		)
		ro_same.save(ignore_permissions=True)

		ro_opp = self.create_test_repair_order(customer=self.customer.name, vehicle=self.vehicle.name)
		ro_opp.append(
			"services",
			{
				"service_package": pkg_a.name,
				"service_title": "Upper Link - LH",
				"service_position": "LH",
				"labor_hours": 1.0,
				"status": "Approved",
			},
		)
		ro_opp.append(
			"services",
			{
				"service_package": pkg_b.name,
				"service_title": "Lower Link - RH",
				"service_position": "RH",
				"labor_hours": 1.0,
				"status": "Approved",
			},
		)
		ro_opp.save(ignore_permissions=True)

		est_same = estimate_repair_order(ro_same.name)
		est_opp = estimate_repair_order(ro_opp.name)

		expected_discounted = estimate_total_duration(
			[
				{"flat_rate_minutes": 60.0, "sigma": 0.25},
				{"flat_rate_minutes": 30.0, "sigma": 0.25},
			],
			percentile=0.80,
		)
		expected_undiscounted = estimate_total_duration(
			[
				{"flat_rate_minutes": 60.0, "sigma": 0.25},
				{"flat_rate_minutes": 60.0, "sigma": 0.25},
			],
			percentile=0.80,
		)

		self.assertEqual(est_same["p_pure"], expected_discounted)
		self.assertEqual(est_opp["p_pure"], expected_undiscounted)
		self.assertLess(est_same["p_pure"], est_opp["p_pure"])

	# ------------------------------------------------------------------
	# 3. Bookable Catalog (/book): calibrated lookup, override precedence,
	#    same-corner overlap discount, and zero public field leakage
	# ------------------------------------------------------------------

	def test_bookable_catalog_calibration_override_overlap_and_zero_leakage(self):
		"""compute_packages_booking_requirements uses calibrated medians + overlap discounts,
		respects manual self_serve_duration_minutes override, and leaks zero internal fields."""
		self._set_ism_settings(
			estimation_percentile=0.80,
			estimation_sigma=0.30,
			buffer_padding_minutes=0,
		)
		grp = self._create_overlap_group("9932", manual_factor=0.50)

		pkg_uncal = self._create_package(
			"BookUncal",
			package_name=f"{TEST_PREFIX}Uncalibrated Brake Check",
			customer_title="Uncalibrated Brake Check",
			standard_labor_hours=1.0,
			calibrated_median_minutes=0.0,
			calibrated_sigma=0.0,
			self_serve_duration_minutes=0,
		)
		pkg_lh_1 = self._create_package(
			"BookLH1",
			package_name=f"{TEST_PREFIX}Front Upper Link - LH",
			customer_title="Front Upper Link - LH",
			standard_labor_hours=1.0,
			overlap_group=grp.name,
			calibrated_median_minutes=90.0,
			calibrated_sigma=0.20,
			self_serve_duration_minutes=0,
		)
		pkg_lh_2 = self._create_package(
			"BookLH2",
			package_name=f"{TEST_PREFIX}Front Lower Link - LH",
			customer_title="Front Lower Link - LH",
			standard_labor_hours=1.0,
			overlap_group=grp.name,
			calibrated_median_minutes=90.0,
			calibrated_sigma=0.20,
			self_serve_duration_minutes=0,
		)
		pkg_rh_2 = self._create_package(
			"BookRH2",
			package_name=f"{TEST_PREFIX}Front Lower Link - RH",
			customer_title="Front Lower Link - RH",
			standard_labor_hours=1.0,
			overlap_group=grp.name,
			calibrated_median_minutes=90.0,
			calibrated_sigma=0.20,
			self_serve_duration_minutes=0,
		)
		pkg_override = self._create_package(
			"BookOverride",
			package_name=f"{TEST_PREFIX}Manual Override Service",
			customer_title="Manual Override Service",
			standard_labor_hours=1.0,
			calibrated_median_minutes=180.0,
			calibrated_sigma=0.20,
			self_serve_duration_minutes=45,
		)

		# Uncalibrated package falls back to FRT=60, sigma=0.30
		req_uncal = compute_packages_booking_requirements([pkg_uncal.name], vehicle_model="Model 3")
		self.assertEqual(
			req_uncal["duration_minutes"],
			estimate_total_duration([60.0], sigma=0.30, percentile=0.80),
		)

		# Calibrated package uses calibrated median=90, sigma=0.20
		req_cal = compute_packages_booking_requirements([pkg_lh_1.name], vehicle_model="Model 3")
		self.assertEqual(
			req_cal["duration_minutes"],
			estimate_total_duration([{"flat_rate_minutes": 90.0, "sigma": 0.20}], percentile=0.80),
		)

		# Manual self_serve_duration_minutes=45 takes highest precedence over calibrated_median_minutes=180
		req_override = compute_packages_booking_requirements([pkg_override.name], vehicle_model="Model 3")
		self.assertEqual(req_override["duration_minutes"], 45)

		# Same-corner (LH + LH) gets discounted vs opposite-side (LH + RH) undiscounted
		req_same_corner = compute_packages_booking_requirements(
			[pkg_lh_1.name, pkg_lh_2.name],
			vehicle_model="Model 3",
		)
		req_opp_side = compute_packages_booking_requirements(
			[pkg_lh_1.name, pkg_rh_2.name],
			vehicle_model="Model 3",
		)
		expected_same = estimate_total_duration(
			[
				{"flat_rate_minutes": 90.0, "sigma": 0.20},
				{"flat_rate_minutes": 45.0, "sigma": 0.20},
			],
			percentile=0.80,
		)
		expected_opp = estimate_total_duration(
			[
				{"flat_rate_minutes": 90.0, "sigma": 0.20},
				{"flat_rate_minutes": 90.0, "sigma": 0.20},
			],
			percentile=0.80,
		)
		self.assertEqual(req_same_corner["duration_minutes"], expected_same)
		self.assertEqual(req_opp_side["duration_minutes"], expected_opp)
		self.assertLess(req_same_corner["duration_minutes"], req_opp_side["duration_minutes"])

		# Zero public field leakage in list_bookable_packages & booking response cards
		cards = list_bookable_packages(vehicle_model="Model 3")
		our_cards = [c for c in cards if c["package_id"] in {pkg_lh_1.name, pkg_override.name}]
		self.assertEqual(len(our_cards), 2)
		for card in our_cards + req_same_corner["packages"]:
			self.assertEqual(set(card.keys()), PUBLIC_CARD_KEYS)
			self.assertTrue(CALIBRATION_INTERNAL_KEYS.isdisjoint(card.keys()))

	# ------------------------------------------------------------------
	# 4. Agent OS Batched Calibration APIs & Permission Enforcement
	# ------------------------------------------------------------------

	def test_agent_calibration_api_permissions_dataset_and_apply(self):
		"""Guest, Technician, and Advisor are denied; Manager fetches batched dataset and applies
		only calibrated runtime params without mutating billing FRT or manual_overlap_factor."""
		grp_manual = self._create_overlap_group("9941", manual_factor=0.55, calibrated_factor=1.0)
		pkg = self._create_package(
			"AgentCalPkg",
			standard_labor_hours=1.5,
			correction_code="31011010",
			calibrated_median_minutes=0.0,
			calibrated_sigma=0.0,
		)

		ro = self.create_test_repair_order(customer=self.customer.name, vehicle=self.vehicle.name)
		ro.status = "Work Completed"
		ro.approval_status = "Approved"
		ro.vehicle_location = "In Bay / Being Serviced"
		ro.append(
			"services",
			{
				"service_package": pkg.name,
				"service_title": "Front Upper Control Arm - LH",
				"correction_code": "31011010",
				"service_position": "LH",
				"labor_hours": 1.5,
				"status": "Approved",
				"is_completed": 1,
			},
		)
		ro.append(
			"time_logs",
			{
				"session_status": "Closed",
				"from_time": datetime(2026, 11, 20, 9, 0, 0),
				"to_time": datetime(2026, 11, 20, 11, 0, 0),
				"time_in_hours": 2.0,
				"raw_hours": 2.0,
				"needs_review": 0,
				"exclude_from_calibration": 0,
			},
		)
		ro.flags.ignore_bay_completion_guard = True
		ro.save(ignore_permissions=True)

		tech_user = self._create_role_user("tech", ["ISM Technician"])
		advisor_user = self._create_role_user("advisor", ["ISM Service Advisor"])
		manager_user = self._create_role_user("manager", ["ISM Manager"])

		# Guest, Technician, and Advisor are denied on both calibration endpoints
		for denied_user in ("Guest", tech_user, advisor_user):
			frappe.set_user(denied_user)
			with self.assertRaises(frappe.PermissionError):
				get_time_calibration_inputs(lookback_days=30)
			with self.assertRaises(frappe.PermissionError):
				apply_time_calibration(
					packages=[{"name": pkg.name, "calibrated_median_minutes": 95.0, "calibrated_sigma": 0.25}]
				)

		# Manager fetches full batched dataset in one call
		frappe.set_user(manager_user)
		resp = get_time_calibration_inputs(lookback_days=30)
		self.assertTrue(resp["success"])
		data = resp["data"]
		ro_entry = next((r for r in data["repair_orders"] if r["name"] == ro.name), None)
		self.assertIsNotNone(ro_entry)
		self.assertEqual(len(ro_entry["services"]), 1)
		self.assertEqual(ro_entry["services"][0]["derived_overlap_group"], "3101")
		self.assertEqual(len(ro_entry["time_logs"]), 1)
		self.assertEqual(ro_entry["time_logs"][0]["exclude_from_calibration"], 0)

		pkg_entry = next((p for p in data["service_packages"] if p["name"] == pkg.name), None)
		self.assertIsNotNone(pkg_entry)
		self.assertEqual(pkg_entry["derived_overlap_group"], "3101")
		self.assertGreater(pkg_entry["prior_sigma"], 0.0)

		# Apply rejects out-of-bounds values before writing anything
		with self.assertRaises(frappe.ValidationError):
			apply_time_calibration(
				packages=[{"name": pkg.name, "calibrated_median_minutes": -5.0, "calibrated_sigma": 0.25}]
			)
		with self.assertRaises(frappe.ValidationError):
			apply_time_calibration(
				packages=[{"name": pkg.name, "calibrated_median_minutes": 95.0, "calibrated_sigma": 0.02}]
			)
		with self.assertRaises(frappe.ValidationError):
			apply_time_calibration(
				overlap_groups=[{"group_code": "9941", "calibrated_overlap_factor": 0.10}]
			)

		# Valid apply updates calibrated params, preserves standard_labor_hours & manual_overlap_factor,
		# and auto-creates newly calibrated overlap groups
		new_group_code = f"99{frappe.generate_hash(length=2).upper()}"
		apply_res = apply_time_calibration(
			packages=[
				{
					"name": pkg.name,
					"calibrated_median_minutes": 102.5,
					"calibrated_sigma": 0.24,
				}
			],
			overlap_groups=[
				{
					"group_code": grp_manual.name,
					"group_label": grp_manual.group_label,
					"calibrated_overlap_factor": 0.72,
				},
				{
					"group_code": new_group_code,
					"group_label": f"Auto Group {new_group_code}",
					"calibrated_overlap_factor": 0.68,
				},
			],
		)
		self.assertTrue(apply_res["success"])
		self.assertEqual(apply_res["data"]["updated_packages_count"], 1)
		self.assertEqual(apply_res["data"]["updated_overlap_groups_count"], 2)

		# Track created overlap group for cleanup
		if frappe.db.exists("Service Overlap Group", new_group_code):
			self.track(frappe.get_doc("Service Overlap Group", new_group_code))

		pkg.reload()
		self.assertAlmostEqual(float(pkg.calibrated_median_minutes), 102.5, places=1)
		self.assertAlmostEqual(float(pkg.calibrated_sigma), 0.24, places=3)
		self.assertAlmostEqual(float(pkg.standard_labor_hours), 1.5, places=3)

		grp_manual.reload()
		self.assertAlmostEqual(float(grp_manual.calibrated_overlap_factor), 0.72, places=3)
		self.assertAlmostEqual(float(grp_manual.manual_overlap_factor), 0.55, places=3)
		self.assertAlmostEqual(float(grp_manual.effective_overlap_factor), 0.55, places=3)

		created_grp = frappe.get_doc("Service Overlap Group", new_group_code)
		self.assertAlmostEqual(float(created_grp.calibrated_overlap_factor), 0.68, places=3)
		self.assertAlmostEqual(float(created_grp.effective_overlap_factor), 0.68, places=3)
