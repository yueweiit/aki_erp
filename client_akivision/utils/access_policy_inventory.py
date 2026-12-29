"""Permission-aware historical inventory quantities for operational staff."""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate
from frappe.utils.nestedset import get_descendants_of

from custom_filters.custom_filters.warehouse import inventory_query

from client_akivision.utils import access_policy as policy, job_profiles, job_scope, sample_loan_settings
from client_akivision.utils.inventory_read_scope import REPORT, company_inventory_report_filters
from client_akivision.utils.item_categories import FINISHED_GOODS_ITEM_GROUP


def sales_warehouses(company):
	"""Only usable storage locations count. Sample locations take precedence inside the FG tree."""
	away = sample_loan_settings.warehouses(company)[1]
	samples = set(sample_loan_settings.storage_warehouses(company, visible=True)) - {away}
	default = frappe.db.get_value("Company", company, "default_fg_warehouse")
	root = default and frappe.db.get_value(
		"Warehouse", {"company": company, "name": default, "disabled": 0}, ["lft", "rgt"], as_dict=True
	)
	if not root:
		return set(), samples
	leaves = frappe.get_list(
		"Warehouse",
		filters={"company": company, "disabled": 0, "is_group": 0, "lft": ["between", [root.lft, root.rgt]]},
		fields=["name", "warehouse_type", "custom_aki_stock_state"], limit_page_length=0,
	)
	finished = {
		row.name for row in leaves
		if row.warehouse_type != "Transit" and (row.custom_aki_stock_state or "Available") == "Available"
	}
	return finished - samples - {away}, samples


def visible_warehouse_names(company, requested=None, *, include_disabled=True):
	filters = {"company": company}
	if not include_disabled:
		filters["disabled"] = 0
	rows = inventory_query("Warehouse", filters=filters, fields=["name", "is_group", "lft", "rgt"]).run(as_dict=True)
	if requested:
		branch = next((row for row in rows if row.name == requested), None)
		if not branch:
			frappe.throw(_("Select a warehouse you can read in this company."), frappe.PermissionError)
		rows = [row for row in rows if branch.lft <= row.lft <= branch.rgt]
	if job_scope.workshop_only(job_profiles.assigned()):
		wip = frappe.db.get_value("Company", company, "default_wip_warehouse")
		# Intersect with the authorized leaves, including an explicitly selected branch.
		rows = [row for row in rows if row.name == wip]
	return {row.name for row in rows if not row.is_group}


def visible_item_groups(item_group):
	frappe.has_permission("Item Group", "select", doc=item_group, throw=True)
	# Select-only readers cannot list group documents. Expand just the selected
	# branch internally; the report intersects it with the readable Item query.
	return [item_group, *get_descendants_of("Item Group", item_group, ignore_permissions=True)]


def show_current_zero_finished_goods(filters):
	today = nowdate()
	return cint(filters.get("show_zero_finished_goods")) and getdate(filters.get("to_date") or today) == getdate(today)


def get_finished_goods_bins(warehouses, item_groups=None):
	"""Get current finished goods positions within the report's readable warehouse and item scope."""
	if not warehouses or (item_groups is not None and FINISHED_GOODS_ITEM_GROUP not in item_groups):
		return []
	if not frappe.has_permission("Bin", "read"):
		return []
	item_codes = frappe.get_list(
		"Item", filters={"item_group": FINISHED_GOODS_ITEM_GROUP, "is_stock_item": 1},
		pluck="name", limit_page_length=0,
	)
	if not item_codes:
		return []
	return inventory_query(
		"Bin", filters={"warehouse": ["in", tuple(warehouses)], "item_code": ["in", item_codes]},
		fields=["item_code", "warehouse", "planned_qty"],
	).run(as_dict=True)


def pending_production_column():
	return {"label": _("Pending Production Qty"), "fieldname": "planned_qty", "fieldtype": "Float", "width": 120}


def execute(filters):
	"""Compatibility entry for callers that explicitly request a quantity-only report."""
	from client_akivision.client_akivision.report.realtime_inventory.realtime_inventory import inventory_rows

	return inventory_rows(frappe._dict(filters or {}), include_values=False)


@frappe.whitelist()
def export_query():
	"""Keep native report execution, but never name a sales download after its hidden item codes."""
	from frappe.desk import query_report

	form = frappe.form_dict
	if form.get("report_name") != REPORT:
		return query_report.export_query()
	form.filters = company_inventory_report_filters(form.get("filters"))
	if not job_scope.sales_inventory_summary():
		return query_report.export_query()

	from frappe.desk.reportview import clean_params, parse_json
	from frappe.desk.utils import pop_csv_params

	params = frappe._dict(form)
	csv_params = pop_csv_params(params)
	clean_params(params)
	parse_json(params)
	params.custom_columns = []
	# Only visible filters belong in the workbook, even with an older Desk client.
	filters = params.filters or {}
	if not isinstance(filters, dict):
		frappe.throw(_("Invalid filters"))
	params.applied_filters = {
		_("Company"): filters.get("company"),
		_("Internal Model", context="Sales inventory"): filters.get("internal_model"),
	}
	if not cint(params.export_in_background):
		return _sales_export(params, csv_params)

	_check_sales_export()
	frappe.enqueue(_sales_export, params=params, csv_params=csv_params, background=True,
		queue="long", now=frappe.flags.in_test)
	frappe.msgprint(_("You will receive a download link by email when the inventory report is ready."))


def _check_sales_export():
	from client_akivision.utils import amount_protection

	# Permissions and the sales layout may have changed while the request was queued.
	if amount_protection.enabled() or not job_scope.sales_inventory_summary():
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	ref_doctype = frappe.get_cached_value("Report", "Realtime Inventory", "ref_doctype")
	frappe.permissions.can_export(ref_doctype, raise_exception=True)


def _sales_export(params, csv_params, background=False):
	from frappe.desk.query_report import _export_query
	from frappe.desk.utils import provide_binary_file, send_report_email

	_check_sales_export()
	_native_name, extension, content = _export_query(frappe._dict(params), csv_params, populate_response=False)
	name = _("Realtime Inventory")
	if background:
		email = frappe.get_cached_value("User", frappe.session.user, "email")
		return send_report_email(email, name, extension, content, attached_to_name="Realtime Inventory")
	provide_binary_file(name, extension, content)


@frappe.whitelist()
def latest_stock_qty(item_code, warehouse=None):
	from erpnext.stock.utils import get_latest_stock_qty as original
	if not policy.enabled() and not job_profiles.assigned():
		return original(item_code, warehouse)
	frappe.get_doc("Item", item_code).check_permission("read")
	filters = {"item_code": item_code}
	if warehouse:
		group = frappe.get_doc("Warehouse", warehouse)
		group.check_permission("read")
		filters["warehouse"] = ["in", frappe.get_list("Warehouse", filters={"lft": [">=", group.lft],
			"rgt": ["<=", group.rgt]}, pluck="name", limit_page_length=0)]
	return sum(flt(row.actual_qty) for row in frappe.get_list("Bin", filters=filters,
		fields=["actual_qty"], limit_page_length=0))


@frappe.whitelist()
def stock_dashboard(item_code=None, warehouse=None, item_group=None, start=0, sort_by="actual_qty", sort_order="desc"):
	from erpnext.stock.dashboard.item_dashboard import get_data as original
	from frappe.utils import cint, escape_html
	if not policy.enabled() and policy.can_view_inventory_value():
		return original(item_code, warehouse, item_group, start, sort_by, sort_order)
	quantity_fields = ["projected_qty", "reserved_qty", "reserved_qty_for_production", "reserved_qty_for_sub_contract", "actual_qty"]
	if sort_by not in ["item_code", "warehouse", *quantity_fields] or sort_order.lower() not in {"asc", "desc"}:
		frappe.throw(_("Invalid inventory sort order."))
	item_filters = {"name": item_code} if item_code else {}
	if item_group:
		item_filters["item_group"] = item_group
	items = frappe.get_list("Item", filters=item_filters, fields=["name", "item_name", "stock_uom", "has_batch_no", "has_serial_no"], limit_page_length=0)
	by_code = {row.name: row for row in items}
	warehouses = frappe.get_list("Warehouse", filters={"name": warehouse} if warehouse else {}, pluck="name", limit_page_length=0)
	if not items or not warehouses:
		return []
	fields = ["item_code", "warehouse", *quantity_fields]
	if policy.can_view_inventory_value():
		fields.append("valuation_rate")
	rows = frappe.get_list("Bin", filters={"item_code": ["in", list(by_code)], "warehouse": ["in", warehouses]},
		or_filters={field: ["!=", 0] for field in quantity_fields}, fields=fields,
		order_by=f"{sort_by} {sort_order}", limit_start=max(cint(start), 0), limit_page_length=21)
	from erpnext.stock.dashboard.item_dashboard import get_reserved_stock_details
	reserved = get_reserved_stock_details([r.item_code for r in rows], [r.warehouse for r in rows])
	for row in rows:
		item = by_code[row.item_code]
		row.update(item_name=escape_html(item.item_name or ""), stock_uom=escape_html(item.stock_uom or ""),
			disable_quick_entry=bool(item.has_batch_no or item.has_serial_no), reserved_stock=flt(reserved.get((row.item_code, row.warehouse))))
		row.item_code = escape_html(row.item_code)
		row.warehouse = escape_html(row.warehouse)
	return rows
