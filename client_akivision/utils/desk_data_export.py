"""Desk exports from a business list or the Data Export form."""

import frappe
from frappe import _
from frappe.core.doctype.data_import.importer import get_id_field, template_field_label
from frappe.model import default_fields, get_permitted_fields, no_value_fields, optional_fields
from frappe.utils import cint

from client_akivision.utils import access_policy, bom_cost_permissions, excel_record_presentation
from client_akivision.utils.access_policy_output import common_cost_fields, download_template, protected_fields
from client_akivision.utils.access_policy_setup import operation_doctypes
from client_akivision.utils.data_import_template import DeskWorkbookExporter
from client_akivision.utils.item_categories import product_table_filters

AUDIT_FIELDS = {"owner": ("Created By", "Link"), "creation": ("Created On", "Datetime")}


def _context(doctype):
	meta = frappe.get_meta(doctype)
	if meta.istable or meta.issingle or meta.is_virtual:
		frappe.throw(_("Select a business document to export."))
	frappe.has_permission(doctype, "read", throw=True)
	if not frappe.permissions.can_export(doctype):
		frappe.permissions.can_export(doctype, is_owner=True, raise_exception=True)
	return meta


def _can_update(meta):
	from client_akivision.client_akivision.api.data_import import BLOCKED_DOCTYPES

	return bool(
		meta.allow_import
		and meta.name not in BLOCKED_DOCTYPES
		and frappe.has_permission(meta.name, "import")
		and frappe.has_permission(meta.name, "write")
		and not (access_policy.enabled() and not access_policy.can_view_costs())
	)


def blocked_columns(meta):
	restricted = access_policy.protect_amounts()
	operations = operation_doctypes() if restricted else set()
	common = common_cost_fields(operations) if restricted else set()
	costs = bom_cost_permissions.cost_fields() if not bom_cost_permissions.can_view_costs() else {}
	result = {}
	for dt in {meta.name, *(df.options for df in meta.get_table_fields())}:
		fields = common | costs.get(dt, set())
		if dt in operations:
			fields = fields | protected_fields(dt, meta.name if dt != meta.name else None)
		result[dt] = fields
	return result


def readable_columns(meta, excluded, parenttype=None):
	"""Use parent permission levels for fields in child tables, including fixed-column exports."""
	return set(get_permitted_fields(
		meta.name, parenttype=parenttype, permission_type="read", ignore_virtual=True
	)) - excluded[meta.name]


def can_read_table(meta, table):
	return not table.hidden and (
		not table.permlevel or frappe.session.user == "Administrator"
		or table.permlevel in meta.get_permlevel_access("read")
	)


def _groups(meta, purpose, excluded):
	if purpose not in ("view", "update"):
		frappe.throw(_("Invalid export purpose."))
	update = purpose == "update"
	if update and not _can_update(meta):
		frappe.throw(_("You do not have access to populated update templates."), frappe.PermissionError)
	write_levels = meta.get_permlevel_access("write") if update else ()
	admin = frappe.session.user == "Administrator"
	registry = excel_record_presentation.get_registry()["records"]
	business = next((r for r in registry.values() if r.get("doctype") == meta.name), {})
	defaults = set(business.get("list_fields") or [f.fieldname for f in meta.fields if f.in_list_view])
	result = []
	for table in [None, *meta.get_table_fields()]:
		if table and not can_read_table(meta, table):
			continue
		if (
			update
			and table
			and (table.read_only or (not admin and table.permlevel and table.permlevel not in write_levels))
		):
			continue
		group_meta = frappe.get_meta(table.options) if table else meta
		key = table.fieldname if table else meta.name
		parenttype = meta.name if table else None
		allowed = readable_columns(group_meta, excluded, parenttype)
		if update:
			allowed &= set(
				group_meta.get_permitted_fieldnames(
					parenttype=parenttype, permission_type="write", with_virtual_fields=False
				)
			)
		fields = [
			{
				"fieldname": "name",
				"label": _("Row ID") if table else _("ID"),
				"selectable": True,
				"locked": update,
				"child_identity": bool(update and table),
				"default_selected": not table,
			}
		]
		id_field = get_id_field(group_meta.name).fieldname if update else None
		for df in group_meta.fields:
			if (
				df.fieldname not in allowed
				or df.hidden
				or df.is_virtual
				or df.fieldtype in (*no_value_fields, "Password")
				or df.fieldname in {"lft", "rgt", "name"}
			):
				continue
			if update and (
				df.read_only
				or df.fieldtype == "Read Only"
				or df.fetch_from
				or df.set_only_once
				or df.fieldname == id_field
			):
				continue
			fields.append(
				{
					"fieldname": df.fieldname,
					"label": template_field_label(df),
					"selectable": True,
					"default_selected": not table
					and (df.fieldname in defaults or df.fieldname == meta.title_field),
				}
			)
		if not update and not table:
			for name, (label, _type) in AUDIT_FIELDS.items():
				fields.append({"fieldname": name, "label": _(label), "selectable": True})
		if not table or len(fields) > 1:
			result.append({"key": key, "label": _(table.label if table else meta.name), "fields": fields})
	return result


@frappe.whitelist()
def get_export_options(doctype, purpose="view"):
	meta = _context(doctype)
	return {"groups": _groups(meta, purpose, blocked_columns(meta)), "can_update": _can_update(meta)}


class BusinessExporter(DeskWorkbookExporter):
	"""Use the native permission-aware record query, with a single readable header row."""

	def get_exportable_fields(self, doctype, fieldnames):
		fields = super().get_exportable_fields(doctype, fieldnames)
		if doctype == self.doctype:
			for key in fieldnames:
				if key in AUDIT_FIELDS:
					label, fieldtype = AUDIT_FIELDS[key]
					fields.append(
						frappe._dict(fieldname=key, label=label, fieldtype=fieldtype, parent=doctype)
					)
		by_name = {df.fieldname: df for df in fields}
		return [by_name[name] for name in fieldnames if name in by_name]

	def add_header(self):
		headers = []
		for df in self.fields:
			label = template_field_label(df)
			if df.is_child_table_field:
				label = f"{label} ({template_field_label(df.child_table_df)})"
			if label in headers:
				label = f"{label} [{df.fieldname}]"
			headers.append(label)
		self.csv_array.append(headers)


def validate_export_filters(meta, filters, excluded):
	"""A restricted field must not be usable as a filter to infer its value."""
	related = {meta.name, *(df.options for df in meta.get_table_fields() if can_read_table(meta, df))}
	readable = {}
	for row in filters:
		if (
			not isinstance(row, list)
			or len(row) != 4
			or not isinstance(row[0], str)
			or row[0] not in related
			or not isinstance(row[1], str)
			or not isinstance(row[2], str)
		):
			frappe.throw(_("Invalid export filters."))
		df = frappe.get_meta(row[0]).get_field(row[1])
		if row[1] not in (*default_fields, *optional_fields) and (not df or df.fieldtype == "Password"):
			frappe.throw(_("Invalid export filters."))
		if row[0] not in readable:
			parent = meta.name if row[0] != meta.name else None
			readable[row[0]] = readable_columns(frappe.get_meta(row[0]), excluded, parent)
		if row[1] not in readable[row[0]]:
			frappe.throw(_("Invalid export filters."), frappe.PermissionError)


def _scope_filters(meta, scope, filters, names, product_table, excluded, product_scope=None):
	filters = [] if filters is None else frappe.parse_json(filters)
	names = [] if names is None else frappe.parse_json(names)
	if (
		scope not in ("all", "filtered", "selected")
		or not isinstance(filters, list)
		or not isinstance(names, list)
	):
		frappe.throw(_("Invalid export scope."))
	if (scope == "selected") != bool(names) or (scope == "filtered") != bool(filters):
		frappe.throw(_("Invalid export scope."))
	if any(not isinstance(name, str) or not name for name in names):
		frappe.throw(_("Invalid export scope."))
	validate_export_filters(meta, filters, excluded)
	if names:
		filters.append([meta.name, "name", "in", names])
	if cint(product_table):
		if meta.name != "Item":
			frappe.throw(_("Invalid export scope."))
		filters.extend(product_table_filters(product_scope))
	if not frappe.permissions.can_export(meta.name):
		filters.append([meta.name, "owner", "in", [frappe.session.user]])
	return filters


@frappe.whitelist()
def download_desk_export(
	doctype, fields, purpose="view", scope="all", filters=None, names=None, file_type="Excel",
	product_table=0, product_scope=None, aki_subcontracting=0,
):
	meta = _context(doctype)
	excluded = blocked_columns(meta)
	groups = _groups(meta, purpose, excluded)
	selected = frappe.parse_json(fields)
	if file_type not in ("Excel", "CSV") or not isinstance(selected, dict) or not selected.get(doctype):
		frappe.throw(_("Select at least one main document field."))
	allowed = {g["key"]: {f["fieldname"] for f in g["fields"]} for g in groups}
	columns = {}
	for key in [doctype, *(k for k in selected if k != doctype)]:
		values = selected[key]
		if (
			key not in allowed
			or not isinstance(values, list)
			or any(not isinstance(f, str) or f not in allowed[key] for f in values)
		):
			frappe.throw(_("Invalid export field selection."), frappe.PermissionError)
		if values:
			columns[key] = list(dict.fromkeys((["name"] if purpose == "update" else []) + values))
	query_filters = _scope_filters(meta, scope, filters, names, product_table, excluded, product_scope)
	if cint(aki_subcontracting):
		from client_akivision.utils.subcontracting_view import condition

		query_filters.append(condition(doctype))
	if purpose == "update":
		return download_template(doctype, columns, "by_filter", query_filters, file_type)
	BusinessExporter(
		doctype, export_fields=columns, export_data=True, export_filters=query_filters, file_type=file_type
	).build_response()
