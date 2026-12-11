import frappe
from frappe import _

from client_akivision.utils.sample_loan_settings import storage_warehouses, warehouses as sample_warehouses


def execute(filters=None):
	"""Run the configured summary query with safe optional filter defaults."""
	filters = frappe._dict(filters or {})
	filters.company = filters.get("company") or frappe.defaults.get_user_default("Company") or ""
	filters.internal_model = filters.get("internal_model") or ""
	filters.external_model = filters.get("external_model") or ""

	companies = [filters.company] if filters.company else frappe.get_all("Company", pluck="name")
	storage, away = set(), set()
	for company in companies:
		_, lent = sample_warehouses(company)
		storage.update(storage_warehouses(company))
		if lent:
			away.add(lent)
	retention = frappe.db.get_single_value("Stock Settings", "sample_retention_warehouse")
	if retention:
		storage.add(retention)
	filters.sample_storage = tuple(storage - away) or ("",)
	filters.on_loan = tuple(away) or ("",)
	filters.sample_locations = tuple(storage | away) or ("",)

	query = frappe.db.get_value("Report", "Summary Calculation", "query")
	if not query:
		frappe.throw(_("汇总计算报表查询尚未配置"))
	# Keep the report query configurable while adding stable item identity and
	# sample-warehouse stock semantics for older saved queries.
	query = query.replace(
		"SELECT\n    i.custom_internal_model",
		"SELECT\n    i.name AS `物料编码:Data:140`,\n    i.item_name AS `物料名称:Data:180`,\n    i.custom_internal_model",
		1,
	)
	query = query.replace("COALESCE(fgs.sample_qty, 0)", "COALESCE(sample_stock.sample_qty, 0)")
	query = query.replace("COALESCE(loan_out.loan_qty, 0)", "COALESCE(loan_stock.loan_qty, 0)")
	query = query.replace("loan_out.item_code", "loan_stock.item_code")
	query = query.replace("loan_out.loan_qty", "loan_stock.loan_qty")
	query = query.replace(
		'COALESCE(loan_stock.loan_qty, 0) + COALESCE(loan_in.loan_qty, 0) + COALESCE(wip.wip_qty, 0) AS "总计数量',
		'COALESCE(loan_stock.loan_qty, 0) + COALESCE(wip.wip_qty, 0) AS "总计数量',
		1,
	)
	query = query.replace(
		"CASE WHEN COALESCE(stock.stock_qty, 0) + COALESCE(loan_stock.loan_qty, 0)",
		"CASE WHEN COALESCE(stock.stock_qty, 0) + COALESCE(sample_stock.sample_qty, 0) + COALESCE(loan_stock.loan_qty, 0)",
		1,
	)
	query = query.replace(
		"WHERE (COALESCE(%(company)s, '') = '' OR stock_warehouse.company = %(company)s)\n    GROUP BY item_code\n) stock",
		"WHERE (COALESCE(%(company)s, '') = '' OR stock_warehouse.company = %(company)s)\n      AND stock_warehouse.name NOT IN %(sample_locations)s\n    GROUP BY item_code\n) stock",
		1,
	)
	query = query.replace(
		"LEFT JOIN (\n    SELECT item_code, COUNT(*) AS loan_qty\n    FROM `tabSample Loan Out Item` loi\n    INNER JOIN `tabSample Loan Out` lo ON lo.name = loi.parent\n    WHERE lo.docstatus = 1 AND IFNULL(loi.returned, 0) = 0\n      AND (COALESCE(%(company)s, '') = '' OR lo.company = %(company)s)\n    GROUP BY item_code\n) loan_out",
		"LEFT JOIN (\n    SELECT b.item_code, SUM(b.actual_qty) AS loan_qty\n    FROM `tabBin` b\n    INNER JOIN `tabWarehouse` lw ON lw.name = b.warehouse\n    WHERE lw.name IN %(on_loan)s\n      AND (COALESCE(%(company)s, '') = '' OR lw.company = %(company)s)\n    GROUP BY b.item_code\n) loan_stock",
		1,
	)
	query = query.replace(
		"FROM `tabItem` i\nLEFT JOIN (",
		"FROM `tabItem` i\nLEFT JOIN (\n    SELECT b.item_code, SUM(b.actual_qty) AS sample_qty\n    FROM `tabBin` b\n    INNER JOIN `tabWarehouse` sw ON sw.name = b.warehouse\n    WHERE sw.name IN %(sample_storage)s\n      AND (COALESCE(%(company)s, '') = '' OR sw.company = %(company)s)\n    GROUP BY b.item_code\n) sample_stock ON sample_stock.item_code = i.name\nLEFT JOIN (",
		1,
	)

	return get_columns(), frappe.db.sql(query, filters)


def get_columns():
	return [
		{"label": _("物料编码"), "fieldname": "item_code", "fieldtype": "Data", "width": 140},
		{"label": _("物料名称"), "fieldname": "item_name", "fieldtype": "Data", "width": 180},
		{"label": _("内部机种"), "fieldname": "internal_model", "fieldtype": "Data", "width": 120},
		{"label": _("外部型号"), "fieldname": "external_model", "fieldtype": "Data", "width": 180},
		{"label": _("销售品"), "fieldname": "sold_qty", "fieldtype": "Int", "width": 90},
		{"label": _("库存品"), "fieldname": "stock_qty", "fieldtype": "Float", "width": 90},
		{"label": _("样品"), "fieldname": "sample_qty", "fieldtype": "Float", "width": 80},
		{"label": _("借出样品"), "fieldname": "loan_out_qty", "fieldtype": "Float", "width": 100},
		{"label": _("借回样品"), "fieldname": "loan_in_qty", "fieldtype": "Float", "width": 100},
		{"label": _("在制品"), "fieldname": "wip_qty", "fieldtype": "Float", "width": 90},
		{"label": _("总计数量"), "fieldname": "total_qty", "fieldtype": "Float", "width": 100},
		{"label": _("状态"), "fieldname": "status", "fieldtype": "Data", "width": 90},
		{"label": _("备注"), "fieldname": "remarks", "fieldtype": "Data", "width": 180},
	]
