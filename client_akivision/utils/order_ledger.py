"""Order-based cash register. It does not post to ERPNext's accounts or stock."""

from datetime import date

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, now, nowdate

from client_akivision.utils import amount_protection as protection
from client_akivision.utils import job_profiles as jobs
from client_akivision.utils.kpi_page_permissions import readable_rows
from client_akivision.utils.order_record_permissions import get_order_scope_condition, is_scoped_user

ENTRY = "AKI Order Payment"
ALLOCATION = "AKI Order Payment Allocation"
CASHIER = "AKI Order Cashier"
START = "aki_order_ledger_started_at"
SALES = "Sales Order"
PURCHASE = "Purchase Order"
PAGES = {"order-receivables": SALES, "order-payables": PURCHASE}
API = "client_akivision.utils.order_ledger."
METHODS = {API + method for method in (
	"context", "query", "register", "review", "reverse", "openings", "download", "list_proofs", "upload_proof",
)}
PAGE_SIZE = 30
EXPORT_LIMIT = 10000
# The most recent explicit confirmation supersedes the first active snapshot.
# Both the report and locked write checks must select exactly the same reference.
REFERENCE_ORDER = """(e.entry_kind='Reconcile') DESC,
	CASE WHEN e.entry_kind='Reconcile' THEN e.creation END DESC, e.creation, e.name"""


def rename_party(doc, method, old, new, merge=False):
	"""Follow native link updates in the same transaction, including customer promotion."""
	if not frappe.db.table_exists(ENTRY):
		return
	order_type = {"Customer": SALES, "Supplier": PURCHASE}[doc.doctype]
	frappe.db.sql(
		"UPDATE `tabAKI Order Payment` SET party=%s WHERE order_type=%s AND party=%s",
		(new, order_type, old),
	)


def guard_order_identity(doc, method, old=None, new=None, merge=False):
	"""Allocation numbers remain reserved even after cancellation or full reversal."""
	if not frappe.db.table_exists(ALLOCATION):
		return
	names = tuple({name for name in (doc.name, old, new) if name})
	# Deletion and rename must see writes which committed while waiting for the order lock.
	if frappe.db.sql(
		"""SELECT 1 FROM `tabAKI Order Payment Allocation` a
		JOIN `tabAKI Order Payment` e ON e.name=a.parent
		WHERE a.order_no IN %s AND e.order_type=%s LIMIT 1"""
		+ ("" if method == "after_insert" else " FOR UPDATE"),
		(names, doc.doctype),
	):
		protection.reject(
			_("Order numbers with ledger history cannot be deleted, renamed or reused."), frappe.LinkExistsError,
		)


def install():
	if not frappe.db.exists("Role", CASHIER):
		frappe.get_doc({"doctype": "Role", "role_name": CASHIER, "desk_access": 1}).insert()
	# User.validate rebuilds a profile user's roles on every save. A supplemental
	# profile gives individual cashiers the role without granting a whole team access.
	if not frappe.db.exists("Role Profile", CASHIER):
		profile = frappe.get_doc({
			"doctype": "Role Profile", "role_profile": CASHIER, "roles": [{"role": CASHIER}],
		}).insert()
		frappe.db.after_rollback.add(profile.unlock)
	# Saved once, so a subsequent migrate never makes yesterday's new orders pending.
	if not frappe.db.get_global(START):
		frappe.db.set_global(START, now())


def cashier():
	return frappe.session.user == "Administrator" or CASHIER in frappe.get_roles()


def _allowed(order_type):
	if order_type not in (SALES, PURCHASE) or frappe.session.user in (None, "Guest"):
		return False
	profiles = jobs.assigned()
	if profiles:
		eligible = jobs.MANAGERS | (jobs.SELLERS if order_type == SALES else {jobs.BUY})
		if not profiles & eligible:
			return False
	elif frappe.session.user != "Administrator":
		roles = {"Sales User", "Sales Manager", "AKI Sales Order Reader"} if order_type == SALES else {
			"Purchase User", "Purchase Manager"
		}
		if not set(frappe.get_roles()) & (roles | {"AKI Business Administrator", "Accounts Manager"}):
			return False
	if not frappe.has_permission(order_type, "read") or not frappe.has_permission("Company", "read"):
		return False
	party = "customer" if order_type == SALES else "supplier"
	return {party, "currency", "grand_total", "transaction_date", "company"} <= set(get_permitted_fields(order_type))


def companies(order_type):
	if not frappe.db.get_global(START) or not _allowed(order_type):
		return []
	category = "sales" if order_type == SALES else "purchase"
	return [
		name for name in frappe.get_list("Company", pluck="name", order_by="name", limit_page_length=0)
		if protection.allowed(name, category, "finance")
	]


def add_sidebar_entries(bootinfo):
	for page, order_type in PAGES.items():
		selling = order_type == SALES
		sidebar = bootinfo.get("workspace_sidebar_item", {}).get("selling" if selling else "buying")
		if not sidebar or page not in bootinfo.get("page_info", {}):
			continue
		items = sidebar["items"]
		if any(item.get("link_to") == page for item in items):
			continue
		for i, item in enumerate(items):
			if item.get("link_to") == order_type and item.get("link_type") == "DocType":
				items.insert(i + 1, {
					"type": "Link", "link_type": "Page", "link_to": page, "child": item.get("child", 0),
					"label": _("Order Receivables") if selling else _("Order Payables"), "icon": "list",
				})
				break


def check_access(order_type, company, *, write=False, output=False):
	if company not in companies(order_type) or (write and not cashier()):
		protection.reject(_("You cannot access these order payments."), frappe.PermissionError)
	if output:
		protection.require(company, "sales" if order_type == SALES else "purchase", "finance", output=True)


def _reply(value):
	# Only this service may release a projected JSON response through amount_guard.
	frappe.flags.aki_ledger_response = True
	return value


@frappe.whitelist(methods=["GET"])
def context(order_type: str):
	allowed = companies(order_type)
	if not allowed:
		protection.reject(_("You cannot access these order payments."), frappe.PermissionError)
	category = "sales" if order_type == SALES else "purchase"
	return _reply({
		"companies": allowed, "can_register": cashier(), "today": nowdate(),
		"started": str(frappe.db.get_global(START))[:10],
		"output": [c for c in allowed if protection.allowed(c, category, "finance", output=True)],
		"can_export": bool(frappe.permissions.can_export(order_type)),
	})


def iso_date(value):
	try:
		return date.fromisoformat(value).isoformat()
	except (TypeError, ValueError):
		protection.reject(_("Choose a valid date."))


def scope(order_type):
	condition = readable_rows(order_type, "o.name")
	if is_scoped_user(order_type):
		condition += f" AND ({get_order_scope_condition(order_type, alias='o')})"
	return condition


def identifiers(order_type):
	return ("customer", "customer_name", "custom_sales_person", "per_delivered") if order_type == SALES else (
		"supplier", "supplier_name", "custom_procurement_specialist", "per_received"
	)


def parse_filters(filters):
	data = frappe.parse_json(filters) or {}
	if not isinstance(data, dict) or any(
		not isinstance(v, str) or len(v) > 160 for v in data.values()
	):
		protection.reject(_("Invalid order ledger filters."))
	return data


def _base(order_type, company, filters, view):
	"""One row per authorized order, including cancelled sources only when money was registered."""
	party, label, employee, progress = identifiers(order_type)
	fields = set(get_permitted_fields(order_type))

	def col(field):
		return f"o.{field}" if field in fields else "NULL"

	staff = col(employee)
	if order_type == SALES:
		staff = f"COALESCE(NULLIF({staff},''), {col('custom_excel_sales_person')})"
	values = {
		"company": company, "dt": order_type, "today": nowdate(), "started": frappe.db.get_global(START),
	}
	conditions = ["o.company = %(company)s", "o.docstatus in (1,2)"]
	if filters.get("order"):
		conditions.append("o.name = %(order)s")
		values["order"] = filters["order"]
	if filters.get("party"):
		conditions.append(f"o.{party} = %(party)s")
		values["party"] = filters["party"]
	if filters.get("currency"):
		conditions.append("o.currency = %(currency)s")
		values["currency"] = filters["currency"]
	if filters.get("keyword"):
		search = ["o.name", col("po_no"), col(party), col(label)]
		conditions.append("(" + " OR ".join(f"{key} LIKE %(keyword)s" for key in search) + ")")
		values["keyword"] = "%" + filters["keyword"] + "%"
	if filters.get("staff"):
		conditions.append(f"{staff} LIKE %(staff)s")
		values["staff"] = "%" + filters["staff"] + "%"
	for key, op in (("from_date", ">="), ("to_date", "<=")):
		if filters.get(key):
			values[key] = iso_date(filters[key])
			if view != "entries":
				conditions.append(f"o.transaction_date {op} %({key})s")
	if values.get("from_date", "") > values.get("to_date", "9999-12-31"):
		protection.reject(_("Choose a valid date range."))
	valid = "e.reversed_by IS NULL AND e.entry_kind != 'Reversal'"
	# Amounts are DECIMAL in SQL. Never join invoice or item rows to the cash allocations.
	cte = f"""
	WITH orders AS (
		SELECT o.name AS order_no, {col('po_no')} AS po_no, o.transaction_date, o.{party} AS party,
			{col(label)} AS party_name, {staff} AS staff, {col(progress)} AS progress,
			o.currency, o.grand_total AS total, o.docstatus, o.status AS order_status, o.creation
		FROM `tab{order_type}` o WHERE {' AND '.join(conditions)} {scope(order_type)}
	), entries AS (
		SELECT e.name AS entry_id, e.entry_kind, e.posting_date, e.creation AS recorded_at, e.owner,
			e.payment_method, e.bank_reference, e.remarks, e.reverses, e.reversed_by, e.proof_type,
			e.due_date, a.order_no, a.order_total, a.previous_total, a.amount,
			FIRST_VALUE(a.order_total) OVER (
				PARTITION BY a.order_no ORDER BY ({valid}) DESC, {REFERENCE_ORDER}
			) AS reference_total,
			CASE WHEN {valid} THEN 1 ELSE 0 END AS active
		FROM `tabAKI Order Payment` e JOIN `tabAKI Order Payment Allocation` a ON a.parent=e.name
		JOIN orders o ON o.order_no=a.order_no AND e.party=o.party AND e.currency=o.currency
		WHERE e.company=%(company)s AND e.order_type=%(dt)s
	), totals AS (
		SELECT order_no,
			SUM(CASE WHEN active=0 THEN 0 WHEN entry_kind='Refund' THEN -amount ELSE amount END) AS paid,
			MAX(CASE WHEN active=1 AND entry_kind='Opening' THEN 1 ELSE 0 END) AS opened,
			MAX(CASE WHEN active=1 AND entry_kind IN ('Payment','Refund') THEN posting_date END) AS latest,
			MAX(CASE WHEN active=1 AND entry_kind='Terms' THEN due_date END) AS due_date,
			MAX(CASE WHEN active=1 THEN reference_total END) AS reference_total
		FROM entries GROUP BY order_no
	), balances AS (
		SELECT o.*, t.latest, t.due_date, t.reference_total,
			COALESCE(t.reference_total<>o.total,0) AS amount_changed,
			CASE WHEN o.creation < %(started)s AND COALESCE(t.opened,0)=0 THEN NULL ELSE COALESCE(t.paid,0) END AS paid,
			(o.docstatus=2 OR o.order_status IN ('Cancelled','Closed') OR o.total<0
				OR COALESCE(t.reference_total<>o.total,0) OR COALESCE(t.paid,0)>o.total) AS exception
		FROM orders o LEFT JOIN totals t ON t.order_no=o.order_no
		WHERE o.docstatus=1 OR t.order_no IS NOT NULL
	), ledger AS (
		SELECT b.*, CASE WHEN docstatus=1 THEN total-paid END AS balance,
			CASE WHEN exception THEN 'exception' WHEN paid IS NULL THEN 'pending'
				WHEN total=paid THEN 'settled' WHEN paid=0 THEN 'unpaid' ELSE 'partial' END AS state,
			CASE WHEN exception=0 AND total>paid AND due_date<%(today)s THEN DATEDIFF(%(today)s,due_date)
				ELSE 0 END AS overdue_days
		FROM balances b
	)
	"""
	selection = "1=1"
	if state := filters.get("state"):
		values["state"] = state
		selection = "overdue_days>0" if state == "overdue" else "state=%(state)s"
	return cte, values, selection


# Exclude unknown opening balances and exceptions from the ordinary collection totals.
SUMS = """
	COUNT(*) AS order_count,
	SUM(CASE WHEN docstatus=1 THEN total ELSE 0 END) AS total,
	SUM(paid) AS paid,
	SUM(CASE WHEN exception=0 THEN balance END) AS balance,
	SUM(CASE WHEN exception=0 AND balance IS NOT NULL THEN IF(overdue_days>0,balance,0) END) AS overdue,
	SUM(state='pending') AS pending_count, SUM(exception) AS exceptions
"""


def readable_allocation(order_type):
	"""Order access predicate for the entry and allocation aliases e and a."""
	return f"""SELECT 1 FROM `tab{order_type}` o
		WHERE o.name=a.order_no AND o.company=%(company)s AND o.docstatus IN (1,2)
			AND o.{identifiers(order_type)[0]}=e.party AND o.currency=e.currency {scope(order_type)}"""


def _protect_split_details(order_type, company, rows):
	"""A bank reference, note or proof is shared by the whole payment, even in a one-order search."""
	if not rows:
		return
	restricted = set(frappe.db.sql(
		f"""SELECT DISTINCT a.parent
		FROM `tabAKI Order Payment Allocation` a
		JOIN `tabAKI Order Payment` e ON e.name=a.parent
		WHERE a.parent IN %(ids)s AND NOT EXISTS ({readable_allocation(order_type)})""",
		{"ids": tuple({row.entry_id for row in rows}), "company": company}, pluck=True,
	))
	for row in rows:
		if row.entry_id in restricted:
			for key in ("owner", "bank_reference", "remarks", "proof_type"):
				row[key] = None
			row["restricted"] = True


def report(order_type, company, view, filters, *, start=0, export=False, template=False):
	check_access(order_type, company, output=export)
	if view not in ("orders", "parties", "entries"):
		protection.reject(_("Invalid order ledger filters."))
	if export and not frappe.permissions.can_export(order_type):
		protection.reject(_("You cannot export these orders."), frappe.PermissionError)
	cte, values, where = _base(order_type, company, filters, view)
	values.update(offset=max(0, cint(start)), size=(EXPORT_LIMIT if export else PAGE_SIZE) + 1)
	if template and export:
		from client_akivision.utils.order_payments import MAX_LINES

		values["size"] = MAX_LINES
	if view == "entries":
		# A multi-order entry exposes only the amounts allocated to visible orders.
		private = ", e.owner, e.bank_reference, e.remarks, e.proof_type" if cashier() else ""
		period = ""
		if "from_date" in values:
			period += " AND e.posting_date >= %(from_date)s"
		if "to_date" in values:
			period += " AND e.posting_date <= %(to_date)s"
		source = f"FROM ledger l INNER JOIN entries e ON l.order_no=e.order_no WHERE {where}{period}"
		query_sql = f"""SELECT e.order_no, l.po_no, l.party, l.party_name, l.currency, e.entry_id, e.entry_kind,
			e.posting_date, e.amount, e.payment_method, e.reversed_by, e.reverses, e.due_date,
			e.order_total, e.previous_total {private}
			{source} ORDER BY e.posting_date DESC, e.recorded_at DESC, e.entry_id, e.order_no"""
		summary_sql = f"""SELECT l.currency,
			SUM(IF(e.active AND e.entry_kind='Opening',e.amount,0)) AS opening,
			SUM(IF(e.active AND e.entry_kind='Payment',e.amount,0)) AS payments,
			SUM(IF(e.active AND e.entry_kind='Refund',e.amount,0)) AS refunds
			{source} GROUP BY l.currency ORDER BY l.currency"""
	else:
		source = f"FROM ledger WHERE {where}"
		summary_sql = f"SELECT currency, {SUMS} {source} GROUP BY currency ORDER BY currency"
		query_sql = (
			f"SELECT party, MAX(party_name) AS party_name, currency, {SUMS} {source} GROUP BY party, currency ORDER BY party, currency"
			if view == "parties" else
			f"SELECT * {source} ORDER BY transaction_date DESC, order_no DESC"
		)
	rows = frappe.db.sql(cte + query_sql + " LIMIT %(size)s OFFSET %(offset)s", values, as_dict=True)
	if view == "entries" and cashier():
		_protect_split_details(order_type, company, rows)
	if export:
		if len(rows) > EXPORT_LIMIT:
			protection.reject(_("Too many rows. Narrow the filters before exporting."))
		return rows
	summary = frappe.db.sql(cte + summary_sql, values, as_dict=True)
	return {"rows": rows[:PAGE_SIZE], "more": len(rows) > PAGE_SIZE, "summary": summary}


@frappe.whitelist(methods=["POST"])
def query(order_type: str, company: str, view: str = "orders", filters: str = "{}", start: int = 0):
	return _reply(report(order_type, company, view, parse_filters(filters), start=start))


@frappe.whitelist(methods=["POST"])
def register(order_type: str, company: str, payload: str, request_id: str):
	from client_akivision.utils import order_payments

	return _reply(order_payments.register(order_type, company, frappe.parse_json(payload), request_id))


@frappe.whitelist(methods=["POST"])
def review(order_type: str, company: str, entry_id: str):
	from client_akivision.utils import order_payments

	check_access(order_type, company, write=True)
	_entry, lines, _orders = order_payments.linked_entry(order_type, company, entry_id)
	return _reply([{"order_no": r.order_no, "amount": r.amount, "currency": r.currency} for r in lines])


@frappe.whitelist(methods=["POST"])
def reverse(order_type: str, company: str, entry_id: str, reason: str, request_id: str):
	from client_akivision.utils import order_payments

	return _reply(order_payments.reverse(order_type, company, entry_id, reason, request_id))


@frappe.whitelist(methods=["POST"])
def openings(order_type: str, company: str, request_id: str = "", confirm: str = ""):
	from client_akivision.utils import order_ledger_files

	return _reply(order_ledger_files.import_openings(order_type, company, request_id, confirm))


@frappe.whitelist(methods=["POST"])
def list_proofs(order_type: str, company: str, entry_id: str, start: int = 0, cursor: str = ""):
	from client_akivision.utils import order_ledger_attachments

	return _reply(order_ledger_attachments.list_proofs(order_type, company, entry_id, start, cursor))


@frappe.whitelist(methods=["POST"])
def upload_proof(order_type: str, company: str, entry_id: str, request_id: str):
	from client_akivision.utils import order_ledger_attachments

	return _reply(order_ledger_attachments.upload_proof(order_type, company, entry_id, request_id))


@frappe.whitelist(methods=["POST"])
def download(
	order_type: str, company: str, kind: str, view: str = "orders", filters: str = "{}",
	entry_id: str = "", attachment_id: str = "",
):
	from client_akivision.utils import order_ledger_files

	order_ledger_files.download(order_type, company, kind, view, parse_filters(filters), entry_id, attachment_id)
