"""Upgrade only AKI job grants, without replacing manual roles or re-saving users."""

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from client_akivision.utils import access_policy as policy, access_policy_setup as setup
from client_akivision.utils import job_profiles as jobs, user_form

RETIRED = {
	jobs.SALES: {"Projects User"},
	jobs.LEAD: {"Projects User"},
	jobs.BUY: {"Projects User", setup.LEGACY_CREATOR},
	jobs.ENGINEERING: {"Manufacturing User", setup.LEGACY_CREATOR},
	jobs.QUALITY: {policy.STOCK_READER},
	jobs.WAREHOUSE: {setup.LEGACY_CREATOR},
}


def _add_role(parenttype, parent, role, idx, **flags):
	frappe.get_doc({"doctype": "Has Role", "parent": parent, "parenttype": parenttype,
		"parentfield": "roles", "role": role, "idx": idx, **flags}).db_insert()


def ensure_profiles():
	for role in sorted({r for group in setup.PROFILES.values() for r in group}):
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
	for name, roles in setup.PROFILES.items():
		if not frappe.db.exists("Role Profile", name):
			created = frappe.get_doc({"doctype": "Role Profile", "role_profile": name,
				"roles": [{"role": role} for role in roles]}).insert()
			frappe.db.after_rollback.add(created.unlock)
			continue
		# RoleProfile.on_update queues destructive re-saves of every linked account.
		profile = frappe.get_doc("Role Profile", name)
		existing = {row.role for row in profile.roles}
		for row in profile.roles:
			if row.role in RETIRED.get(name, ()):
				frappe.db.delete("Has Role", {"name": row.name})
		for idx, role in enumerate(sorted(set(roles) - existing), len(profile.roles) + 1):
			_add_role("Role Profile", name, role, idx)
		frappe.clear_document_cache("Role Profile", name)


def _users():
	marker = user_form.JOB_ROLE_FIELD
	result = dict(users=0, added=0, retired=0, manual_conflicts=0, modules=0)
	if not frappe.db.has_column("Has Role", marker):
		return result
	members = frappe.get_all("User Role Profile", filters={"parenttype": "User",
		"role_profile": ["in", sorted(jobs.STANDARD)]}, pluck="parent", distinct=True)
	for name in sorted(set(members) - {"Administrator", "Guest"}):
		doc = frappe.get_doc("User", name)
		jobs.invalidate(doc)
		profiles = user_form._profiles(doc)
		inherited = {r.role for profile in profiles for r in frappe.get_cached_doc("Role Profile", profile).roles}
		retired = set().union(*(RETIRED.get(p, set()) for p in profiles)) - inherited
		expected = {role for p in profiles for role in setup.PROFILES.get(p, ())}
		if doc.enabled and doc.user_type == "System User":
			for idx, role in enumerate(sorted(expected - {r.role for r in doc.roles}), len(doc.roles) + 1):
				_add_role("User", name, role, idx, **{marker: 1})
				result["added"] += 1
		for row in doc.roles:
			if row.role not in retired:
				continue
			if not row.get(marker):
				result["manual_conflicts"] += 1
				continue
			frappe.db.delete("Has Role", {"name": row.name})
			result["retired"] += 1
		if allowed := user_form.managed_modules(doc):
			for row in doc.block_modules:
				if row.module in allowed:
					frappe.db.delete("Block Module", {"name": row.name})
					result["modules"] += 1
			missing = set(user_form._module_context().all_modules) - allowed - {r.module for r in doc.block_modules}
			for module in sorted(missing):
				doc.append("block_modules", {"module": module}).db_insert()
				result["modules"] += 1
		frappe.clear_document_cache("User", name)
		frappe.clear_cache(user=name)
		result["users"] += 1
	return result


def _grant(dt, role, level=0, **rights):
	if not frappe.db.exists("DocType", dt):
		return
	if not any(p.role == role and p.permlevel == level and not p.if_owner and
		all(p.get(key) == value for key, value in rights.items()) for p in frappe.get_meta(dt).permissions):
		setup._grant(dt, role, level, **rights)


def _grants():
	_grant("Project", jobs.PROJECT_READER, read=1)
	for dt in ("Sample Loan In", "Sample Loan In Return"):
		_grant(dt, jobs.SAMPLE_READER, read=1)
	for dt in ("Work Order", "Job Card", "BOM"):
		_grant(dt, jobs.PRODUCTION_READER, read=1)
	_grant("Work Order", jobs.QUALITY_WORK_ORDER_READER, read=1)
	_grant("BOM", jobs.BOM_MAINTAINER, read=1, create=1, write=1, submit=1, cancel=1, amend=1)
	for dt in ("Workstation", "Operation", "Routing", "Company", "Warehouse", "UOM", "Item Group"):
		_grant(dt, jobs.BOM_MAINTAINER, select=1)
	_grant("Item", policy.MAINTAINER, read=1, write=1, create=1, **{"import": 1})
	# A standard Page can be overlaid by a site's Custom Role. Retain both sets of existing roles.
	if frappe.db.exists("Page", "sales-products"):
		custom = frappe.db.get_value("Custom Role", {"page": "sales-products"})
		type_, name = ("Custom Role", custom) if custom else ("Page", "sales-products")
		doc = frappe.get_doc(type_, name)
		if doc.roles and not any(r.role == policy.MAINTAINER for r in doc.roles):
			_add_role(type_, name, policy.MAINTAINER, len(doc.roles) + 1)
			frappe.clear_document_cache(type_, name)
	field = frappe.get_meta("Purchase Order").get_field("custom_procurement_specialist")
	if field and field.options == "Employee" and not field.ignore_user_permissions:
		make_property_setter("Purchase Order", field.fieldname, "ignore_user_permissions", 1, "Check",
			validate_fields_for_doctype=False)


def _field_level(table, fields, level):
	for field in sorted(fields):
		if frappe.get_meta(table).get_field(field).permlevel != level:
			make_property_setter(table, field, "permlevel", level, "Int", validate_fields_for_doctype=False)


def _financial_levels():
	"""Protect native queries as well as the document/print serializers.

	Keep existing finance levels on Project, BOM, Bin and sales cost breakdowns.
	Never replace existing role rows at unrelated levels.
	"""
	prices = {"Sales Order", "Delivery Note", "Purchase Order", "Purchase Receipt", "Supplier Quotation"}
	operations = {"Item", "Stock Entry", "Stock Reconciliation", "Material Request", "Work Order",
		"Job Card", "Stock Ledger Entry"}
	price_tables = set()
	for dt in sorted(prices | operations):
		tables = {df.options for df in frappe.get_meta(dt).get_table_fields(include_computed=dt == "Work Order")} | {dt}
		for table in sorted(tables):
			costs = setup.protected_fields(table)
			if dt in prices:
				fields = setup.purchase_price_fields(table) - costs
				if fields:
					price_tables.add(table)
					_field_level(table, fields, 7)
			if not policy.enabled():
				fields = {df.fieldname for df in frappe.get_meta(table).fields if df.fieldname in costs
					and df.fieldtype in {"Currency", "Float", "Percent", "Link"} and df.permlevel != 8}
				_field_level(table, fields, 6)
		if not policy.enabled():
			_grant(dt, policy.COST, 6, read=1, write=1)
	# Taxes and payment schedules can also belong to other transaction types.
	parents = set(prices)
	for table, field in (("DocField", "parent"), ("Custom Field", "dt")):
		parents.update(frappe.get_all(table, filters={"fieldtype": ["in", ["Table", "Table MultiSelect"]],
			"options": ["in", sorted(price_tables)]}, pluck=field))
	for dt in sorted(parents):
		if dt in policy.SALES:
			roles = {"Sales User", "Sales Manager"}
		elif dt in policy.PURCHASE:
			roles = {"Purchase User", "Purchase Manager", policy.PRICE_ENTRY}
		else:
			roles = {p.role for p in frappe.get_meta(dt).permissions if p.read and not p.permlevel} & {
				"Sales User", "Sales Manager", "Purchase User", "Purchase Manager", "Accounts Manager",
				"Accounts User", "System Manager"}
		for role in sorted(roles | {policy.COST}):
			_grant(dt, role, 7, read=1, write=1)


def sync():
	"""Site-local, caller owns transaction. Never enable or reset legacy responsibility settings."""
	ensure_profiles()
	return sync_grants()


def sync_grants():
	"""Apply permissions after template roles are available, without re-saving linked users."""
	_grants()
	_financial_levels()
	result = _users()
	setup.ensure_inventory_access()
	frappe.clear_cache()
	return result
