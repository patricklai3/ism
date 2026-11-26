# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

from ism.setup_tasks.fields import (
	LEGACY_FIELDS_TO_REMOVE,
	_ensure_custom_fields_present,
	backfill_repair_vehicle_generations,
	backfill_service_package_models,
	cleanup_legacy_custom_fields,
	ensure_doctype_creation_enabled,
	setup_item_custom_fields,
	setup_leave_custom_fields,
	setup_procurement_custom_fields,
)
from ism.setup_tasks.inventory_dimensions import (
	BIN_DIMENSION_NAME,
	BIN_REFERENCE_DOCTYPE,
	DEFAULT_BIN_FIELDNAME,
	SLE_BIN_INDEX_NAME,
	setup_inventory_dimensions,
)
from ism.setup_tasks.seed import (
	DEFAULT_EQUIPMENT_TAGS,
	DEFAULT_TECHNICIAN_SKILLS,
	STANDARD_INSPECTION_ITEMS,
	STANDARD_SCHEDULE_ENTRY_TYPES,
	create_standard_inspection_template,
	ensure_ism_roles,
	seed_equipment_tags,
	seed_schedule_entry_types,
	seed_technician_skills,
	setup_default_ism_settings,
	setup_parts_item_group,
)
from ism.setup_tasks.payments import setup_default_modes_of_payment

__all__ = [
	"BIN_DIMENSION_NAME",
	"BIN_REFERENCE_DOCTYPE",
	"DEFAULT_BIN_FIELDNAME",
	"DEFAULT_EQUIPMENT_TAGS",
	"DEFAULT_TECHNICIAN_SKILLS",
	"LEGACY_FIELDS_TO_REMOVE",
	"SLE_BIN_INDEX_NAME",
	"STANDARD_INSPECTION_ITEMS",
	"STANDARD_SCHEDULE_ENTRY_TYPES",
	"_ensure_custom_fields_present",
	"backfill_repair_vehicle_generations",
	"backfill_service_package_models",
	"cleanup_legacy_custom_fields",
	"create_standard_inspection_template",
	"ensure_doctype_creation_enabled",
	"ensure_ism_roles",
	"seed_equipment_tags",
	"seed_schedule_entry_types",
	"seed_technician_skills",
	"setup_default_ism_settings",
	"setup_default_modes_of_payment",
	"setup_inventory_dimensions",
	"setup_item_custom_fields",
	"setup_leave_custom_fields",
	"setup_parts_item_group",
	"setup_procurement_custom_fields",
]
