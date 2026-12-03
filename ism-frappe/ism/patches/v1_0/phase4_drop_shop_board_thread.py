# Copyright (c) 2026, patricklai3 and contributors
# For license information, please see license.txt

"""Idempotent Phase 4 migration eliminating the Shop Board Thread DocType.

1. Backfills ``Shop Board Event.repair_order`` from ``tabShop Board Thread.repair_order``
   or the ``RO:<name>`` prefix on ``Shop Board Event.thread`` if any legacy rows lack
   ``repair_order``.
2. Drops the obsolete ``thread`` column from ``tabShop Board Event`` if present.
3. Deletes the retired ``Shop Board Thread`` DocType and drops ``tabShop Board Thread``
   using static literal DDL.
"""

from __future__ import annotations

import frappe


def _backfill_board_event_repair_order() -> None:
	if not frappe.db.table_exists("Shop Board Event"):
		return
	if not frappe.db.has_column("Shop Board Event", "thread"):
		return
	if not frappe.db.has_column("Shop Board Event", "repair_order"):
		return

	if frappe.db.table_exists("Shop Board Thread") and frappe.db.has_column(
		"Shop Board Thread", "repair_order"
	):
		frappe.db.sql(
			"""
			UPDATE `tabShop Board Event` e
			INNER JOIN `tabShop Board Thread` t ON t.`name` = e.`thread`
			SET e.`repair_order` = t.`repair_order`
			WHERE IFNULL(e.`repair_order`, '') = ''
			  AND IFNULL(t.`repair_order`, '') != ''
			"""
		)

	frappe.db.sql(
		"""
		UPDATE `tabShop Board Event`
		SET `repair_order` = TRIM(SUBSTRING(`thread`, 4))
		WHERE IFNULL(`repair_order`, '') = ''
		  AND `thread` LIKE %s
		  AND TRIM(SUBSTRING(`thread`, 4)) != ''
		""",
		("RO:%",),
	)


def _drop_obsolete_board_event_thread_column() -> None:
	if frappe.db.table_exists("Shop Board Event") and frappe.db.has_column("Shop Board Event", "thread"):
		frappe.db.sql_ddl("ALTER TABLE `tabShop Board Event` DROP COLUMN `thread`")


def _drop_shop_board_thread_doctype() -> None:
	frappe.delete_doc_if_exists("DocType", "Shop Board Thread", force=1)
	frappe.db.sql_ddl("DROP TABLE IF EXISTS `tabShop Board Thread`")


def execute() -> None:
	_backfill_board_event_repair_order()
	_drop_obsolete_board_event_thread_column()
	_drop_shop_board_thread_doctype()
	frappe.clear_cache()
