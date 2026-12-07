"""Idempotent Stock sidebar entries owned by client_akivision."""

import frappe
from frappe import _

from client_akivision.utils.buying_sidebar import _ensure_single_link, _reindex


SIDEBAR_NAME = "Stock"
STANDARD_INVENTORY_LABELS = {
	("DocType", "Bin"): "Inventory Details",
	("Report", "Realtime Inventory"): "Realtime Inventory",
	("DocType", "Stock Entry"): "Stock Movements",
	("DocType", "Stock Reconciliation"): "Opening Stock and Adjustments",
}
STANDARD_INVENTORY_TARGETS = {target for _, target in STANDARD_INVENTORY_LABELS}

# Chinese link labels that must survive fixture re-syncs, without touching
# translations so other modules keep showing 送货单.
LINK_LABELS = {
	"Purchase Receipt": "采购入库",
	"Delivery Note": "销售出库",
	"Material Stocktake Summary": "物料库存汇总清点单",
}


def is_standard_inventory_link(item):
	"""Keep custom warehouse/report scopes separate from the standard entries."""
	return (
		item.get("type") == "Link"
		and (item.get("link_type"), item.get("link_to")) in STANDARD_INVENTORY_LABELS
		and not any(item.get(field) for field in ("filters", "route_options", "tab", "navigate_to_tab"))
	)


def configure_inventory_entries(sidebar):
	"""Promote only links already allowed in the current user's boot payload."""
	if not sidebar:
		return
	items = list(sidebar.get("items", []))
	priority = []
	for (link_type, target), label in STANDARD_INVENTORY_LABELS.items():
		item = next((row for row in items
			if is_standard_inventory_link(row) and row.get("link_type") == link_type
			and row.get("link_to") == target), None)
		if item is not None:
			items.remove(item)
			item.update(label=_(label), child=0)
			priority.append(item)
	position = max((index + 1 for index, row in enumerate(items)
		if row.get("link_type") in {"Workspace", "Dashboard"} and row.get("link_to") == "Stock"), default=0)
	items[position:position] = priority
	for index, item in enumerate(items, start=1):
		item["idx"] = index
	sidebar["items"] = items


def sync_stock_sidebar_entries():
	"""Keep the Stock master-data section label stable after migrations."""
	if not frappe.db.exists("Workspace Sidebar", SIDEBAR_NAME):
		return

	items = frappe.get_all(
		"Workspace Sidebar Item",
		filters={"parent": SIDEBAR_NAME},
		fields=["name", "idx", "label", "type", "link_type", "link_to", "filters", "route_options", "navigate_to_tab"],
		order_by="idx, creation",
	)
	section_types = {"Section Break", "Card Break", "Sidebar Item Group"}
	masters_section = next(
		(
			item
			for item in items
			if item.type in section_types
			and item.label in {"Setup", "设置", "Master", "Masters", "主数据"}
		),
		None,
	)
	if masters_section:
		frappe.db.set_value(
			"Workspace Sidebar Item",
			masters_section.name,
			"label",
			"Masters",
			update_modified=False,
		)

	for item in items:
		target = LINK_LABELS.get(item.link_to)
		if is_standard_inventory_link(item):
			target = STANDARD_INVENTORY_LABELS[item.link_type, item.link_to]
		if item.type == "Link" and target and item.label != target:
			frappe.db.set_value(
				"Workspace Sidebar Item",
				item.name,
				"label",
				target,
				update_modified=False,
			)

	inventory_items = [item for item in items if is_standard_inventory_link(item)]
	bin_item = _ensure_single_link(
		inventory_items,
		link_type="DocType",
		link_to="Bin",
		label="Inventory Details",
		icon="warehouse",
		child=0,
		parent=SIDEBAR_NAME,
	)
	if frappe.db.exists("Report", "Realtime Inventory"):
		_ensure_single_link(
			inventory_items, link_type="Report", link_to="Realtime Inventory",
			label="Realtime Inventory", icon="sheet", child=0, parent=SIDEBAR_NAME,
		)
	stocktake_item = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Material Stocktake Summary",
		label="物料库存汇总清点单",
		icon="clipboard-check",
		child=0,
		parent=SIDEBAR_NAME,
	)
	if frappe.db.exists("Report", "物料折旧汇总"):
		_ensure_single_link(
			items, link_type="Report", link_to="物料折旧汇总",
			label="物料折旧汇总", icon="chart-line", child=1, parent=SIDEBAR_NAME,
		)
	items = frappe.get_all("Workspace Sidebar Item", filters={"parent": SIDEBAR_NAME},
		fields=["name", "idx", "label", "type", "link_type", "link_to"], order_by="idx, creation")
	items = _move_after_dashboard(items, bin_item.name)
	items = _move_after_item(items, stocktake_item.name, bin_item.name)
	_reindex(items)
	group_stock_sidebar_entries()

	frappe.cache.delete_key("bootinfo")
	frappe.clear_cache()


def group_stock_sidebar_entries():
	"""Put every uncategorized inventory link in one final ``其他表单`` group."""
	from client_akivision.utils.workspace_sidebar import _sidebar_link_route_key

	items = frappe.get_all("Workspace Sidebar Item", filters={"parent": SIDEBAR_NAME},
		fields=["name", "label", "type", "link_type", "link_to", "filters", "route_options", "navigate_to_tab"],
		order_by="idx, creation")
	links = [item for item in items if item.type == "Link"]
	for item in list(links):
		if item.link_to == "Product List":
			frappe.delete_doc("Workspace Sidebar Item", item.name, ignore_permissions=True)
			links.remove(item)
	groups = [
		("入库与出库", ["Material Request", "Pick List", "Packing Slip"]),
	]
	# Reports are determined by their link type, plus Quick Stock Balance which
	# is shipped in ERPNext's Reports section as a DocType link.
	report_links = [item for item in links if item.link_type == "Report" or item.link_to == "Quick Stock Balance"]
	used = set()
	ordered = []

	def append_section(label, target_links, *, keep_closed=True):
		section = next((item for item in items if item.type == "Section Break"
			and item.label in {label, "Reports" if label == "报表" else label}), None)
		if not section:
			section = frappe.get_doc({"doctype": "Workspace Sidebar Item", "parent": SIDEBAR_NAME,
				"parenttype": "Workspace Sidebar", "parentfield": "items",
				"type": "Section Break", "label": label}).insert(ignore_permissions=True)
		frappe.db.set_value("Workspace Sidebar Item", section.name,
			{"label": label, "child": 0, "collapsible": 1, "keep_closed": int(keep_closed)}, update_modified=False)
		ordered.append(section)
		used.add(section.name)
		seen_targets = set()
		for target in target_links:
			matches = [item for item in links if item.name not in used and item.link_to == target]
			for item in matches:
				# Do not show duplicate navigation rows (not duplicate business data).
				key = item.link_to
				if item.link_to in STANDARD_INVENTORY_TARGETS:
					key = _sidebar_link_route_key({**item, "tab": item.get("navigate_to_tab")})
				if key in seen_targets:
					frappe.delete_doc("Workspace Sidebar Item", item.name, ignore_permissions=True)
					used.add(item.name)
					continue
				seen_targets.add(key)
				used.add(item.name)
				frappe.db.set_value("Workspace Sidebar Item", item.name, "child", 1, update_modified=False)
				ordered.append(item)

		return section

	# Keep only Home and Dashboard outside a section at the top.
	for item in links:
		if item.link_type == "Workspace" and item.link_to == SIDEBAR_NAME:
			frappe.db.set_value("Workspace Sidebar Item", item.name, "child", 0, update_modified=False)
			ordered.insert(0, item)
			used.add(item.name)
		elif item.link_type == "Dashboard" and item.link_to == SIDEBAR_NAME:
			frappe.db.set_value("Workspace Sidebar Item", item.name, "child", 0, update_modified=False)
			ordered.append(item)
			used.add(item.name)

	# Keep current balances and the existing summary report visible at the top.
	for target in ("Bin", "Realtime Inventory", "Stock Entry", "Stock Reconciliation", "Purchase Receipt", "Delivery Note",
		"Outbound List", "Material Stocktake Summary"):
		for item in links:
			if item.link_to == target and item.name not in used:
				if target in STANDARD_INVENTORY_TARGETS and not is_standard_inventory_link(item):
					continue
				frappe.db.set_value("Workspace Sidebar Item", item.name, "child", 0, update_modified=False)
				ordered.append(item)
				used.add(item.name)
	for label, targets in groups:
		append_section(label, targets)
	append_section("报表", [item.link_to for item in report_links])

	# This is deliberately last: every remaining link, regardless of its
	# original native section, is now easy to find under Other Forms.
	other_targets = [item for item in links if item.name not in used]
	append_section("其他表单", [item.link_to for item in other_targets])

	# Remove obsolete empty/native section headings after their links moved.
	for item in items:
		if item.type == "Section Break" and item.name not in used:
			frappe.delete_doc("Workspace Sidebar Item", item.name, ignore_permissions=True)
	_reindex(ordered)
	frappe.clear_cache()


def _move_after_dashboard(items, item_name):
	"""Place the Bin link right below the Dashboard (数据面板) entry."""
	target = next(item for item in items if item.name == item_name)
	ordered = [item for item in items if item.name != item_name]
	anchor_index = next(
		(
			index
			for index, item in enumerate(ordered)
			if item.type == "Link" and item.link_type == "Dashboard"
		),
		None,
	)
	if anchor_index is None:
		return items
	ordered.insert(anchor_index + 1, target)
	return ordered


def _move_after_item(items, item_name, anchor_name):
	"""Place a link immediately after an existing sidebar item."""
	if item_name == anchor_name:
		return items
	ordered = [item for item in items if item.name != item_name]
	anchor_index = next((index for index, item in enumerate(ordered) if item.name == anchor_name), None)
	if anchor_index is None:
		return items
	target = next(item for item in items if item.name == item_name)
	ordered.insert(anchor_index + 1, target)
	return ordered
