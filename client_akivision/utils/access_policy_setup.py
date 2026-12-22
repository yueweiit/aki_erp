"""Idempotent policy installation. Never assigns a role to a named employee."""

import re

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter
from frappe.permissions import setup_custom_perms
from frappe.utils.caching import request_cache

from client_akivision.utils import access_policy as policy

LEVEL = 9
PROFILES = {
	"AKI General Management": [policy.ADMIN, policy.COST, "Accounts Manager", "Sales User", "Purchase User", "Stock User", "Manufacturing User", "Projects Manager", "Quality Manager"],
	"AKI Finance": [policy.ADMIN, policy.COST, "Accounts Manager", "Sales User", "Purchase User", "Stock User", "Manufacturing User", "Projects Manager", "Quality Manager"],
	"AKI Sales Lead": ["Sales User", policy.SALES_READER, "AKI Stock Reader", "Projects User"],
	"AKI Sales": ["Sales User", policy.FINISHED_STOCK, "AKI Stock Reader", "Projects User"],
	"AKI Purchasing": ["Purchase User", policy.PRICE_ENTRY, "AKI Stock Reader", "Projects User"],
	"AKI Engineering": ["Projects User", "AKI Project Contributor", "Manufacturing User", "AKI Stock Reader"],
	"AKI Production": ["Manufacturing User", "AKI Stock Reader", policy.WAREHOUSE_SCOPE, "AKI Production Operator"],
	"AKI Warehouse": ["Stock User", policy.WAREHOUSE_SCOPE, "AKI Warehouse Operator"],
	"AKI Quality": ["Quality Manager", "AKI Quality Operator", "AKI Stock Reader"],
	"AKI Master Data": [policy.MAINTAINER],
}
TRANSACTION_PRICES = policy.SALES | policy.PURCHASE | {"Item Price", "Pricing Rule"}
OPERATIONS = {"Item", "Item Supplier", "Bin", "Stock Ledger Entry", "BOM", "BOM Item", "BOM Explosion Item", "BOM Operation",
	"BOM Scrap Item", "Work Order", "Work Order Item", "Work Order Operation", "Job Card", "Project",
	"Stock Entry", "Stock Entry Detail", "Stock Reconciliation", "Stock Reconciliation Item", "Delivery Note",
	"Delivery Note Item", "Material Request", "Material Request Item", "Routing", "Quotation Item",
	"Sales Order", "Sales Order Item", "Sales Invoice", "Sales Invoice Item", "Purchase Order",
	"Purchase Order Item", "Supplier Quotation", "Supplier Quotation Item", "Purchase Receipt",
	"Purchase Receipt Item", "Purchase Invoice", "Purchase Invoice Item"}


@request_cache
def operation_doctypes():
	"""Include monetary custom child rows (labor/budgets), not just native items."""
	doctypes = {dt for dt in OPERATIONS if frappe.db.exists("DocType", dt)}
	for dt in tuple(doctypes):
		doctypes.update(df.options for df in frappe.get_meta(dt).get_table_fields())
	return doctypes


@request_cache
def protected_fields(doctype):
	from client_akivision.utils.project_permissions import PROJECT_FINANCE_FIELDS
	from client_akivision.utils.sales_order_production_cost import SO_COST_FIELDS

	meta = frappe.get_meta(doctype)
	transaction = doctype in TRANSACTION_PRICES or doctype.removesuffix(" Item") in TRANSACTION_PRICES
	transaction = transaction or any(doctype in {df.options for df in frappe.get_meta(parent).get_table_fields()}
		for parent in TRANSACTION_PRICES if frappe.db.exists("DocType", parent))
	# Prices on sales/purchase transactions are allowed only after the row-scope check.
	fields = {df.fieldname for df in meta.fields if (
		(df.fieldtype == "Currency" and not transaction)
		or re.search(r"valuation|gross_profit|gross_margin|(^|_)cost($|_)|profit_margin", df.fieldname or "")
	) and df.fieldtype not in {"Tab Break", "Section Break", "Column Break"}}
	if doctype == "Bin":
		fields.update(policy.INVENTORY_VALUE_FIELDS)
	if doctype == "Project":
		fields |= {field for field in PROJECT_FINANCE_FIELDS if meta.has_field(field)}
	if doctype == "Sales Order":
		fields |= {field for field in SO_COST_FIELDS if meta.has_field(field)}
		fields |= {df.fieldname for df in meta.fields if df.permlevel == 8}
	if doctype == "Item Supplier":
		fields |= {field for field in ("custom_pricing_rule_summary", "custom_active_pricing_rule") if meta.has_field(field)}
	return fields


def _grant(doctype, role, level=0, **rights):
	if not frappe.db.exists("DocType", doctype):
		return
	setup_custom_perms(doctype)
	filters = {"parent": doctype, "role": role, "permlevel": level, "if_owner": 0}
	name = frappe.db.get_value("Custom DocPerm", filters)
	doc = frappe.get_doc("Custom DocPerm", name) if name else frappe.get_doc({
		"doctype": "Custom DocPerm", "parenttype": "DocType", "parentfield": "permissions", **filters})
	# Explicitly clear defaults (notably export=1) on new permission rows.
	for right in ("select", "read", "write", "create", "delete", "submit", "cancel", "amend", "report", "export", "print", "email", "share"):
		doc.set(right, int(bool(rights.get(right))))
	if "import" in rights:
		doc.set("import", int(bool(rights["import"])))
	doc.save(ignore_permissions=True)
	frappe.clear_cache(doctype=doctype)


def sync_inventory_value_role(doc, method=None):
	"""Derive the inventory field permission after native job/profile processing."""
	roles = {row.role for row in doc.roles}
	allowed = (doc.enabled and doc.user_type == "System User" and doc.name != "Administrator"
		and {policy.ADMIN, policy.COST} <= roles)
	if allowed and policy.INVENTORY_VALUE not in roles and frappe.db.exists("Role", policy.INVENTORY_VALUE):
		doc.append("roles", {"role": policy.INVENTORY_VALUE})
	if not allowed:
		for row in list(doc.roles):
			if row.role == policy.INVENTORY_VALUE:
				doc.remove(row)


def revoke_inventory_value_role(doc, method=None, *args):
	"""Role.disable_role removes Has Role rows directly, skipping User.validate."""
	source = args[0] if method == "after_rename" else doc.name
	if source not in (policy.ADMIN, policy.COST) or (method == "on_update" and not doc.disabled):
		return
	filters = {"parenttype": "User", "role": policy.INVENTORY_VALUE}
	users = frappe.get_all("Has Role", filters=filters, pluck="parent")
	if users:
		frappe.db.delete("Has Role", filters)
		for user in users:
			frappe.clear_document_cache("User", user)
			frappe.clear_cache(user=user)


def _inventory_value_level(meta):
	# Only the dedicated AKI grant belongs to us. Other grants (including
	# if_owner) cannot be identified as historical or site-managed reliably.
	occupied = {df.permlevel for df in meta.fields if df.fieldname not in policy.INVENTORY_VALUE_FIELDS}
	occupied.update(p.permlevel for p in meta.permissions if p.role != policy.INVENTORY_VALUE or p.if_owner)
	current = meta.get_field("valuation_rate").permlevel
	for level in (current, *range(LEVEL, 0, -1)):
		if level and level not in occupied:
			return level
	frappe.throw(_("No dedicated permission level is available for Bin valuation fields."))


def ensure_inventory_access():
	"""Reconcile only the derived grant. Never resave accounts or enable the global policy."""
	role = policy.INVENTORY_VALUE
	meta = frappe.get_meta("Bin")
	level = _inventory_value_level(meta)
	if not frappe.db.exists("Role", role):
		frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 0}).insert(ignore_permissions=True)
	for field in policy.INVENTORY_VALUE_FIELDS:
		if meta.get_field(field).permlevel != level:
			make_property_setter("Bin", field, "permlevel", level, "Int", validate_fields_for_doctype=False)
	_grant("Bin", role, level, read=1)
	for old_level in {meta.get_field(field).permlevel for field in policy.INVENTORY_VALUE_FIELDS} - {0, level}:
		frappe.db.delete("Custom DocPerm", {"parent": "Bin", "permlevel": old_level, "role": role, "if_owner": 0})
	frappe.clear_cache(doctype="Bin")
	# Stock-only readers need to choose a company, not open the company master.
	for dt in ("Company", "Item Group"):
		if not any(p.role == policy.STOCK_READER and not p.permlevel and (p.select or p.read)
			for p in frappe.get_meta(dt).permissions):
			_grant(dt, policy.STOCK_READER, select=1)
	memberships = frappe.get_all("Has Role", filters={"parenttype": "User",
		"role": ["in", [policy.ADMIN, policy.COST, role]]}, fields=["parent", "role", "name"])
	members = {}
	for row in memberships:
		members.setdefault(row.parent, {})[row.role] = row.name
	active = set(frappe.get_all("User", filters={"enabled": 1, "user_type": "System User"}, pluck="name"))
	for user, roles in members.items():
		eligible = user != "Administrator" and user in active and {policy.ADMIN, policy.COST} <= roles.keys()
		if eligible == (role in roles):
			continue
		if eligible:
			frappe.get_doc({"doctype": "Has Role", "parent": user, "parenttype": "User",
				"parentfield": "roles", "role": role}).db_insert()
		else:
			frappe.db.delete("Has Role", {"name": roles[role]})
		frappe.clear_document_cache("User", user)
		frappe.clear_cache(user=user)


LEGACY_CREATOR = "AKI Item Creator"
OLD_ITEM_PROFILES = ("AKI Purchasing", "AKI Engineering", "AKI Warehouse")


def item_maintenance_status():
	"""Deployment check. Report counts only, without identifying individual users."""
	active = set(frappe.get_all("User", filters={"enabled": 1, "user_type": "System User"}, pluck="name"))
	maintainers = set(frappe.get_all("Has Role", filters={"parenttype": "User", "role": policy.MAINTAINER}, pluck="parent"))
	conflicts = {p.role for p in frappe.get_meta("Item").permissions
		if not p.permlevel and (p.create or p.write or p.get("import")) and p.role != policy.MAINTAINER}
	grants = set(frappe.get_all("Has Role", filters={"parenttype": "User",
		"role": ["in", sorted(conflicts | {LEGACY_CREATOR})]}, pluck="parent"))
	return {"maintainers": len((maintainers & active) - {"Administrator"}),
		"conflicting_users": len((grants & active) - maintainers - {"Administrator"})}


def ensure_item_maintenance():
	"""Retire only the former AKI grants. Leave other profiles and manual grants intact."""
	from client_akivision.utils.user_form import JOB_ROLE_FIELD

	if not item_maintenance_status()["maintainers"]:
		frappe.logger().warning("No active AKI master data maintainer. Administrator can still maintain items.")
	members = frappe.get_all("User Role Profile", filters={"parenttype": "User"},
		fields=["parent", "role_profile"])
	affected = {m.parent for m in members if m.role_profile in OLD_ITEM_PROFILES}
	other_profiles = set(frappe.get_all("Has Role", filters={"parenttype": "Role Profile",
		"role": LEGACY_CREATOR, "parent": ["not in", OLD_ITEM_PROFILES]}, pluck="parent"))
	affected -= {m.parent for m in members if m.role_profile in other_profiles}
	frappe.db.delete("Has Role", {"parenttype": "Role Profile", "parent": ["in", OLD_ITEM_PROFILES],
		"role": LEGACY_CREATOR})
	for name in OLD_ITEM_PROFILES:
		frappe.clear_document_cache("Role Profile", name)
	if affected and frappe.db.has_column("Has Role", JOB_ROLE_FIELD):
		# Saving a Role Profile would overwrite other grants on every linked account.
		inherited = frappe.get_all("Has Role", filters={"parenttype": "User", "role": LEGACY_CREATOR,
			"parent": ["in", sorted(affected)], JOB_ROLE_FIELD: 1}, fields=["name", "parent"])
		if inherited:
			frappe.db.delete("Has Role", {"name": ["in", [r.name for r in inherited]]})
			for row in inherited:
				frappe.clear_document_cache("User", row.parent)
				frappe.clear_cache(user=row.parent)
	setup_custom_perms("Item")
	for role in ("Sales User", "Sales Manager", LEGACY_CREATOR, policy.ADMIN):
		filters = {"parent": "Item", "role": role, "permlevel": 0, "if_owner": 0}
		frappe.db.set_value("Custom DocPerm", filters, {"create": 0, "write": 0, "import": 0})
	_grant("Item", policy.MAINTAINER, read=1, create=1, write=1, **{"import": 1})
	status = item_maintenance_status()
	if status["conflicting_users"]:
		frappe.logger().warning("AKI Item write grants superseded by job restrictions: %d users", status["conflicting_users"])
	return status


def ensure_schema():
	for role in sorted({r for rows in PROFILES.values() for r in rows}):
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(ignore_permissions=True)
	create_custom_fields({"Supplier": [{"fieldname": "custom_responsible_buyer", "label": "Responsible Buyer",
		"fieldtype": "Link", "options": "User", "insert_after": "supplier_name", "in_list_view": 1}]}, update=True)
	ensure_item_maintenance()
	for name, roles in PROFILES.items():
		# Existing profiles may have been deliberately adjusted by the administrator.
		if not frappe.db.exists("Role Profile", name):
			frappe.get_doc({"doctype": "Role Profile", "role_profile": name,
				"roles": [{"role": role} for role in roles]}).insert(ignore_permissions=True)
		elif name in {"AKI Production", "AKI Warehouse", "AKI Quality"}:
			profile = frappe.get_doc("Role Profile", name)
			additions = {"AKI Production": {"AKI Production Operator"},
				"AKI Warehouse": {"AKI Warehouse Operator"},
				"AKI Quality": {"AKI Quality Operator", "AKI Stock Reader"}}[name]
			if {r.role for r in profile.roles} == set(roles) - additions:
				for role in sorted(additions):
					profile.append("roles", {"role": role})
				profile.save(ignore_permissions=True)
				profile.update_all_users()
	for dt in ("Item", "Bin", "Warehouse", "Item Reorder"):
		if not frappe.get_meta(dt).istable:
			_grant(dt, "AKI Stock Reader", read=1, report=1)
	for role in ("AKI Production Operator", "AKI Quality Operator"):
		_grant("Company", role, select=1)
	_grant("Material Request", "AKI Production Operator", read=1, create=1, write=1, submit=1)
	for dt in ("Purchase Receipt", "Stock Entry", "Warehouse", "Item", "BOM", "Stock Settings"):
		_grant(dt, "AKI Quality Operator", read=1)
	_grant("Quality Inspection", "AKI Warehouse Operator", read=1)
	_grant("Sales Order", policy.SALES_READER, read=1, print=1, export=1)
	for dt in ("Project", "Task"):
		_grant(dt, "AKI Project Contributor", read=1, write=1, create=1)
	_grant("Item", policy.ADMIN, read=1)
	for dt in ("Customer", "Supplier", "Item Group", "UOM", "Company"):
		_grant(dt, policy.ADMIN, read=1, write=1, create=1)
	for dt in policy.MASTERS - {"Item"}:
		_grant(dt, policy.MAINTAINER, read=1, create=1, write=1)
	for dt in ("Item Supplier Pricing Rule", "Item Price", "Pricing Rule"):
		_grant(dt, policy.PRICE_ENTRY, read=1, create=1, write=1)
	_grant("Supplier", policy.PRICE_ENTRY, read=1, create=1, write=1)
	if frappe.db.exists("Report", "Realtime Inventory"):
		_report_roles("Realtime Inventory", {"Stock User", "Stock Manager", "Accounts User", "Accounts Manager", "AKI Stock Reader"})
	ensure_inventory_access()
	if not policy.enabled():
		return
	# Generic automatic Item Price writes have no customer/supplier boundary.
	# Keep transaction rates and the explicitly scoped supplier-price entry service.
	frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 0)
	frappe.clear_document_cache("Stock Settings", "Stock Settings")
	price_tables = set()
	for dt in ("Purchase Order", "Purchase Receipt"):
		children = {df.options for df in frappe.get_meta(dt).get_table_fields()}
		price_tables.update(children)
		for table in {dt} | children:
			for field in purchase_price_fields(table) - protected_fields(table):
				make_property_setter(table, field, "permlevel", 7, "Int", validate_fields_for_doctype=False)
	# Configuration templates can share these tables too; preserve their finance
	# and purchasing roles without granting operational warehouse roles prices.
	parents = set(frappe.get_all("DocField", filters={"fieldtype": ["in", ["Table", "Table MultiSelect"]],
		"options": ["in", sorted(price_tables)]}, pluck="parent"))
	parents.update(frappe.get_all("Custom Field", filters={"fieldtype": ["in", ["Table", "Table MultiSelect"]],
		"options": ["in", sorted(price_tables)]}, pluck="dt"))
	for dt in sorted(parents - policy.SALES - policy.PURCHASE):
		for role in {p.role for p in frappe.get_meta(dt).permissions if p.read and p.permlevel == 0} & {
			"Purchase User", "Purchase Manager", "Sales User", "Sales Manager", "Accounts User", "Accounts Manager", "System Manager"} | {policy.COST}:
			_grant(dt, role, 7, read=1, write=1)
	# Taxes and payment schedules are shared child tables. Keep native sales and
	# purchasing users' access on every affected transaction parent.
	for dt in sorted(policy.SALES | policy.PURCHASE):
		if not frappe.db.exists("DocType", dt) or not price_tables.intersection(df.options for df in frappe.get_meta(dt).get_table_fields()):
			continue
		price_roles = ("Sales User", "Sales Manager") if dt in policy.SALES else ("Purchase User", "Purchase Manager", policy.PRICE_ENTRY)
		for role in (*price_roles, policy.COST):
			_grant(dt, role, 7, read=1, write=1)
	if frappe.db.exists("Report", "Realtime Inventory"):
		# Cached reports made under another responsibility scope must never be reused.
		frappe.db.set_value("Report", "Realtime Inventory", "prepared_report", 0)
	# Frappe may re-grant access from DocShare after a deny-only document hook.
	# Responsibility-controlled records therefore use roles/membership, not sharing.
	frappe.db.delete("DocShare", {"share_doctype": ["in", sorted(policy.SCOPED | policy.COST_DOCUMENTS)]})
	if frappe.db.exists("Report", "BOM Stock Analysis"):
		_report_roles("BOM Stock Analysis", {policy.COST})
	for dt in sorted(operation_doctypes() - {"Bin"}):
		if not frappe.db.exists("DocType", dt):
			continue
		fields = protected_fields(dt)
		child_costs = any(protected_fields(df.options) for df in frappe.get_meta(dt).get_table_fields())
		if not fields and not child_costs:
			continue
		for field in fields:
			if frappe.get_meta(dt).get_field(field).permlevel != LEVEL:
				make_property_setter(dt, field, "permlevel", LEVEL, "Int", validate_fields_for_doctype=False)
		if not frappe.get_meta(dt).istable:
			# Remove persisted broad grants from the previous schema helpers as well as native grants.
			setup_custom_perms(dt)
			levels = {LEVEL} | ({8} if dt == "Sales Order" else set()) | ({1} if dt == "BOM" else set())
			frappe.db.delete("Custom DocPerm", {"parent": dt, "permlevel": ["in", sorted(levels)]})
			_grant(dt, policy.COST, LEVEL, read=1, write=1)
	# Supplier rows contain versioned price summaries; keep them out of general Item reads.
	for field in ("supplier_items", "custom_purchase_average_cost_html"):
		if frappe.get_meta("Item").has_field(field):
			make_property_setter("Item", field, "permlevel", LEVEL, "Int", validate_fields_for_doctype=False)
	frappe.clear_cache()


def _report_roles(report, roles):
	name = frappe.db.get_value("Custom Role", {"report": report})
	doc = frappe.get_doc("Custom Role", name) if name else frappe.new_doc("Custom Role")
	doc.report = report
	doc.set("roles", [{"role": role} for role in sorted(roles) if frappe.db.exists("Role", role)])
	doc.save(ignore_permissions=True)


def purchase_price_fields(doctype):
	return {df.fieldname for df in frappe.get_meta(doctype).fields if df.fieldtype == "Currency"}
