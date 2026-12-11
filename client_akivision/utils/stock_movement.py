"""Classify manual and generated Stock Entries for the native permission-filtered list."""

from collections import defaultdict

import frappe

from client_akivision.utils.stock_entry_types import (
	STOCK_ENTRY_REASON_MAP, STOCK_ENTRY_TYPE_PURPOSES, WORK_ORDER_TRANSFER, is_work_order_return,
)

DIRECTION = "custom_aki_movement_direction"
REASON = "custom_aki_movement_reason"
BACKFILL_BATCH_SIZE = 250
MANUAL_DIRECTIONS = {"出库": "Stock Outbound", "入库": "Stock Inbound"}
BY_TYPE = {rule["stock_entry_type"]: rule for rule in STOCK_ENTRY_REASON_MAP.values()}
BY_PURPOSE = {
	"Material Receipt": ("Stock Inbound", "Material Receipt"),
	"Material Issue": ("Stock Outbound", "Material Issue"),
	"Material Transfer": ("Warehouse Transfer", "Material Transfer"),
	"Material Transfer for Manufacture": ("Stock Outbound", "Material Transfer for Manufacture"),
	"Material Consumption for Manufacture": ("Stock Outbound", "Material Consumption for Manufacture"),
	"Manufacture": ("Stock Inbound", "Production Receipt"),
	"Send to Subcontractor": ("Stock Outbound", "Subcontract Material Issue"),
	"Receive from Customer": ("Stock Inbound", "Receive from Customer"),
	"Return Raw Material to Customer": ("Stock Outbound", "Return Raw Material to Customer"),
	"Subcontracting Delivery": ("Stock Outbound", "Subcontracting Delivery"),
	"Subcontracting Return": ("Stock Inbound", "Subcontracting Return"),
	"Repack": ("Stock Conversion", "Repack"),
	"Disassemble": ("Stock Conversion", "Disassemble"),
}
RELEASE_REASONS = {
	frozenset({"Accepted"}): "Accepted Quality Release",
	frozenset({"Rejected"}): "Rejected Quality Transfer",
	frozenset({"Accepted", "Rejected"}): "Mixed Quality Disposition",
}


def classify(doc, release_kinds):
	if is_work_order_return(doc):
		return "Stock Inbound", "Production Material Return"
	manual = STOCK_ENTRY_REASON_MAP.get(doc.get("custom_stock_reason"))
	if manual and doc.get("custom_stock_direction") == manual["direction"]:
		return MANUAL_DIRECTIONS[manual["direction"]], manual["list_reason"]

	entry_type = doc.get("stock_entry_type")
	purpose = doc.get("purpose") or STOCK_ENTRY_TYPE_PURPOSES.get(entry_type) or entry_type
	if purpose == "Material Transfer" and doc.get("custom_quality_inspection"):
		reason = RELEASE_REASONS.get(frozenset(kind for kind in release_kinds if kind))
		if reason:
			return "Warehouse Transfer", reason
	if purpose and STOCK_ENTRY_TYPE_PURPOSES.get(entry_type) == purpose:
		if rule := BY_TYPE.get(entry_type):
			return MANUAL_DIRECTIONS[rule["direction"]], rule["list_reason"]
		# Sample custody uses named types backed by native receipts, issues or transfers.
		return BY_PURPOSE[purpose][0], entry_type
	return BY_PURPOSE.get(purpose, ("Unclassified", "Unclassified"))


def set_classification(doc, method=None):
	kinds = (row.get("custom_aki_release_kind") for row in doc.get("items") or ())
	doc.custom_aki_movement_direction, doc.custom_aki_movement_reason = classify(doc, kinds)


def install():
	from client_akivision.utils.custom_field_schema import ensure_excel_form_fields

	ensure_excel_form_fields(("Sales Order Item", "Stock Entry"))
	backfill()


def backfill():
	"""Fill missing classifications and correct returns classified by the old selector."""
	entry = frappe.qb.DocType("Stock Entry")
	detail = frappe.qb.DocType("Stock Entry Detail")
	fields = [
		entry.name, entry.stock_entry_type, entry.purpose, entry.is_return, entry.work_order,
		entry.custom_stock_direction, entry.custom_stock_reason,
	]
	# On first installation an existing ERPNext site may have no AKI quality fields yet.
	has_quality = frappe.db.has_column("Stock Entry", "custom_quality_inspection") and frappe.db.has_column(
		"Stock Entry Detail", "custom_aki_release_kind"
	)
	if has_quality:
		fields.append(entry.custom_quality_inspection)
	direction, reason = entry[DIRECTION], entry[REASON]
	missing = direction.isnull() | (direction == "") | reason.isnull() | (reason == "")
	transfer_types = [name for name, purpose in STOCK_ENTRY_TYPE_PURPOSES.items() if purpose == WORK_ORDER_TRANSFER]
	native_return = (entry.is_return == 1) & (
		(entry.purpose == WORK_ORDER_TRANSFER)
		| ((entry.purpose.isnull() | (entry.purpose == "")) & entry.stock_entry_type.isin([WORK_ORDER_TRANSFER, *transfer_types]))
		| ((entry.work_order != "") & (entry.stock_entry_type == "组装退料"))
	)
	pending = missing | (native_return & ((direction != "Stock Inbound") | (reason != "Production Material Return")))
	candidates = frappe.qb.from_(entry).select(entry.name).where(pending).orderby(entry.name).limit(BACKFILL_BATCH_SIZE)
	last_name = ""
	count = 0
	while names := candidates.where(entry.name > last_name).run(pluck=True):
		# Lock just this page and recheck in case a normal save already classified a draft.
		rows = (
			frappe.qb.from_(entry).select(*fields)
			.where(entry.name.isin(names) & pending).orderby(entry.name).for_update().run(as_dict=True)
		)
		quality_entries = [r.name for r in rows if r.custom_quality_inspection]
		kinds = defaultdict(set)
		if quality_entries:
			release_rows = (
				frappe.qb.from_(detail)
				.select(detail.parent, detail.custom_aki_release_kind)
				.where(
					(detail.parenttype == "Stock Entry")
					& (detail.parentfield == "items")
					& detail.parent.isin(quality_entries)
					& (detail.custom_aki_release_kind != "")
				)
				.for_update().run()
			)
			for parent, kind in release_rows:
				kinds[parent].add(kind)
		updates = {}
		for row in rows:
			direction_value, reason_value = classify(row, kinds[row.name])
			updates[row.name] = {DIRECTION: direction_value, REASON: reason_value}
		frappe.db.bulk_update("Stock Entry", updates, update_modified=False)
		last_name = names[-1]
		count += len(rows)
	if count:
		frappe.clear_document_cache("Stock Entry")
	return count
