import frappe
from frappe import _
from frappe.desk import reportview
from frappe.query_builder.functions import Count
from frappe.utils import cint


@frappe.whitelist()
@frappe.read_only()
def count_report_rows():
	"""Count the visible Report Builder rows, including child joins and grouping."""
	args = reportview.get_form_params()
	frappe.has_permission(args.doctype, "read", throw=True)
	if frappe.get_meta(args.doctype).is_virtual:
		return reportview.get_count()
	# Use the same field and filter validation as reportview.get. Keep the
	# projection so that a child column still joins its table when counting.
	fields = []
	for field in args.fields or []:
		if field not in fields:
			fields.append(field)
	limit = 1001 if cint(args.limit) else None
	query = reportview.execute(
		args.doctype,
		fields=fields,
		filters=args.filters,
		or_filters=args.or_filters,
		group_by=args.group_by,
		order_by=None,
		limit=limit,
		run=False,
	)
	count = frappe.qb.from_(query).select(Count("*"))
	if not limit or frappe.db.db_type != "mariadb":
		return count.run()[0][0]
	# Match the native Desk time budget for automatic counts.
	sql, params = count.walk()
	try:
		return frappe.db.sql("SET STATEMENT max_statement_time=1 FOR " + sql, params)[0][0]
	except Exception as exc:
		if not frappe.db.is_statement_timeout(exc):
			raise
		return None


def _join_conditions(conditions, operator):
	"""Keep the OR tree shallow even when all 500 displayed rows are selected."""
	if len(conditions) == 1:
		return conditions[0]
	mid = len(conditions) // 2
	return [
		_join_conditions(conditions[:mid], operator),
		operator,
		_join_conditions(conditions[mid:], operator),
	]


def _match_values(column, values):
	# Native equality/IN treats an empty string as also matching NULL. These
	# are distinct SQL groups, including the unmatched side of a child join.
	values = set(values)
	conditions = []
	if None in values:
		conditions.append([*column, "=", None])
		values.remove(None)
	if "" in values:
		conditions.append([*column, "like", ""])
		values.remove("")
	if values:
		conditions.append([*column, "in", list(values)])
	return _join_conditions(conditions, "or")


def _selected_row_filter(args, selected):
	def invalid():
		frappe.throw(_("Invalid export field selection."))

	if not isinstance(selected, list) or not 1 <= len(selected) <= 500:
		invalid()

	parent = args.doctype
	fields = {reportview.parse_field(field) for field in args.fields if isinstance(field, str)}
	children = {dt for dt, _field in fields if dt and dt != parent}
	if not children.issubset(df.options for df in frappe.get_meta(parent).get_table_fields()):
		invalid()
	if args.group_by:
		dt, field = reportview.parse_field(args.group_by)
		if (dt, field) not in fields:
			invalid()
		columns = [(dt or parent, field)]
	else:
		columns = [(parent, "name")]
		if not all((child, "name") in fields for child in children):
			invalid()
		columns.extend((child, "name") for child in sorted(children))

	keys = [field if dt == parent else f"{dt}:{field}" for dt, field in columns]
	expected = set(keys)
	for row in selected:
		if not isinstance(row, dict) or row.keys() != expected:
			invalid()
		if any(value is not None and not isinstance(value, (str, int, float)) for value in row.values()):
			invalid()
		if not args.group_by and not row["name"]:
			invalid()

	if len(keys) == 1:
		return _match_values(columns[0], (row[keys[0]] for row in selected))
	return _join_conditions(
		[
			_join_conditions(
				[_match_values(col, [row[key]]) for col, key in zip(columns, keys, strict=True)], "and"
			)
			for row in selected
		],
		"or",
	)


@frappe.whitelist()
@frappe.read_only()
def export_selected_report_rows():
	"""Restrict the native export to the checked detail tuples or aggregate groups."""
	from frappe.desk.utils import pop_csv_params

	args = reportview.get_form_params()
	frappe.has_permission(args.doctype, "read", throw=True)
	if frappe.get_meta(args.doctype).is_virtual or not args.fields:
		frappe.throw(_("Invalid export field selection."))
	selected = frappe.parse_json(args.selected_rows)
	condition = _selected_row_filter(args, selected)
	# Only forward the options used by Report Builder. The native writer and its
	# background job both enforce export permissions and record the access log.
	params = frappe._dict(
		{
			key: args[key]
			for key in (
				"doctype",
				"fields",
				"or_filters",
				"order_by",
				"group_by",
				"file_format_type",
				"title",
				"add_totals_row",
				"translate_values",
			)
			if key in args
		}
	)
	if not isinstance(args.filters or [], list) or params.file_format_type not in ("CSV", "Excel"):
		frappe.throw(_("Invalid export field selection."))
	params.filters = [_join_conditions([*(args.filters or []), condition], "and")]
	params.as_list = True
	params.limit = len(selected)
	csv_params = pop_csv_params(args)
	_check_selection_export_permission(params)
	if cint(args.export_in_background):
		email = frappe.get_cached_value("User", frappe.session.user, "email")
		frappe.enqueue(
			export_selected_report_job,
			queue="long",
			now=frappe.flags.in_test,
			user_email=email,
			form_params=params,
			csv_params=csv_params,
		)
		frappe.msgprint(
			_(
				"Your report is being generated in the background. You will receive an email on {0} with a download link once it is ready."
			).format(email)
		)
	else:
		return reportview._export_query(params, csv_params)


def _check_selection_export_permission(params):
	"""An arbitrary owner from GROUP BY cannot authorize the other contributing records."""
	if frappe.permissions.can_export(params.doctype):
		return
	if frappe.permissions.can_export(params.doctype, is_owner=True):
		other_owner = [params.doctype, "owner", "!=", frappe.session.user]
		if not reportview.execute(
			params.doctype,
			fields=["name"],
			filters=[[params.filters[0], "and", other_owner]],
			or_filters=params.or_filters,
			order_by=None,
			limit=1,
		):
			return
	raise frappe.PermissionError(_("You are not allowed to export {} doctype").format(params.doctype))


def export_selected_report_job(user_email, form_params, csv_params):
	form_params = frappe._dict(form_params)
	frappe.has_permission(form_params.doctype, "read", throw=True)
	_check_selection_export_permission(form_params)
	reportview.run_report_view_export_job(user_email, form_params, csv_params)
