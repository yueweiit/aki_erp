"""BOM cost visibility, independent of module navigation and BOM write access.

Field permissions protect standard ORM endpoints. The response boundary covers
controller RPCs (which also return an unfiltered document) without changing the
values used by ERPNext's internal costing methods.
"""

import frappe
from frappe import _

ROLE = "BOM Cost Viewer"
PERMLEVEL = 1
EXTRA_COST_FIELDS = {
	"BOM Operation": {"cost_per_unit", "base_cost_per_unit"},
	"BOM": {"custom_aki_fifo_cost_detail", "custom_aki_fifo_cost_status", "custom_aki_fifo_cost_updated",
		"custom_aki_fifo_cost_backup"},
}


def can_view_costs(user=None):
	from client_akivision.utils import access_policy as policy
	if policy.enabled():
		return policy.can_view_costs(user)
	user = user or frappe.session.user
	return user == "Administrator" or ROLE in frappe.get_roles(user)


def cost_fields():
	doctypes = {"BOM"} | {df.options for df in frappe.get_meta("BOM").get_table_fields()}
	return {
		dt: {df.fieldname for df in frappe.get_meta(dt).fields if df.fieldtype == "Currency"}
		| {df.fieldname for df in frappe.get_meta(dt).fields if df.fieldname in EXTRA_COST_FIELDS.get(dt, ())}
		for dt in doctypes
	}


def ensure_schema():
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter
	from frappe.permissions import add_permission

	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)
	for dt, fields in cost_fields().items():
		for field in fields:
			if frappe.get_meta(dt).get_field(field).permlevel != PERMLEVEL:
				make_property_setter(dt, field, "permlevel", PERMLEVEL, "Int")
	if not frappe.db.exists("Custom DocPerm", {"parent": "BOM", "role": ROLE, "permlevel": PERMLEVEL}):
		add_permission("BOM", ROLE, permlevel=PERMLEVEL, ptype="read")
	_restore_routing_permissions()
	# This fork's stock analysis includes purchase prices. Use Frappe's report
	# role mechanism so execution, exports and prepared reports share the gate.
	if frappe.db.exists("Report", "BOM Stock Analysis"):
		name = frappe.db.get_value("Custom Role", {"report": "BOM Stock Analysis"})
		doc = frappe.get_doc("Custom Role", name) if name else frappe.new_doc("Custom Role")
		doc.report = "BOM Stock Analysis"
		doc.set("roles", [{"role": ROLE}])
		doc.save(ignore_permissions=True)
	frappe.clear_cache(doctype="BOM")


def _restore_routing_permissions():
	"""BOM Operation is shared: Routing keeps its existing level-zero access."""
	from frappe.permissions import setup_custom_perms

	permissions = [p for p in frappe.get_meta("Routing").permissions if not p.permlevel]
	setup_custom_perms("Routing")
	for permission in permissions:
		filters = {"parent": "Routing", "role": permission.role,
			"permlevel": PERMLEVEL, "if_owner": permission.if_owner or 0}
		name = frappe.db.get_value("Custom DocPerm", filters)
		grant = frappe.get_doc("Custom DocPerm", name) if name else frappe.get_doc({
			"doctype": "Custom DocPerm", "parenttype": "DocType", "parentfield": "permissions", **filters,
		})
		grant.read = permission.read
		grant.write = permission.write
		grant.export = 0  # Custom DocPerm defaults this to 1, even above level zero.
		grant.save(ignore_permissions=True)
	frappe.clear_cache(doctype="Routing")


def scope_operation_queries():
	"""Keep direct shared-child queries inside the requested parent DocType.

	Frappe v16's child query joins parent names without a parenttype condition.
	A Routing named like a BOM must not grant access to that BOM's operations.
	Document reads already check the stored parent; this guards list/value APIs.
	"""
	form = frappe.form_dict
	path = getattr(getattr(frappe.local, "request", None), "path", "")
	is_operation = form.get("doctype") == "BOM Operation" or form.get("dt") == "BOM Operation"
	is_operation = is_operation or path.rstrip("/").endswith("/resource/BOM Operation")
	if not is_operation:
		return
	parenttypes = {value for key in ("parent", "parent_doctype", "parenttype")
		if isinstance(value := form.get(key), str)}
	parenttypes &= {"BOM", "Routing"}
	if not parenttypes:
		return
	filters = frappe.parse_json(form.get("filters")) or []
	if isinstance(filters, dict):
		# A separate AND condition cannot be weakened by an existing filter.
		filters = [[key, *(value if isinstance(value, (list, tuple)) else ["=", value])]
			for key, value in filters.items()]
	for parenttype in sorted(parenttypes):
		filters.append(["BOM Operation", "parenttype", "=", parenttype])
	form.filters = filters


def _basis_changed(current, previous, fields):
	return not previous or any((current.get(field) or 0) != (previous.get(field) or 0) for field in fields)


def preserve_cost_inputs(doc, method=None):
	"""Keep trusted costs only while their pricing basis remains unchanged."""
	from client_akivision.utils import access_policy as policy

	if frappe.session.user == "Administrator" or doc.flags.ignore_permissions:
		return
	level = 9 if policy.enabled() else PERMLEVEL
	if level in doc.get_permlevel_access("write"):
		return
	fields = cost_fields()
	previous = doc.get_doc_before_save()
	old = {row.name: row for row in previous.get_all_children()} if previous else {}
	material_changed = _basis_changed(doc, previous, (
		"company", "currency", "conversion_rate", "rm_cost_as_per", "buying_price_list",
		"plc_conversion_rate", "set_rate_of_sub_assembly_item_based_on_bom",
	))
	operation_changed = _basis_changed(doc, previous, ("currency", "conversion_rate"))
	reprice_items = []
	for row in [doc, *doc.get_all_children()]:
		source = previous if row is doc else old.get(row.name)
		if row.doctype == "BOM Item":
			basis = ("item_code", "bom_no", "uom", "stock_uom", "conversion_factor",
				"sourced_by_supplier", "is_phantom_item", "do_not_explode")
			if doc.rm_cost_as_per == "Price List":
				basis += ("qty",)
			if material_changed or _basis_changed(row, source, basis):
				source = None
				reprice_items.append(row)
		elif row.doctype == "BOM Operation" and (operation_changed or _basis_changed(
			row, source, ("operation", "workstation", "workstation_type")
		)):
			source = None
		for field in fields.get(row.doctype, ()):
			row.set(field, source.get(field) if source else 0)
	# Kept only in server-side flags; callers cannot submit these through JSON.
	doc.flags.akivision_reprice_items = reprice_items


def reprice_changed_items(doc):
	"""Use native prices after currency/UOM validation, including non-stock rows.

	The update_cost RPC bypasses validate(), and native calculate_rm_cost only
	refreshes stock rows. Both entry points reach this calculation boundary.
	"""
	for row in doc.flags.get("akivision_reprice_items", []):
		row.rate = doc.get_rm_rate({
			"company": doc.company,
			**{field: row.get(field) for field in (
				"item_code", "bom_no", "qty", "uom", "stock_uom", "conversion_factor",
				"sourced_by_supplier", "is_phantom_item",
			)},
		}, notify=False)
	doc.flags.akivision_reprice_items = []


def before_print(doc, method=None, print_settings=None):
	if not can_view_costs():
		doc.apply_fieldlevel_read_permissions()
	doc.set("custom_aki_fifo_cost_backup", None)


def redact(value, fields=None):
	"""Filter a BOM-specific value; never mutate a live costing document."""
	fields = fields if fields is not None else set().union(*cost_fields().values())
	if isinstance(value, list):
		return [redact(v, fields) for v in value]
	if isinstance(value, dict):
		return {k: redact(v, fields) for k, v in value.items() if k not in fields and k != "costs"}
	return value


def redact_diff(diff):
	fields = set().union(*cost_fields().values())
	diff = redact(diff, fields)
	diff["changed"] = [r for r in diff.get("changed", []) if r[0] not in fields]
	diff["row_changed"] = [
		[*r[:-1], [change for change in r[-1] if change[0] not in fields]]
		for r in diff.get("row_changed", [])
	]
	diff["row_changed"] = [r for r in diff["row_changed"] if r[-1]]
	return diff


def _is_bom_request(request):
	form = frappe.form_dict
	raw_doc = form.get("docs") or form.get("doc") or form.get("document")
	try:
		doc = frappe.parse_json(raw_doc) if isinstance(raw_doc, str) and raw_doc.lstrip().startswith("{") else raw_doc
	except (ValueError, TypeError):
		# Preserve the endpoint's original validation error on malformed input.
		doc = None
	path = request.path if request else ""
	return (form.get("dt") == "BOM" or form.get("doctype") == "BOM"
		or isinstance(doc, dict) and doc.get("doctype") == "BOM"
		or "/document/BOM/" in path or "/method/BOM/" in path)


def after_request(response, request=None):
	if not getattr(frappe.local, "session", None) or can_view_costs():
		return
	is_bom = _is_bom_request(request)
	# Check after authentication, including API-token authentication. The CSV
	# controller transport does not provide a field-aware export contract.
	if is_bom and frappe.form_dict.get("as_csv") and not response.is_json:
		response.status_code = 403
		response.headers.pop("Content-Disposition", None)
		response.content_type = "application/json"
		response.set_data(frappe.as_json({"message": _("BOM cost access is required for this export.")}))
		return
	if not response.is_json:
		return
	data = response.get_json()
	fields = cost_fields()

	def visit(value):
		if isinstance(value, list):
			return [visit(v) for v in value]
		if not isinstance(value, dict):
			return value
		if isinstance(value.get("doctype"), str) and value["doctype"] in fields and (
			value["doctype"] != "BOM Operation" or value.get("parenttype") != "Routing"
		):
			value = redact(value)
		if value.get("doctype") == "Version" and value.get("ref_doctype") == "BOM":
			value["data"] = frappe.as_json(redact_diff(frappe.parse_json(value.get("data") or "{}")))
		return {k: visit(v) for k, v in value.items()}

	data = visit(data)
	if is_bom:
		data = redact(data)
	info = (data.get("docinfo") or {}) if isinstance(data, dict) else {}
	if info.get("doctype") == "BOM":
		for version in info.get("versions", []):
			version["data"] = frappe.as_json(redact_diff(frappe.parse_json(version.get("data") or "{}")))
	response.set_data(frappe.as_json(data))


def version_has_permission(doc, user=None, permission_type=None):
	if doc.ref_doctype == "BOM" and not can_view_costs(user):
		return False
	return None


def version_query(user=None):
	return "" if can_view_costs(user) else "`tabVersion`.`ref_doctype` != 'BOM'"


@frappe.whitelist()
def get_bom_items(bom, company, qty=1, fetch_exploded=1):
	from erpnext.manufacturing.doctype.bom.bom import get_bom_items as original

	doc = frappe.get_doc("BOM", bom)
	doc.check_permission("read")
	if doc.company != company:
		frappe.throw(_("Company does not match the BOM."), frappe.PermissionError)
	result = original(bom, company, qty, fetch_exploded)
	return result if can_view_costs() else redact(result)


@frappe.whitelist()
def get_bom_diff(bom1, bom2):
	from erpnext.manufacturing.doctype.bom.bom import get_bom_diff as original

	for name in (bom1, bom2):
		frappe.get_doc("BOM", name).check_permission("read")
	result = original(bom1, bom2)
	return result if can_view_costs() else redact_diff(result)


def _export_fields(selected, *, child_fieldnames=False):
	"""Native exporters query child rows directly, outside field permissions."""
	selected = frappe.parse_json(selected) if selected else None
	fields = cost_fields()
	mapping = {"BOM": "BOM"}
	mapping.update({df.fieldname if child_fieldnames else df.options: df.options
		for df in frappe.get_meta("BOM").get_table_fields()})
	return {
		key: [field for field in (selected.get(key, []) if selected else
			["name", *[df.fieldname for df in frappe.get_meta(dt).fields]]) if field not in fields[dt]]
		for key, dt in mapping.items()
	}


@frappe.whitelist()
def export_data(doctype=None, parent_doctype=None, all_doctypes=True, with_data=False,
	select_columns=None, file_type="CSV", template=False, filters=None, export_without_column_meta=False):
	from frappe.core.doctype.data_export.exporter import export_data as original
	from client_akivision.utils import access_policy as policy

	dt = doctype[0] if isinstance(doctype, list) else doctype
	if dt == "BOM" and parent_doctype not in (None, "", "BOM"):
		frappe.throw(_("{0} is not a valid parent DocType for {1}").format(parent_doctype, dt), frappe.PermissionError)
	# Both the legacy public method and the policy wrapper reach this boundary.
	if (dt == "Bin" and not policy.can_view_inventory_value()) or policy.protect_amounts():
		from client_akivision.utils.access_policy_output import export_fields

		if frappe.get_meta(dt).istable:
			frappe.throw(_("Export the parent document to preserve responsibility checks."), frappe.PermissionError)
		if parent_doctype not in (None, "", dt):
			frappe.throw(_("{0} is not a valid parent DocType for {1}").format(parent_doctype, dt), frappe.PermissionError)
		select_columns = export_fields(select_columns, dt)
	if (dt in cost_fields() or parent_doctype == "BOM") and not can_view_costs():
		select_columns = _export_fields(select_columns)
	return original(doctype=doctype, parent_doctype=parent_doctype, all_doctypes=all_doctypes,
		with_data=with_data, select_columns=select_columns, file_type=file_type, template=template,
		filters=filters, export_without_column_meta=export_without_column_meta)


@frappe.whitelist()
def download_template(doctype, export_fields=None, export_records=None, export_filters=None, file_type="CSV", template_sheet=None):
	from functools import partial

	from frappe.core.doctype.data_import.data_import import build_template_response
	from client_akivision.utils import access_policy as policy
	from client_akivision.utils.data_import_template import AKIDataImportExporter

	if ((doctype == "Bin" and not policy.can_view_inventory_value()) or policy.protect_amounts()) and export_records not in (None, "", "blank_template"):
		frappe.throw(_("Use the permission-aware document export for existing records."), frappe.PermissionError)
	if doctype == "BOM" and not can_view_costs():
		export_fields = _export_fields(export_fields, child_fieldnames=True)
	return build_template_response(
		doctype, export_fields, export_records, export_filters, file_type,
		exporter=partial(AKIDataImportExporter, template_sheet=template_sheet if export_records == "blank_template" else None),
	)
