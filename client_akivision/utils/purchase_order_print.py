"""Data and output permissions shared by the AKI purchase order formats."""

import re
from base64 import b64encode
from collections import defaultdict
from io import BytesIO
from math import ceil, fsum
from pathlib import Path
from unicodedata import east_asian_width

import frappe
from frappe import _
from frappe.model import get_permitted_fields
from frappe.utils import cint, flt, formatdate, strip_html

from client_akivision.utils import access_policy, amount_protection, purchase_price_entry

DOCTYPE = "Purchase Order"
FORMAT = "AKI Purchase Order"
TEMPLATE = "templates/print_formats/purchase_order.html"
LOGO = "public/images/aki_vision_logo.png"
DOCUMENT_NUMBER = "AKI-CG-001"
PRINT_CONTEXT = "AKI Purchase Order Print"
DEFAULT_COMPANY_NAME = "阿基视觉科技（东莞）有限公司"
DEFAULT_ENGLISH_NAME = "AKI VISION TECHNOLOGY (Dongguan) co., ltd"
COLUMN_WIDTHS = (4.54, 12.70, 16.32, 6.60, 7.31, 9.16, 11.00, 8.30, 9.87, 14.20)
SHEET_WIDTH_PIXELS = 714
SHEET_FONT_SIZE = 9
MAX_REMARK_LINES = 12
CHINESE_REGION = re.compile(r"[\u3400-\u9fff]{2,}(?:省|市|自治区|自治州|区|县)")
CHINA_NAMES = {"china", "中国", "中华人民共和国"}
TERMS = (
	"1、以上按客户要求分批交货，具体提货时间提前通知，预估第一批交货后每个季度交货100套，两年内提完货。",
	"2、送货时请开立送货单，单上需明确注明我司采购订单号、品名规格、产品编号、数量。包装袋及外箱需注明："
	"订单号、品名、数量、出货日期。若有描述不清的单，我司有权拒收货。",
	"3、产品必需符合2011/65/EU（RoHS2）要求，否则造成的后果由乙方承担。乙方所交物料需符合甲方环境管理物质标准。",
	"4、收到甲方订单后乙方必须于12小时签回，如不签回者，视默认订单要求的交期，且逾期一日当月货款顺延一个月。",
	"5、交货日期乙方须严守，如未能如期交货而延误时又未经甲方同意而推迟，甲方有权取消全部或部分订单。"
	"若因交货延误而造成的损失全部由乙方承担，并逾期一日扣该订单货款1%。",
	"6、我司收货时间：周一至周五8：00-17：30，在规定时间外需事先商定好，以便我司安排人员收货，"
	"否则我司不予收货，如因此产生甲方的费用，则由乙方无条件承担。",
	"7、交货数量和日期如有变更,甲方应于交货前三日内以书面通知乙方更改订单数量或推迟交货，乙方不得有异议。",
	"8、交货品质须保证符合甲方承认的标准，不符合时甲方有权取消全部或部分订单，若因品质问题延误交期则依条约处理，"
	"逾期一日扣该订单货款3%。",
	"9、乙方所交货品于来料检验和生产过程中如有发现不良品，经甲方同意后在指定日期内百分之百补齐良品。"
	"或是在甲方同意的情况下乙方来人分类筛选，在分类筛选期间，给甲方所增加的成本必须由乙方来承担。"
	"若因甲方急需出货，而乙方又不能在甲方规定的时间内处理不良品，甲方自行对材料进行分类筛选，"
	"所产生的费用以每人每小时人民币25元计算，费用从本月货款中扣除。甲方为不良品的退货而产生的一切费用由乙方承担。",
	"10. 开票：对账确认后开票。",
	"11. 付款方式：月结60天，转账。",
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
	for number, row in enumerate(doc.items, start=1):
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
			notes.append(_print_label("Delivery Schedule") + "\n" + "\n".join(schedules[row.name]))
		lines.append([
			number, row.item_code, row.item_name, row.uom, row.qty,
			flt(amount / row.qty, max(row.precision("rate"), 4)) if row.qty else 0,
			amount, f"{flt(rate, 2):g}%", _date(row.schedule_date),
			"\n".join(filter(None, notes)),
		])
	return lines


def _date(value):
	return formatdate(value, "yyyy-MM-dd") if value else ""


def _plain(value):
	from html import unescape

	data = re.sub(r"<(?:br\s*/?|/p|/li|/div)>", "\n", value or "", flags=re.IGNORECASE)
	return unescape(strip_html(data)).strip()


def _print_label(message):
	return _(message, lang="zh", context=PRINT_CONTEXT)


def _print_address(value):
	"""Collapse redundant lines in the order's saved address."""
	address = {}
	last_key = None
	for line in _plain(value).splitlines():
		line = " ".join(line.split())
		key = line.strip(" ，,、。．.").casefold()
		if key:
			address.setdefault(key, line)
			last_key = key

	if last_key in CHINA_NAMES and any(key not in CHINA_NAMES for key in address):
		for country in CHINA_NAMES:
			address.pop(country, None)
	return "\n".join(
		line for key, line in address.items()
		if not (CHINESE_REGION.fullmatch(key) and any(key != other and key in other for other in address))
	)


def _text_width(char):
	return 2 if east_asian_width(char) in ("W", "F") else 1


def _line_capacity(width, font_size):
	return max(1, int((width - 8) / (font_size * 2 / 3)))


def _remark_parts(remark):
	"""Split notes at printable row boundaries while retaining all text."""
	width = round(COLUMN_WIDTHS[-1] * SHEET_WIDTH_PIXELS / 100)
	capacity = _line_capacity(width, SHEET_FONT_SIZE)
	max_width = capacity * MAX_REMARK_LINES
	lines = []
	lines_used = 0
	for line in remark.split("\n"):
		start = 0
		piece_width = 0
		for index, char in enumerate(line):
			char_width = _text_width(char)
			if piece_width + char_width > max_width:
				if lines:
					yield "\n".join(lines)
				yield line[start:index]
				lines = []
				lines_used = 0
				start = index
				piece_width = 0
			piece_width += char_width

		wrapped_lines = max(1, ceil(piece_width / capacity))
		if lines_used + wrapped_lines > MAX_REMARK_LINES:
			yield "\n".join(lines)
			lines = []
			lines_used = 0
		lines.append(line[start:])
		lines_used += wrapped_lines
	if lines:
		yield "\n".join(lines)


def _rows_with_remarks(rows):
	for row in rows:
		if not row[-1]:
			yield row
			continue
		parts = _remark_parts(row[-1])
		yield [*row[:-1], next(parts)]
		for part in parts:
			yield [None, _print_label("Item {0} Remarks (continued)").format(row[0]), *([None] * 7), part]


def get_purchase_order_print_data(name):
	"""Jinja entry point. Reload persisted data, never accept amounts supplied by the template."""
	doc = frappe.get_doc(DOCTYPE, name)
	authorize(doc, "print")
	return _data(doc)


def _data(doc):
	company = frappe.get_cached_doc("Company", doc.company)
	rows = _money_rows(doc)
	precision = doc.precision("grand_total")
	total = flt(doc.grand_total, precision)
	rounding = flt(total - fsum(row[6] for row in rows), precision)
	currency = "RMB" if doc.currency == "CNY" else doc.currency
	return frappe._dict(
		title=_print_label(DOCTYPE),
		status=_print_label({0: "Draft", 2: "Cancelled"}[doc.docstatus]) if doc.docstatus != 1 else "",
		company=(company.get("custom_aki_po_legal_name") or "").strip() or DEFAULT_COMPANY_NAME,
		english_name=(company.get("custom_aki_po_english_name") or "").strip() or DEFAULT_ENGLISH_NAME,
		logo="data:image/png;base64," + b64encode(
			Path(frappe.get_app_path("client_akivision", LOGO)).read_bytes()
		).decode("ascii"),
		department=_print_label("Issuing Department: Purchasing Department"),
		header=[
			(_print_label("Order Date"), _date(doc.transaction_date), _print_label("Purchase Order No."), doc.name),
			(_print_label("Supplier"), doc.supplier_name or doc.supplier, _print_label("Supplier Code"), doc.supplier),
			(_print_label("Contact Address"), _print_address(doc.address_display),
				_print_label("Email Address"), doc.contact_email or ""),
			(_print_label("Contact Person"), _plain(doc.contact_display), _print_label("Phone"), doc.contact_mobile or ""),
		],
		columns=[
			_print_label("No."), _print_label("Product Code"), _print_label("Product Name"), _print_label("UOM"),
			_print_label("Quantity"), _print_label("Tax-inclusive Unit Price ({0})").format(currency),
			_print_label("Amount ({0})").format(currency), _print_label("Tax Rate"),
			_print_label("Arrival Date"), _print_label("Remarks"),
		],
		column_widths=COLUMN_WIDTHS, rows=list(_rows_with_remarks(rows)),
		total=total, total_label=_print_label("Total"), rounding=rounding,
		rounding_label=_print_label("Rounding Adjustment"),
		precision=precision, price_precision=max(4, precision),
		terms_heading=_print_label("Purchase Terms"), terms=TERMS,
		signatures=[_print_label(label) for label in (
			"Supplier Confirmed Delivery Date", "Supplier Signature", "Buyer Delivery Confirmation Signature",
		)],
		approval=[_print_label(label) for label in ("Purchasing Requester", "Reviewed By", "Approved By")],
		document_number=_print_label("Document No. {0}").format(DOCUMENT_NUMBER),
	)


def _sheet_wrapped_line_count(line, capacity):
	"""Estimate where Excel and WPS wrap words and full-width text."""
	lines = 1
	line_width = last_break = 0
	for char in line.rstrip():
		width = _text_width(char)
		is_space = char.isspace()
		break_around = is_space or width == 2
		if break_around:
			last_break = line_width
		if line_width + width > capacity:
			lines += 1
			line_width -= last_break or line_width
			last_break = 0
		if line_width or not is_space:
			line_width += width
		if break_around or char == "-":
			last_break = line_width
	return lines


def _sheet_text_height(value, width, font_size, *, wrap_words=False):
	# Excel cannot autofit merged rows, so estimate the height before writing the cells.
	capacity = _line_capacity(width, font_size)
	text_lines = str(value or "").split("\n")
	if wrap_words:
		lines = sum(_sheet_wrapped_line_count(line, capacity) for line in text_lines)
	else:
		lines = sum(max(1, ceil(sum(map(_text_width, line)) / capacity)) for line in text_lines)
	return min(409, lines * font_size * 1.3 + 2)


def _excel(data):
	import xlsxwriter

	buffer = BytesIO()
	wb = xlsxwriter.Workbook(buffer, {"strings_to_formulas": False, "strings_to_urls": False})
	ws = wb.add_worksheet(data.title)
	ws.set_paper(9)  # A4
	ws.set_portrait()
	ws.set_margins(10 / 25.4, 10 / 25.4, 10 / 25.4, 10 / 25.4)
	ws.set_print_scale(100)
	ws.hide_gridlines(2)

	font_size = SHEET_FONT_SIZE
	terms_size = 8.25
	style = {"font_name": "SimSun", "font_size": font_size, "valign": "vcenter", "text_wrap": True}
	grid = style | {"border": 1}
	plain = wb.add_format(style)
	box = wb.add_format(grid)
	head = wb.add_format(grid | {"align": "center"})
	number_format = grid | {"align": "right"}
	aligned_number = wb.add_format(number_format)
	decimals = "." + "0" * data.precision if data.precision else ""
	cash = wb.add_format(number_format | {"num_format": "#,##0" + decimals})
	unit = wb.add_format(number_format | {"num_format": "#,##0." + "0" * data.price_precision})
	line_formats = (head, box, box, head, aligned_number, unit, cash, aligned_number, head, box)
	title = wb.add_format(style | {"bold": True, "font_size": 15, "align": "center", "top": 1})
	company_name = wb.add_format(style | {"font_size": 13})
	english_name = wb.add_format(style | {"font_name": "Arial"})
	meta = grid | {"border_color": "#bcbcbc", "align": "left", "indent": 1}
	meta_label = wb.add_format(meta | {"bg_color": "#f3f3f3"})
	meta_value = wb.add_format(meta)
	terms_box = style | {"font_size": terms_size, "left": 1, "right": 1}
	terms_start = wb.add_format(terms_box | {"top": 1})
	terms_line = wb.add_format(terms_box)
	terms_end = wb.add_format(terms_box | {"bottom": 1})
	signature = wb.add_format(grid | {"indent": 1})
	document_number = wb.add_format(style | {"align": "right"})

	# Keep a few pixels of tolerance within the 190 mm printable width at 96 dpi.
	widths = [round(width * SHEET_WIDTH_PIXELS / 100) for width in data.column_widths]
	for col, width in enumerate(widths):
		ws.set_column_pixels(col, col, width)

	row_heights = []

	def set_height(height):
		ws.set_row(len(row_heights), height)
		row_heights.append(height)

	ws.merge_range(0, 0, 0, 8, data.company, company_name)
	set_height(22)
	ws.merge_range(1, 0, 1, 8, data.english_name, english_name)
	set_height(15)
	logo = frappe.get_app_path("client_akivision", LOGO)
	ws.insert_image(0, 9, logo, {"x_scale": 0.078, "y_scale": 0.078, "description": "AKI VISION"})
	ws.merge_range(2, 0, 2, 9, f"{data.title}　{data.status}" if data.status else data.title, title)
	set_height(31)
	ws.merge_range(3, 0, 3, 9, data.department, plain)
	set_height(15)
	# One Excel indent level takes three half-width spaces at the sheet's font size.
	header_indent_pixels = 2 * font_size
	left_value_width = sum(widths[2:6]) - header_indent_pixels
	right_value_width = sum(widths[8:10]) - header_indent_pixels
	for index, (left, val, right, other) in enumerate(data.header, start=4):
		ws.merge_range(index, 0, index, 1, left, meta_label)
		ws.merge_range(index, 2, index, 5, val, meta_value)
		ws.merge_range(index, 6, index, 7, right, meta_label)
		ws.merge_range(index, 8, index, 9, other, meta_value)
		set_height(max(
			18, _sheet_text_height(val, left_value_width, font_size, wrap_words=True),
			_sheet_text_height(other, right_value_width, font_size, wrap_words=True),
		))
	set_height(9)
	ws.write_row(9, 0, data.columns, head)
	set_height(23)
	ws.repeat_rows(9)
	ws.freeze_panes(10, 0)
	first_item = len(row_heights)
	for row in data.rows:
		index = len(row_heights)
		for col, (value, fmt) in enumerate(zip(row, line_formats, strict=True)):
			ws.write(index, col, value, fmt)
		wrapped_height = max(_sheet_text_height(row[col], widths[col], font_size) for col in (1, 2, 3, 9))
		set_height(max(20.5, wrapped_height))
	closing_start = len(row_heights)
	ws.write_row(closing_start, 0, [None] * len(widths), box)
	set_height(20.5)
	totals = [(data.total_label, data.total)]
	if data.rounding:
		totals.insert(0, (data.rounding_label, data.rounding))
	for label, amount in totals:
		index = len(row_heights)
		ws.write_row(index, 0, [None] * len(widths), box)
		ws.write(index, 5, label, head)
		ws.write_number(index, 6, amount, cash)
		set_height(17)

	index = len(row_heights)
	ws.merge_range(index, 0, index, 9, data.terms_heading, terms_start)
	set_height(19)
	for number, term in enumerate(data.terms, start=1):
		last = number == len(data.terms)
		index = len(row_heights)
		ws.merge_range(index, 0, index, 9, term, terms_end if last else terms_line)
		set_height(_sheet_text_height(term, sum(widths), terms_size) + (5 if last else 0))

	for gap, height, labels in ((10, 44, data.signatures), (16, 33, data.approval)):
		set_height(gap)
		index = len(row_heights)
		for (left, right), label in zip(((0, 2), (3, 6), (7, 9)), labels, strict=True):
			ws.merge_range(index, left, index, right, label, signature)
		set_height(height)
	set_height(12)
	index = len(row_heights)
	ws.merge_range(index, 0, index, 9, data.document_number, document_number)
	set_height(15)

	# Keep the final block together within the printable height of A4 at 100%.
	print_height = 775
	repeated_height = row_heights[first_item - 1]
	closing_height = sum(row_heights[closing_start:])
	height = sum(row_heights[:first_item])
	page_breaks = []
	for index in range(first_item, closing_start):
		row_height = row_heights[index]
		keep_closing = index == closing_start - 1 and repeated_height + row_height + closing_height <= print_height
		if height + row_height + (closing_height if keep_closing else 0) > print_height:
			page_breaks.append(index)
			height = repeated_height
		height += row_height
	if height + closing_height > print_height:
		page_breaks.append(closing_start)
	ws.set_h_pagebreaks(page_breaks)
	ws.print_area(0, 0, len(row_heights) - 1, 9)
	wb.close()
	return buffer.getvalue()


def _pdf(data):
	from frappe.utils.pdf import get_pdf

	body = frappe.render_template(TEMPLATE, {"purchase": data})
	return get_pdf(
		'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"></head><body>' + body + "</body></html>",
		{"page-size": "A4", "orientation": "Portrait"},
	)


@frappe.whitelist(methods=["POST"])
def download(name: str, kind: str, inline: int = 0):
	from frappe.core.doctype.access_log.access_log import make_access_log

	if kind not in ("pdf", "xlsx"):
		frappe.throw(_("Invalid output format."))
	doc = frappe.get_doc(DOCTYPE, name)
	authorize(doc, "export" if kind == "xlsx" else "print")
	data = _data(doc)
	content = _excel(data) if kind == "xlsx" else _pdf(data)
	make_access_log(doctype=DOCTYPE, document=doc.name, method=FORMAT, file_type=kind)
	response_type = "pdf" if kind == "pdf" and inline else "binary"
	frappe.response.update(filename=f"{doc.name}.{kind}", filecontent=content, type=response_type)
	frappe.flags.aki_authorized_output = True
