"""Data and output permissions shared by the AKI purchase order formats."""

from collections import defaultdict
from base64 import b64encode
from io import BytesIO
from pathlib import Path
import re

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, flt, formatdate, strip_html

from client_akivision.utils import access_policy, amount_protection, purchase_price_entry

DOCTYPE = "Purchase Order"
FORMAT = "AKI Purchase Order"
TEMPLATE = "templates/print_formats/purchase_order.html"
LOGO = "public/images/aki_vision_logo.png"
COLUMNS = (
	"No.", "Item Code", "Item Name", "UOM", "Quantity", "Tax-inclusive Unit Price",
	"Tax-inclusive Amount", "Tax Rate", "Required By", "Remarks",
)
TERMS = (
	"Identify the purchase order, item code and quantity on the delivery note and packaging.",
	"Confirm the delivery schedule with the purchasing department and report any changes promptly.",
	"Goods must meet the specifications and inspection requirements stated in this order.",
	"Arrange return or replacement of rejected goods with the purchasing department.",
	"Invoice after reconciliation and follow the payment terms stated on this order.",
)
REVIEW_ACTIONS = {
	"review", "audit", "verify", "approve review", "review passed",
	"审核", "核价", "审核通过", "核价通过", "核价确认",
}
RETURN_ACTIONS = (
	"reject", "return", "send back", "reopen", "withdraw", "decline",
	"退回", "驳回", "撤回", "拒绝", "不通过",
)


def ensure_schema():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	create_custom_fields({"Company": [
		dict(fieldname="custom_aki_po_legal_name", label="Purchase Print Company Name", fieldtype="Data",
			insert_after="company_logo", no_copy=1),
		dict(fieldname="custom_aki_po_english_name", label="Purchase Print English Name", fieldtype="Data",
			insert_after="custom_aki_po_legal_name", no_copy=1),
	]}, update=True)
	if not frappe.db.exists("Print Format", FORMAT):
		frappe.get_doc({
			"doctype": "Print Format", "name": FORMAT, "doc_type": DOCTYPE, "module": "Client Akivision",
			"standard": "No", "custom_format": 1, "print_format_type": "Jinja",
			"html": '{% include "' + TEMPLATE + '" %}',
		}).insert()
	current = frappe.get_meta(DOCTYPE).default_print_format
	if current in (None, "", "Standard", "Purchase Order Standard", "Purchase Order with Item Image"):
		make_property_setter(DOCTYPE, None, "default_print_format", FORMAT, "Data", for_doctype=True)


def _can_export(doc):
	return bool(doc.company in purchase_price_entry.companies(DOCTYPE)
		or frappe.permissions.can_export(DOCTYPE, is_owner=doc.owner == frappe.session.user))


def onload(doc, method=None):
	if doc.is_new() or not (doc.has_permission("print") and access_policy.can_view_purchase_prices()
			and amount_protection.allowed(doc.company, "purchase", output=True)):
		return
	if not frappe.db.exists("Print Format", {"name": FORMAT, "disabled": 0}):
		return
	if doc.docstatus in (0, 2):
		setting = "allow_print_for_draft" if doc.docstatus == 0 else "allow_print_for_cancelled"
		if not cint(frappe.db.get_single_value("Print Settings", setting)):
			return
	doc.set_onload("aki_purchase_order_output", {"xlsx": _can_export(doc)})


def authorize(doc, action):
	# The named Excel output authorizes one readable order for the purchasing job.
	# Generic exports and other DocTypes retain their existing grants.
	doc.check_permission("read")
	doc.check_permission("print")
	if not access_policy.can_view_purchase_prices():
		frappe.throw(_("Purchase price access is required."), frappe.PermissionError)
	if action == "export" and not _can_export(doc):
		frappe.throw(_("Purchase order Excel output is not permitted."), frappe.PermissionError)
	if amount_protection.enabled():
		amount_protection.require(doc.company, "purchase", output=True)

	fields = get_permitted_fields(DOCTYPE)
	line_fields = get_permitted_fields("Purchase Order Item", parenttype=DOCTYPE)
	items_level = doc.meta.get_field("items").permlevel
	if (items_level and items_level not in doc.get_permlevel_access("read")) or not {
		"currency", "grand_total", "net_total", "total_taxes_and_charges",
	} <= set(fields) or not {
		"qty", "net_amount", "rate", "amount",
	} <= set(line_fields):
		frappe.throw(_("The sheet requires additional field permissions."), frappe.PermissionError)
	if doc.docstatus in (0, 2):
		setting = "allow_print_for_draft" if doc.docstatus == 0 else "allow_print_for_cancelled"
		if not cint(frappe.db.get_single_value("Print Settings", setting)):
			frappe.throw(_("This purchase order status cannot be printed."), frappe.PermissionError)


def _money_rows(doc):
	"""Use ERPNext's persisted tax breakdown, including inclusive price and discounts."""
	taxes = {tax.name: tax for tax in doc.taxes if tax.category != "Valuation"}
	by_row = defaultdict(float)
	rates = defaultdict(list)
	conversion_rate = flt(doc.conversion_rate) or 1

	def add_tax(item_row, tax, amount, rate):
		by_row[item_row] += flt(amount) / conversion_rate
		nominal = flt(rate) if tax.charge_type == "On Net Total" and tax.add_deduct_tax != "Deduct" else None
		rates[item_row].append(nominal)

	for detail in doc.get("item_wise_tax_details") or []:
		if tax := taxes.get(detail.tax_row):
			add_tax(detail.item_row, tax, detail.amount, detail.rate)

	# Historical orders may lack the line tax table. Use their native totals
	# recalculated on an in-memory clone, with the saved tax and discount inputs.
	if taxes and not by_row and flt(doc.total_taxes_and_charges):
		from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals

		calculated = frappe.get_doc(doc.as_dict())
		calculate_taxes_and_totals(calculated)
		for part in calculated.get("_item_wise_tax_details") or []:
			if tax := taxes.get(part.tax.name):
				add_tax(part.item.name, tax, part.amount, part.rate)
		if not by_row:
			frappe.throw(_("The purchase order tax breakdown could not be calculated. Review the order totals."))

	precision = doc.precision("grand_total")
	lines = []
	schedules = defaultdict(list)
	for part in sorted(doc.get("custom_delivery_plans") or [], key=lambda r: (str(r.planned_date), cint(r.sequence), r.idx)):
		if part.purchase_order_item and part.planned_date and part.planned_qty:
			schedules[part.purchase_order_item].append(f"{_date(part.planned_date)} · {flt(part.planned_qty):g}")
	for row in doc.items:
		tax = flt(by_row.get(row.name, 0), precision)
		amount = flt(row.net_amount + tax, precision)
		# A single percentage stays nominal through rounding. Mixed charges show the effective rate.
		components = rates.get(row.name, ())
		if len(components) == 1 and components[0] is not None:
			rate = components[0]
		else:
			rate = tax * 100 / row.net_amount if row.net_amount else 0
		notes = [_plain(row.get("custom_excel_item_remarks"))]
		if schedules[row.name]:
			notes.append(_("Delivery Schedule") + "\n" + "\n".join(schedules[row.name]))
		lines.append([
			row.idx, row.item_code, row.item_name, _(row.uom), row.qty,
			flt(amount / row.qty, max(row.precision("rate"), 4)) if row.qty else 0,
			amount, f"{flt(rate, 2):g}%", _date(row.schedule_date),
			"\n".join(filter(None, notes)),
		])
	return lines, flt(doc.grand_total - sum(row[6] for row in lines), precision)


def _date(value):
	return formatdate(value, "yyyy-MM-dd") if value else ""


def _plain(value):
	from html import unescape

	data = re.sub(r"<(?:br\s*/?|/p|/li|/div)>", "\n", value or "", flags=re.IGNORECASE)
	return unescape(strip_html(data)).strip()


def _approval_names(doc):
	"""Use recorded workflow transitions on the current approval path."""
	from frappe.model.workflow import get_workflow_name

	workflow_name = get_workflow_name(DOCTYPE) if doc.docstatus == 1 else None
	if not workflow_name:
		return "", ""
	workflow = frappe.get_cached_doc("Workflow", workflow_name)
	field = workflow.workflow_state_field
	current = doc.get(field)
	if not current:
		return "", ""

	statuses = {row.state: cint(row.doc_status) for row in workflow.states}
	transitions = defaultdict(set)
	for row in workflow.transitions:
		action = " ".join((row.action or "").casefold().split())
		if any(word in action for word in RETURN_ACTIONS):
			kind = "return"
		elif statuses.get(row.state) == 0 and statuses.get(row.next_state) == 1:
			kind = "approval"
		elif action in REVIEW_ACTIONS:
			kind = "review"
		else:
			kind = "other"
		transitions[row.state, row.next_state].add(kind)

	actors = {}
	versions = frappe.get_all("Version", {"ref_doctype": DOCTYPE, "docname": doc.name},
		["data", "owner"], order_by="creation desc, name desc")
	for version in versions:
		try:
			data = frappe.parse_json(version.data) or {}
		except (TypeError, ValueError):
			break
		change = next((row for row in data.get("changed", []) if len(row) == 3 and row[0] == field), None)
		if not change:
			continue
		_, previous, next_state = change
		kinds = transitions.get((previous, next_state), ())
		if next_state != current or len(kinds) != 1 or "return" in kinds:
			break
		kind = next(iter(kinds))
		if kind in ("review", "approval") and version.owner:
			actors.setdefault(kind, version.owner)
			if len(actors) == 2:
				break
		current = previous
	return tuple((frappe.get_cached_value("User", actors[key], "full_name") or "") if key in actors else ""
		for key in ("review", "approval"))


def get_purchase_order_print_data(name):
	"""Jinja entry point. Reload persisted data, never accept amounts supplied by the template."""
	doc = frappe.get_doc(DOCTYPE, name)
	authorize(doc, "print")
	return _data(doc)


def _data(doc):
	company = frappe.get_cached_doc("Company", doc.company)
	rows, rounding = _money_rows(doc)
	reviewed, approved = _approval_names(doc)
	buyer = doc.get("custom_procurement_specialist")
	payment = []
	for row in doc.get("payment_schedule") or []:
		label = row.get("payment_term") or _plain(row.get("description"))
		due = _date(row.get("due_date"))
		if label or due:
			payment.append(" · ".join(part for part in (label, due) if part))
	return frappe._dict(
		title=_(DOCTYPE), status=_({0: "Draft", 2: "Cancelled"}[doc.docstatus]) if doc.docstatus != 1 else "",
		company=company.get("custom_aki_po_legal_name") or company.company_name,
		english_name=company.get("custom_aki_po_english_name") or "",
		logo="data:image/png;base64," + b64encode(Path(frappe.get_app_path("client_akivision", LOGO)).read_bytes()).decode("ascii"),
		dept=_("Purchasing Department"), currency=doc.currency, precision=doc.precision("grand_total"),
		header=[
			(_("Order Date"), _date(doc.transaction_date), _("Purchase Order No."), doc.name),
			(_("Supplier"), doc.supplier_name or doc.supplier, _("Supplier Code"), doc.supplier),
			(_("Contact Address"), _plain(doc.address_display), _("Email"), doc.contact_email or ""),
			(_("Contact Person"), _plain(doc.contact_display), _("Phone"), doc.contact_mobile or ""),
		],
		columns=[_(label) for label in COLUMNS],
		rows=rows, net=doc.net_total, taxes=doc.total_taxes_and_charges, rounding=rounding, total=doc.grand_total,
		terms=[_(line) for line in TERMS], additional=_plain(doc.get("terms")), payment="\n".join(payment),
		signatures=[_("Supplier Confirmed Delivery Date"), _("Supplier Signature"), _("Buyer Signature")],
		approval=[
			(_("Purchasing Requester"), (frappe.get_cached_value("Employee", buyer, "employee_name") if buyer else
				frappe.get_cached_value("User", doc.owner, "full_name")) or ""),
			(_("Reviewed By"), reviewed), (_("Approved By"), approved),
		],
	)


def _excel(data):
	import xlsxwriter

	buffer = BytesIO()
	wb = xlsxwriter.Workbook(buffer, {"strings_to_formulas": False, "strings_to_urls": False})
	ws = wb.add_worksheet(_("Purchase Order"))
	ws.set_paper(9)  # A4
	ws.set_portrait()
	ws.set_margins(0.25, 0.25, 0.4, 0.4)
	ws.fit_to_pages(1, 0)
	ws.set_footer("&LAKI-CG-001&R&P / &N")
	ws.hide_gridlines(2)
	title = wb.add_format({"bold": True, "font_size": 16, "valign": "vcenter"})
	box = wb.add_format({"border": 1, "text_wrap": True, "valign": "vcenter"})
	head = wb.add_format({"border": 1, "bold": True, "text_wrap": True, "align": "center", "valign": "vcenter", "bg_color": "#E9EEF4"})
	cash = wb.add_format({"border": 1, "num_format": "#,##0" + ("." + "0" * data.precision if data.precision else ""), "valign": "vcenter"})
	unit = wb.add_format({"border": 1, "num_format": "#,##0.00####", "valign": "vcenter"})
	for i, width in enumerate((5, 16, 25, 8, 8, 13, 13, 9, 13, 21)):
		ws.set_column(i, i, width)

	ws.merge_range(0, 0, 0, 6, data.company, title)
	ws.merge_range(1, 0, 1, 6, data.english_name)
	logo = frappe.get_app_path("client_akivision", LOGO)
	if Path(logo).is_file():
		ws.insert_image(0, 8, logo, {"x_scale": 0.075, "y_scale": 0.075, "description": "AKI Vision"})
	ws.merge_range(2, 0, 2, 9, f"{data.title}   {data.status}", title)
	ws.merge_range(3, 0, 3, 9, data.dept)
	for index, (left, val, right, other) in enumerate(data.header, start=4):
		ws.merge_range(index, 0, index, 1, left, head)
		ws.merge_range(index, 2, index, 5, val, box)
		ws.merge_range(index, 6, index, 7, right, head)
		ws.merge_range(index, 8, index, 9, other, box)
		ws.set_row(index, max(22, 16 * (1 + (len(val) // 35) + val.count("\n"))))
	ws.write_row(9, 0, data.columns, head)
	ws.set_row(9, 31)
	ws.repeat_rows(9)
	ws.freeze_panes(10, 0)
	index = 10
	for values in data.rows:
		height = max(24, 15 * (1 + max(len(str(values[2])) // 14, len(str(values[9])) // 11)))
		ws.set_row(index, min(height, 180))
		for col, value in enumerate(values):
			ws.write(index, col, value, unit if col == 5 else cash if col == 6 else box)
		index += 1
	for label, value in [(_("Net Total"), data.net), (_("Taxes and Charges"), data.taxes),
			*([(_("Rounding Adjustment"), data.rounding)] if data.rounding else []), (_("Grand Total"), data.total)]:
		ws.merge_range(index, 0, index, 6, f"{label} ({data.currency})", head)
		ws.merge_range(index, 7, index, 9, value, cash)
		index += 1

	ws.merge_range(index, 0, index, 9, _("Purchase Terms"), head)
	for term in [*data.terms, data.additional, data.payment]:
		for line in filter(None, term.splitlines()):
			index += 1
			ws.merge_range(index, 0, index, 9, line, box)
			ws.set_row(index, min(180, max(22, 16 * (1 + len(line) // 65))))
	for content in (data.signatures, [f"{label}  {value}" for label, value in data.approval]):
		index += 1
		for (left, right), value in zip(((0, 3), (4, 6), (7, 9)), content, strict=True):
			ws.merge_range(index, left, index, right, value, box)
		ws.set_row(index, 32)
	wb.close()
	return buffer.getvalue()


@frappe.whitelist(methods=["POST"])
def download(name: str, kind: str, inline: int = 0):
	from frappe.core.doctype.access_log.access_log import make_access_log
	from frappe.utils.pdf import get_pdf

	if kind not in ("pdf", "xlsx"):
		frappe.throw(_("Invalid output format."))
	doc = frappe.get_doc(DOCTYPE, name)
	authorize(doc, "export" if kind == "xlsx" else "print")
	data = _data(doc)
	if kind == "xlsx":
		content = _excel(data)
	else:
		body = frappe.render_template(TEMPLATE, {"purchase": data})
		content = get_pdf('<!doctype html><html><head><meta charset="utf-8"></head><body>' + body + '</body></html>',
			{"page-size": "A4", "orientation": "Portrait"})
	make_access_log(doctype=DOCTYPE, document=doc.name, method=FORMAT, file_type=kind)
	response_type = "pdf" if kind == "pdf" and inline else "binary"
	frappe.response.update(filename=f"{doc.name}.{kind}", filecontent=content, type=response_type)
	frappe.flags.aki_authorized_output = True
