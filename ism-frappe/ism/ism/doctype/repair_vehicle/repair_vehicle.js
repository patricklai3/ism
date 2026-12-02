// Copyright (c) 2026, patricklai3 and contributors
// For license information, please see license.txt

const VIN_TEXT_FIELDS = [
	"manufacturer",
	"model",
	"model_year",
	"drive_unit",
	"vehicle_generation",
];

function clear_decoded_vin_fields(frm) {
	frm._decoded_vin_meta = null;
	frm.dashboard?.clear_headline();
	VIN_TEXT_FIELDS.forEach((field) => {
		if (frm.doc[field]) {
			frm.set_value(field, "");
		}
	});
}

function compute_vehicle_display_preview(doc) {
	if (window.ISMVehicleDisplay && typeof window.ISMVehicleDisplay.formatText === "function") {
		return window.ISMVehicleDisplay.formatText(doc, { includeVin: false });
	}
	const clean = (v) => String(v || "").trim().replace(/\s+/g, " ");
	const year = clean(doc.model_year);
	const color = clean(doc.color);
	const model = clean(doc.model) || clean(doc.manufacturer);
	const plate = clean(doc.license_plate).toUpperCase();
	const base = [year, color, model].filter(Boolean).join(" ");
	if (base && plate) return `${base} (${plate})`;
	if (base) return base;
	if (plate) return plate;
	return clean(doc.vin) || "";
}

function sync_display_title_preview(frm) {
	const preview = compute_vehicle_display_preview(frm.doc).slice(0, 140);
	if (preview && frm.doc.display_title !== preview) {
		frm.set_value("display_title", preview);
	}
}

function update_generation_alert(frm, decoded) {
	if (!frm.dashboard) return;
	frm.dashboard.clear_headline();
	if (decoded?.generation_ambiguous && !frm.doc.manufactured_month) {
		const candidates = (decoded.candidate_generations || [])
			.map((entry) => entry.generation_name)
			.filter(Boolean);
		const candidateText = candidates.length
			? candidates.join(" vs ")
			: __("multiple Tesla generations");
		frm.dashboard.set_headline_alert(
			__(
				"Split transition model year detected ({0}). Enter Manufactured Month (from B-pillar label) to confirm the exact generation manual.",
				[candidateText]
			),
			"orange"
		);
	}
}

function decode_vehicle_form(frm) {
	const raw = frm.doc.vin || "";
	const clean_vin = raw.toUpperCase().replace(/[^A-HJ-NPR-Z0-9]/g, "");

	if (raw !== clean_vin) {
		frm.set_value("vin", clean_vin);
	}

	if (clean_vin.length !== 17) {
		clear_decoded_vin_fields(frm);
		sync_display_title_preview(frm);
		return;
	}

	// Delegate Tesla VIN decoding to the server so lookup tables stay in repair_vehicle.py.
	frappe.call({
		method: "ism.api.tesla.decode_vehicle_vin",
		args: {
			vin: clean_vin,
			manufactured_month: frm.doc.manufactured_month || "",
		},
		callback: (r) => {
			if (frm.doc.vin !== clean_vin || !r?.message) return;

			const decoded = r.message;
			if (!decoded.is_tesla_wmi) {
				clear_decoded_vin_fields(frm);
				sync_display_title_preview(frm);
				if (decoded.error) {
					frappe.msgprint(__(decoded.error));
				}
				return;
			}

			frm._decoded_vin_meta = decoded;
			VIN_TEXT_FIELDS.forEach((field) => {
				if (decoded[field] !== undefined) {
					frm.set_value(field, decoded[field] || "");
				}
			});
			update_generation_alert(frm, decoded);
			sync_display_title_preview(frm);
		},
	});
}

frappe.ui.form.on("Repair Vehicle", {
	refresh(frm) {
		const render_manual_button = (manual_url) => {
			if (!manual_url) return;
			frm.add_custom_button(__("Tesla Service Manual"), () => {
				window.open(manual_url, "_blank", "noopener");
			});
		};
		if (frm._decoded_vin_meta?.recommended_manual_url) {
			render_manual_button(frm._decoded_vin_meta.recommended_manual_url);
		} else if ((frm.doc.vin || "").length === 17) {
			frappe.call({
				method: "ism.api.tesla.decode_vehicle_vin",
				args: {
					vin: frm.doc.vin,
					manufactured_month: frm.doc.manufactured_month || "",
				},
				callback: (r) => {
					const decoded = r?.message;
					if (!decoded?.is_tesla_wmi) return;
					frm._decoded_vin_meta = decoded;
					render_manual_button(decoded.recommended_manual_url);
				},
			});
		}
	},

	license_plate(frm) {
		const raw = frm.doc.license_plate || "";
		const clean_plate = raw.trim().replace(/\s+/g, " ").toUpperCase();
		if (raw !== clean_plate) {
			frm.set_value("license_plate", clean_plate);
		}
		sync_display_title_preview(frm);
	},

	color(frm) {
		sync_display_title_preview(frm);
	},

	vin(frm) {
		decode_vehicle_form(frm);
	},

	manufactured_month(frm) {
		if ((frm.doc.vin || "").trim().length === 17) {
			decode_vehicle_form(frm);
		}
	},
});
