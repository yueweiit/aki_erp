import frappe
from frappe import _
from frappe.desk import reportview
from frappe.model import get_permitted_fields
from frappe.utils import sbool
from pypika import Case, Order
from pypika.functions import Coalesce, NullIf
from pypika.terms import Criterion


@frappe.whitelist()
def get_leaf_warehouses(warehouse):
	"""Return leaf Warehouses under the selected Warehouse.

	If a leaf warehouse is selected directly, return that warehouse so the filter
	still behaves naturally.
	"""
	if not warehouse:
		return []

	group = frappe.get_doc("Warehouse", warehouse)
	group.check_permission("read")

	if not group.is_group:
		return [group.name]

	return frappe.get_list(
		"Warehouse",
		filters={
			"company": group.company,
			"lft": [">=", group.lft],
			"rgt": ["<=", group.rgt],
			"is_group": 0,
		},
		pluck="name",
		order_by="lft asc",
		limit_page_length=0,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def search_inventory_warehouses(doctype, txt, searchfield, start, page_len, filters):
	if doctype != "Warehouse":
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	txt = (txt or "").strip()
	company = filters.get("company") if isinstance(filters, dict) else None
	warehouse_filters = {"disabled": 0}
	if company:
		warehouse_filters["company"] = company

	can_read_label = frappe.has_permission("Warehouse", "read") and _can_display_field(
		"Warehouse", "warehouse_name"
	)
	fields = ["name"]
	if can_read_label:
		fields.append("warehouse_name")

	warehouse = frappe.qb.DocType("Warehouse")
	# A Bin link applies its own User Permissions. Keep the Warehouse list restrictions too.
	visible_warehouses = frappe.get_list("Warehouse", fields=["name"], order_by=None, run=False)
	query = frappe.get_list(
		"Warehouse",
		filters=warehouse_filters,
		or_filters=[[field, "like", f"%{txt}%"] for field in fields] if txt else None,
		fields=fields,
		reference_doctype="Bin",
		order_by=None,
		limit_start=start,
		limit_page_length=page_len or 10,
		run=False,
	).where(warehouse.name.isin(visible_warehouses))
	if txt:
		relevance = Case().when(warehouse.name == txt, 0)
		if can_read_label:
			relevance = relevance.when(warehouse.warehouse_name == txt, 1)
		prefix_match = Criterion.any(warehouse[field].like(f"{txt}%") for field in fields)
		query = query.orderby(relevance.when(prefix_match, 2).else_(3))
	return query.orderby(warehouse.name).run(as_list=True)


@frappe.whitelist()
@frappe.read_only()
def get_inventory_detail_rows():
	"""Keep the native Bin list query and add display values for stock locations."""
	if frappe.form_dict.get("doctype") != "Bin":
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	if not frappe.has_permission("Warehouse", "read") or not _can_display_field("Bin", "warehouse"):
		return reportview.get()

	if direction := _warehouse_sort_direction(frappe.form_dict.get("order_by")):
		args = reportview.get_form_params()
		if (
			not (args.distinct or args.as_list)
			and (not args.group_by or args.group_by in ("name", "`tabBin`.`name`"))
			and any(field in ("warehouse", "`tabBin`.`warehouse`", "*") for field in args.fields or ())
		):
			return _sort_by_displayed_warehouse(args, direction)

	result = reportview.get()
	if not isinstance(result, dict) or "warehouse" not in result.get("keys", ()):
		return result

	index = result["keys"].index("warehouse")
	locations = inventory_locations({row[index] for row in result["values"] if row[index]})
	result["keys"].extend(["inventory_warehouse_group", "inventory_stock_location", "inventory_warehouse_label"])
	for row in result["values"]:
		row.extend(locations.get(row[index], (None, None, None)))
	return result


def _warehouse_sort_direction(order_by):
	column, _, direction = (order_by or "").partition(",")[0].strip().rpartition(" ")
	if column in ("warehouse", "`tabBin`.`warehouse`"):
		return {"asc": Order.asc, "desc": Order.desc}.get(direction.lower())


def _sort_by_displayed_warehouse(args, direction):
	# Start with the validated, permission-filtered native query and keep its page limits.
	query = reportview.execute(**{**args, "order_by": None, "run": False})
	bin_table = frappe.qb.DocType("Bin")
	locations = _location_query().as_("inventory_locations")
	warehouse_label = Coalesce(
		locations.inventory_warehouse_label,
		Case().when(locations.inventory_stock_location.notnull(), "").else_(bin_table.warehouse),
	)
	display_fields = (
		locations.inventory_warehouse_group,
		locations.inventory_stock_location,
		locations.inventory_warehouse_label,
	)
	query = (
		query.left_join(locations)
		.on(locations.stock_warehouse == bin_table.warehouse)
		.select(*display_fields)
	)
	if args.group_by:
		query = query.groupby(*display_fields)
	warehouse_number = Coalesce(locations.inventory_warehouse_group, bin_table.warehouse)
	rows = query.orderby(warehouse_label, warehouse_number, bin_table.name, order=direction).run(as_dict=True)
	if sbool(args.with_comment_count):
		reportview.DatabaseQuery("Bin")._add_comment_count(rows)
	return reportview.compress(rows, args=args)


def inventory_locations(warehouses):
	if not warehouses or not frappe.has_permission("Warehouse", "read"):
		return {}

	return {
		row.stock_warehouse: (
			row.inventory_warehouse_group,
			row.inventory_stock_location,
			row.inventory_warehouse_label,
		)
		for row in _location_query(warehouses).run(as_dict=True)
	}


def _location_query(warehouses=None):
	# Read the tree structure to resolve the physical warehouse even when its group
	# is hidden from the user. Only authorized leaf labels and group names are returned.
	can_read_label = _can_display_field("Warehouse", "warehouse_name")
	fields = ["name", "warehouse_name"] if can_read_label else ["name"]
	visible = frappe.get_list("Warehouse", fields=fields, order_by=None, run=False)
	visible_leaf = visible.as_("visible_stock_location")
	visible_group = visible.as_("visible_stock_warehouse")
	leaf = frappe.qb.DocType("Warehouse").as_("stock_location")
	root = frappe.qb.DocType("Warehouse").as_("warehouse_root")
	branch = frappe.qb.DocType("Warehouse").as_("warehouse_branch")

	# ERPNext creates the company-wide root with a translated name and no separate type marker.
	languages = {"en", "zh", "es", frappe.get_system_settings("language") or "en"}
	default_root_names = sorted({"All Warehouses", *(_("All Warehouses", lang=lang) for lang in languages)})
	warehouse_group = Case().when(root.warehouse_name.isin(default_root_names), branch.name).else_(root.name)
	has_location = warehouse_group.notnull()
	leaf_label, group_label = visible_leaf.name, visible_group.name
	if can_read_label:
		leaf_label = Coalesce(NullIf(visible_leaf.warehouse_name, ""), leaf_label)
		group_label = Coalesce(NullIf(visible_group.warehouse_name, ""), group_label)

	query = (
		frappe.qb.from_(leaf)
		.join(visible_leaf)
		.on(visible_leaf.name == leaf.name)
		.left_join(root)
		.on(
			(root.company == leaf.company)
			& (root.is_group == 1)
			& (root.parent_warehouse.isnull() | (root.parent_warehouse == ""))
			& (root.lft < leaf.lft)
			& (root.rgt > leaf.rgt)
		)
		.left_join(branch)
		.on(
			(branch.parent_warehouse == root.name)
			& (branch.company == leaf.company)
			& (branch.is_group == 1)
			& (branch.lft < leaf.lft)
			& (branch.rgt > leaf.rgt)
		)
		.left_join(visible_group)
		.on(visible_group.name == warehouse_group)
		.where(leaf.is_group == 0)
		.select(
			leaf.name.as_("stock_warehouse"),
			visible_group.name.as_("inventory_warehouse_group"),
			Case().when(has_location, leaf_label).as_("inventory_stock_location"),
			Case().when(has_location, group_label).else_(leaf_label).as_("inventory_warehouse_label"),
		)
	)
	return query.where(leaf.name.isin(sorted(warehouses))) if warehouses else query


def _can_display_field(doctype, fieldname):
	return fieldname in get_permitted_fields(doctype, permission_type="read") and all(
		df.fieldname != fieldname for df in frappe.get_meta(doctype).get_masked_fields()
	)
