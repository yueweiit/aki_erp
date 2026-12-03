"""Use the native Sales Order create permission for the Desk entry."""

import frappe
from frappe import _


PAGE = "sales-order-entry"


def can_create_sales_order():
	return frappe.session.user != "Guest" and frappe.has_permission("Sales Order", "create")


class SalesOrderEntryPageMixin:
	def is_permitted(self):
		if self.name == PAGE and not can_create_sales_order():
			return False
		return super().is_permitted()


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
