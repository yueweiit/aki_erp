"""Idempotent Buying sidebar entries owned by client_akivision."""

import frappe

from client_akivision.utils.workspace_sidebar import (
	SIDEBAR_ROUTE_FIELDS,
	is_plain_link,
	reindex_sidebar_items as _reindex,
)


SIDEBAR_NAME = "Buying"


def sync_buying_sidebar_entries():
	"""Keep native Buying links in the Akivision sidebar layout."""
	if not frappe.db.exists("Workspace Sidebar", SIDEBAR_NAME):
		return

	items = _get_items()
	masters_section = _find_section(items, {"Setup", "设置", "Master", "Masters", "主数据"})
	if masters_section:
		frappe.db.set_value(
			"Workspace Sidebar Item",
			masters_section.name,
			"label",
			"Masters",
			update_modified=False,
		)
		masters_section.label = "Masters"

	# The Purchase Recommendation report link is superseded by Purchase Comparison.
	_remove_links("Report", "Purchase Recommendation")

	# Native scorecard masters are superseded by the auto rating engine
	# (Supplier Rating Settings); hide them from purchasing users.
	for scorecard_doctype in (
		"Supplier Scorecard",
		"Supplier Scorecard Criteria",
		"Supplier Scorecard Variable",
		"Supplier Scorecard Standing",
	):
		_remove_links("DocType", scorecard_doctype)
	items = _get_items()

	# Keep purchasing users focused on purchase requests while retaining the
	# native DocType link so the sidebar item remains visible in Desk.
	# Older sidebars may store the plain URL in either URL field.
	for item in items:
		if item.link_type != "URL":
			continue
		route = item.get("url") or item.link_to
		if route not in ("/app/material-request", "/desk/material-request"):
			continue
		if item.get("url") and item.link_to not in (None, "", route):
			continue
		if not is_plain_link({**item, "url": "", "link_to": route}, "URL", route):
			continue
		values = {"link_type": "DocType", "link_to": "Material Request", "url": ""}
		frappe.db.set_value("Workspace Sidebar Item", item.name, values, update_modified=False)
		item.update(values)
	request_link = next((item for item in items if is_plain_link(item, "DocType", "Material Request")), None)
	_ensure_single_link(items, link_type="DocType", link_to="Material Request", label="Purchase Request",
		icon=request_link.icon if request_link else "list", child=request_link.child if request_link else 0)

	purchase_receipt = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Purchase Receipt",
		label="Purchase Receipt",
		icon="receipt-text",
		child=0,
	)
	receiving_notice = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Purchase Receiving Notice",
		label="收料通知单",
		icon="package-check",
		child=0,
	)
	items = _move_after(items, receiving_notice.name, "Purchase Order")
	items = _move_after(items, purchase_receipt.name, "Purchase Receiving Notice")
	if frappe.db.exists("DocType", "Purchase Quality Return"):
		purchase_return = _ensure_single_link(
			items, link_type="DocType", link_to="Purchase Quality Return",
			label="采购退货", icon="package", child=0,
		)
		items = _move_after(items, purchase_return.name, "Purchase Receipt")
	if frappe.db.exists("DocType", "Purchase Follow Up"):
		purchase_follow_up = _ensure_single_link(
			items,
			link_type="DocType",
			link_to="Purchase Follow Up",
			label="采购对账单",
			icon="clipboard-check",
			child=0,
		)
		items = _move_after(items, purchase_follow_up.name, "Purchase Receipt")

	supplier_quote_import = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Supplier Quote Import",
		label="Supplier Quote Import",
		icon="import",
		child=0,
	)
	items = _move_after(items, supplier_quote_import.name, "Supplier Quotation")

	purchase_comparison = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Purchase Comparison",
		label="Purchase Comparison",
		icon="chart-candlestick",
		child=0,
	)
	items = _move_after(items, purchase_comparison.name, "Supplier Quote Import")
	consolidation = _ensure_single_link(
		items,
		link_type="Page",
		link_to="supplier-purchase-consolidation",
		label="按供应商汇总待下单",
		icon="layers",
		child=0,
	)
	items = _move_after(items, consolidation.name, "Purchase Comparison")
	purchase_items = _ensure_single_link(
		items, link_type="Page", link_to="purchase-items", label="物料表", icon="package", child=0,
	)
	items = _move_after(items, purchase_items.name, "Purchase Comparison")

	purchase_taxes_template = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Purchase Taxes and Charges Template",
		label="Purchase Taxes and Charges Template",
		icon="",
		child=1,
	)
	items = _move_before_section(items, purchase_taxes_template.name, {"Reports", "报表"})

	quote_llm_settings = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Quote LLM Settings",
		label="Quote LLM Settings",
		icon="settings",
		child=1,
	)
	items = _move_before_section(items, quote_llm_settings.name, {"Reports", "报表"})

	# Persist every preceding move before re-reading the database below. Without
	# this, a fresh production sidebar (where the three custom links are newly
	# created at the bottom) loses the in-memory ordering and keeps them below
	# the Settings section.
	_reindex(items)

	# 默认评级配置已并入采购设置页签，不再需要独立侧边栏入口。
	_remove_links("DocType", "Supplier Rating Settings")
	items = _get_items()

	supplier_rating_standard = _ensure_single_link(
		items,
		link_type="DocType",
		link_to="Supplier Rating Standard",
		label="Supplier Rating Standard",
		icon="",
		child=1,
	)
	if any(
		item.type == "Link" and item.link_type == "DocType" and item.link_to == "Supplier Group"
		for item in items
	):
		items = _move_after(items, supplier_rating_standard.name, "Supplier Group")
	else:
		items = _move_before_section(items, supplier_rating_standard.name, {"Reports", "报表"})

	# Always persist the final order. The old conditional reindex only ran when
	# Supplier Group was absent, so deployed sites with that native link kept
	# Purchase Receipt / Quote Import / Purchase Comparison at the sidebar end.
	_reindex(items)

	group_buying_sidebar_entries()
	frappe.cache.delete_key("bootinfo")
	frappe.clear_cache()


def group_buying_sidebar_entries():
	"""Group common purchasing links without changing their routes or filters."""
	if not frappe.db.exists("Workspace Sidebar", SIDEBAR_NAME):
		return
	items = _get_items()
	groups = [
		("需求与询价", ["Material Request", "Request for Quotation"]),
		("订购与收货", ["Purchase Order", "Purchase Receiving Notice", "Purchase Receipt", "Purchase Quality Return"]),
		("对账与开票", ["Purchase Follow Up", "Purchase Invoice"]),
	]
	ordered = [item for item in items if item.type == "Link" and item.link_to == "Buying"]
	used = {item.name for item in ordered}
	for label, targets in groups:
		section = next((item for item in items if item.type == "Section Break" and item.label == label), None)
		if not section:
			section = _create_item({"type": "Section Break", "label": label, "collapsible": 0})
		frappe.db.set_value("Workspace Sidebar Item", section.name,
			{"collapsible": 0, "keep_closed": 0, "child": 0}, update_modified=False)
		ordered.append(section)
		used.add(section.name)
		for target in targets:
			for item in items:
				if item.type == "Link" and item.link_to == target and item.name not in used:
					frappe.db.set_value("Workspace Sidebar Item", item.name, "child", 1, update_modified=False)
					ordered.append(item)
					used.add(item.name)
	# Only the eight workflow forms stay expanded. Keep every other form/page
	# accessible in one collapsed group, while reports retain their own group.
	for label, is_report in (("报表", True), ("其他表单", False)):
		links = [item for item in items if item.type == "Link" and item.name not in used
			and (item.link_type == "Report") == is_report]
		if not links:
			continue
		labels = {label, "Other Forms" if not is_report else "Reports"}
		section = _find_section(items, labels)
		if not section:
			section = _create_item({"type": "Section Break", "label": label})
		frappe.db.set_value("Workspace Sidebar Item", section.name,
			{"collapsible": 1, "keep_closed": 1, "child": 0}, update_modified=False)
		ordered.append(section)
		used.add(section.name)
		for item in links:
			frappe.db.set_value("Workspace Sidebar Item", item.name, "child", 1, update_modified=False)
			ordered.append(item)
			used.add(item.name)
	# Remove obsolete headings only; no form links or business records are deleted.
	for item in items:
		if item.type in {"Section Break", "Card Break", "Sidebar Item Group"} and item.name not in used:
			frappe.db.delete("Workspace Sidebar Item", {"name": item.name})
	_reindex(ordered)
	frappe.clear_cache()


def _get_items():
	return frappe.get_all(
		"Workspace Sidebar Item",
		filters={"parent": SIDEBAR_NAME},
		fields=["name", "idx", "label", "type", "icon", "child", *SIDEBAR_ROUTE_FIELDS],
		order_by="idx, creation",
	)


def _find_section(items, labels):
	section_types = {"Section Break", "Card Break", "Sidebar Item Group"}
	return next((item for item in items if item.type in section_types and item.label in labels), None)


def _remove_links(link_type, link_to):
	"""Delete plain links to this destination, retaining configured views."""
	for item in _get_items():
		if is_plain_link(item, link_type, link_to):
			frappe.delete_doc("Workspace Sidebar Item", item.name, force=True, ignore_permissions=True)


def _ensure_single_link(items, *, link_type, link_to, label, icon, child, parent=SIDEBAR_NAME):
	matches = [
		item for item in items if is_plain_link(item, link_type, link_to)
	]
	item = matches[0] if matches else None

	for duplicate in matches[1:]:
		frappe.delete_doc("Workspace Sidebar Item", duplicate.name, force=True, ignore_permissions=True)
		items.remove(duplicate)

	if not item:
		item = _create_item(
			{
				"label": label,
				"type": "Link",
				"link_type": link_type,
				"link_to": link_to,
				"icon": icon,
				"child": child,
			},
			parent=parent,
		)
		items.append(item)
	else:
		frappe.db.set_value(
			"Workspace Sidebar Item",
			item.name,
			{"label": label, "icon": icon, "child": child},
			update_modified=False,
		)
		item.label = label

	return item


def _create_item(values, parent=SIDEBAR_NAME):
	item = frappe.get_doc(
		{
			"doctype": "Workspace Sidebar Item",
			"parent": parent,
			"parenttype": "Workspace Sidebar",
			"parentfield": "items",
			"idx": 9999,
			"collapsible": 1,
			"indent": 0,
			"keep_closed": 0,
			"show_arrow": 0,
			**values,
		}
	)
	item.insert(ignore_permissions=True)
	return frappe._dict(
		{
			"name": item.name,
			"idx": item.idx,
			"label": item.label,
			"type": item.type,
			"link_type": item.link_type,
			"link_to": item.link_to,
		}
	)


def _move_after(items, item_name, anchor_link_to):
	target = next(item for item in items if item.name == item_name)
	ordered = [item for item in items if item.name != item_name]
	anchor_index = next(
		(
			index
			for index, item in enumerate(ordered)
			if item.type == "Link" and item.link_type == "DocType" and item.link_to == anchor_link_to
		),
		None,
	)
	if anchor_index is None:
		return items
	ordered.insert(anchor_index + 1, target)
	return ordered


def _move_before_section(items, item_name, section_labels):
	target = next(item for item in items if item.name == item_name)
	ordered = [item for item in items if item.name != item_name]
	section_types = {"Section Break", "Card Break", "Sidebar Item Group"}
	section_index = next(
		(
			index
			for index, item in enumerate(ordered)
			if item.type in section_types and item.label in section_labels
		),
		None,
	)
	if section_index is None:
		ordered.append(target)
	else:
		ordered.insert(section_index, target)
	return ordered
