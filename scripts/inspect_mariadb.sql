SELECT name, capability_name, applies_to, is_active FROM `tabShop Capability`;
SELECT name, bay_name, is_active, capabilities_json FROM `tabService Bay`;
SELECT name, employee_name, is_shop_technician, capabilities_json FROM `tabEmployee` WHERE is_shop_technician = 1;
SELECT field, value FROM `tabSingles` WHERE doctype = 'ISM Settings' ORDER BY field;
SELECT parent, role, `read`, `write`, `create`, `delete` FROM `tabDocPerm` WHERE parent = 'ISM Settings';
SELECT count(*) AS count_schedule_entry FROM `tabSchedule Entry`;
SELECT count(*) AS count_service_bay FROM `tabService Bay`;
SELECT count(*) AS count_shop_capability FROM `tabShop Capability`;
SELECT count(*) AS count_shop_technicians FROM `tabEmployee` WHERE is_shop_technician = 1;
