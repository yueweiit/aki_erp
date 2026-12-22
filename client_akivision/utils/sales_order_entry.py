"""Reuse the native Sales Order permissions and item lookup for Desk entry."""

import frappe
from erpnext.controllers.queries import item_query
from frappe import _
from frappe.desk.search import make_dict_from_filter_list
from frappe.model import get_permitted_fields


PAGE = "sales-order-entry"
INTERNAL_MODEL = "custom_internal_model"


def can_create_sales_order():
	return frappe.session.user != "Guest" and frappe.has_permission("Sales Order", "create")


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def search_sales_order_items(doctype, txt, searchfield, start, page_len, filters, as_dict=False):
	if doctype != "Item":
		return []
	can_read = frappe.has_permission(doctype, "read")
	if not can_read and not frappe.has_permission(doctype, "select"):
		return []

	filters = frappe.parse_json(filters) or {}
	if isinstance(filters, list):
		filters = make_dict_from_filter_list(filters)
	filters = {**filters, "is_sales_item": 1}
	can_read_model = can_read and INTERNAL_MODEL in get_permitted_fields(doctype, ignore_virtual=True)
	rows = item_query(doctype, txt, INTERNAL_MODEL if can_read_model else "name", start, page_len, filters, as_dict)
	if not rows or not can_read_model or INTERNAL_MODEL in frappe.get_meta(doctype).get_search_fields():
		return rows

	# The native Link control checks the option text when accepting a keyboard selection.
	names = [row["name"] if as_dict else row[0] for row in rows]
	models = {
		row.name: row[INTERNAL_MODEL]
		for row in frappe.get_list(
			doctype, filters={"name": ["in", names]}, fields=["name", INTERNAL_MODEL], limit=len(names)
		)
	}
	if as_dict:
		return [{**row, INTERNAL_MODEL: models.get(row["name"])} for row in rows]
	return [(*row, models.get(row[0])) for row in rows]


class SalesOrderEntryPageMixin:
	def is_permitted(self):
		from client_akivision.utils.inventory_navigation import page_available
		return page_available(self.name) and super().is_permitted()


def ensure_schema():
	# Upgrade the old role snapshot once. The Desk role makes the Page
	# discoverable, and its controller checks create permission on every load.
	roles = frappe.get_all("Has Role", filters={"parenttype": "Page", "parent": PAGE}, pluck="role")
	if set(roles) != {"Desk User"}:
		frappe.reload_doc("client_akivision", "page", "sales_order_entry", force=True)


def configure_boot_entry(bootinfo):
	"""Add the entry without saving or exporting ERPNext's shared sidebar."""
	sidebars = bootinfo.get("workspace_sidebar_item", {})
	pages = bootinfo.get("page_info", {})
	allowed = PAGE in pages and can_create_sales_order()
	if not allowed:
		pages.pop(PAGE, None)

	def is_entry(item):
		return item.get("link_type") == "Page" and item.get("link_to") == PAGE

	for key, sidebar in sidebars.items():
		if key == "selling" or not allowed:
			# Treat entries persisted by the first implementation as stale.
			sidebar["items"] = [item for item in sidebar.get("items", []) if not is_entry(item)]

	selling = sidebars.get("selling")
	if not (allowed and selling):
		return
	items = selling["items"]
	position = next(
		(index + 1 for index, item in enumerate(items)
		 if item.get("link_type") == "DocType" and item.get("link_to") == "Sales Order"),
		len(items),
	)
	items.insert(position, {
		"type": "Link", "link_type": "Page", "link_to": PAGE,
		"label": _("Sales Order Entry"), "icon": "add", "child": 0,
	})
