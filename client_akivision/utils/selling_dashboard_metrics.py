"""Configure the Selling workspace and its legacy dashboard."""

import json

import frappe

from client_akivision.utils.order_dashboard_metrics import get_order_card_values, sync_order_dashboard
from client_akivision.utils.sales_product_ranking import RANKING_BLOCK
from client_akivision.utils.workspace_sidebar import SIDEBAR_ROUTE_FIELDS, is_plain_link

AVERAGE_CARDS = {"Average Order Value", "Average Sales Order Value"}
SUMMARY_CARDS = {"Sales Orders", "Sales Orders Count", "Total Sales Amount", "Total Orders", "总订单数", "总销售额"}


def sync_sales_order_dashboard_link():
	"""Use the existing Selling dashboard entry for the AKI order dashboard."""
	page_name = "sales-order-dashboard"
	if not frappe.db.exists("Page", page_name):
		return
	items = frappe.get_all(
		"Workspace Sidebar Item", filters={"parent": "Selling"},
		fields=["name", "type", *SIDEBAR_ROUTE_FIELDS],
		order_by="idx asc",
	)
	if any(is_plain_link(item, "Page", page_name) for item in items):
		return
	old_link = next((item for item in items if is_plain_link(item, "Dashboard", "Selling")), None)
	if old_link:
		frappe.db.set_value(
			"Workspace Sidebar Item", old_link.name, {"link_type": "Page", "link_to": page_name},
			update_modified=False,
		)
		frappe.clear_document_cache("Workspace Sidebar", "Selling")
		frappe.cache.delete_key("bootinfo")


def _selling_workspace_content(content):
	blocks = []
	ranking = {"id": "akiSaleTop", "type": "custom_block", "data": {"custom_block_name": RANKING_BLOCK, "col": 12}}
	position = 0
	for block in content:
		if not isinstance(block, dict) or not isinstance(block.get("type"), str) or not block["type"]:
			continue
		if block.get("data") is not None and not isinstance(block["data"], dict):
			continue
		data = block.get("data") or {}
		if block.get("type") == "number_card":
			name = data.get("number_card_name")
			if not isinstance(name, str) or not name or name in AVERAGE_CARDS:
				continue
			if name in SUMMARY_CARDS:
				block = {**block, "data": {**data, "col": 6}}
				position = len(blocks) + 1
		elif block.get("type") == "custom_block" and data.get("custom_block_name") == RANKING_BLOCK:
			continue
		elif block.get("type") == "chart" and not position:
			position = len(blocks) + 1
		blocks.append(block)
	blocks.insert(position, ranking)
	return blocks


def _sync_selling_workspace(cards=()):
	if not frappe.db.exists("Workspace", "Selling"):
		return
	workspace = frappe.get_doc("Workspace", "Selling")
	try:
		content = frappe.parse_json(workspace.content or "[]")
	except ValueError:
		content = None
	if not isinstance(content, list):
		frappe.logger("client_akivision").warning("Cannot sync the Selling workspace with an invalid layout")
		return

	if not frappe.db.exists("Custom HTML Block", RANKING_BLOCK):
		frappe.get_doc({
			"doctype": "Custom HTML Block", "name": RANKING_BLOCK, "html": "<div></div>",
		}).insert(ignore_permissions=True)

	updated_content = _selling_workspace_content(content)
	ranking_rows = [row for row in workspace.custom_blocks if row.custom_block_name == RANKING_BLOCK]
	card_rows = [row for row in workspace.number_cards if row.number_card_name not in AVERAGE_CARDS]
	card_names = {row.number_card_name for row in card_rows}
	missing_cards = [name for name in cards if name not in card_names]
	if (
		content == updated_content and len(ranking_rows) == 1
		and card_rows == workspace.number_cards and not missing_cards
	):
		return

	workspace.content = json.dumps(updated_content, ensure_ascii=False)
	workspace.set("number_cards", card_rows)
	for name in missing_cards:
		workspace.append("number_cards", {"number_card_name": name, "label": name})
	if len(ranking_rows) != 1:
		workspace.set("custom_blocks", [row for row in workspace.custom_blocks if row.custom_block_name != RANKING_BLOCK])
		workspace.append("custom_blocks", {"custom_block_name": RANKING_BLOCK, "label": RANKING_BLOCK})

	# A developer-mode bench must not export site-specific layout into ERPNext's source tree.
	developer_mode = frappe.conf.developer_mode
	try:
		frappe.conf.developer_mode = 0
		workspace.save(ignore_permissions=True)
	finally:
		frappe.conf.developer_mode = developer_mode


def ensure_selling_dashboard_cards():
	"""Create compatible number cards and attach them to the standard Selling dashboard."""
	sync_sales_order_dashboard_link()
	sync_order_dashboard(
		"Sales Order Trends",
		{
			"Annual Sales": "Sum",
			"Sales Orders Count": "Count",
			"Total Sales Amount": "Sum",
			"Average Sales Order Value": "Average",
		},
	)
	if not frappe.db.exists("Dashboard", "Selling"):
		_sync_selling_workspace()
		return
	cards = {
		"总订单数": get_order_card_values("Sales Order", "Count"),
		"总销售额": get_order_card_values("Sales Order", "Sum"),
		"整单已完成": get_order_card_values(
			"Sales Order",
			"Count",
			(
				["Sales Order", "per_delivered", ">=", 100],
				["Sales Order", "per_billed", ">=", 100],
			),
		),
	}
	for name, values in cards.items():
		if not frappe.db.exists("Number Card", name):
			frappe.get_doc(
				{
					"doctype": "Number Card",
					"name": name,
					"label": name,
					"module": "Selling",
					"is_public": 1,
					**values,
				}
			).insert(ignore_permissions=True)
		else:
			frappe.db.set_value("Number Card", name, values, update_modified=False)
		frappe.clear_document_cache("Number Card", name)

	dashboard = frappe.get_doc("Dashboard", "Selling")
	card_names = {row.card for row in dashboard.cards}
	missing_cards = [name for name in cards if name not in card_names]
	for name in missing_cards:
		dashboard.append("cards", {"card": name})
	# Reuse ERPNext's standard status-analysis donut; only attach it to the
	# dashboard when it is not already present.
	chart_name = "Sales Order Analysis"
	add_status_chart = frappe.db.exists("Dashboard Chart", chart_name) and not any(
		row.chart == chart_name for row in dashboard.charts
	)
	if add_status_chart:
		dashboard.append("charts", {"chart": chart_name})
	if missing_cards or add_status_chart:
		# Standard dashboards are protected outside developer mode. This hook runs
		# during migrations, where these controlled child-row additions are safe.
		dashboard.flags.ignore_validate = True
		developer_mode = frappe.conf.developer_mode
		try:
			# Avoid exporting this runtime customization into ERPNext's source tree.
			frappe.conf.developer_mode = 0
			dashboard.save(ignore_permissions=True)
		finally:
			frappe.conf.developer_mode = developer_mode
	_sync_selling_workspace(cards)
	frappe.clear_cache(doctype="Dashboard")
	frappe.clear_cache(doctype="Workspace")
