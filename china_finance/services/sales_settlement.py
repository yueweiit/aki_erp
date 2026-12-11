from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt, getdate, now_datetime, today

from china_finance.services.delivery_settlement_amounts import delivery_settlement_amounts, prorated_amount


MODE_DIRECT = "直接确认应收"
MODE_SETTLEMENT = "对账结算后确认应收"
CONFIRM_EXTERNAL = "外部客户确认"
CONFIRM_INTERNAL = "内部复核"
SOURCE_AUTOMATIC = "Automatic"
SOURCE_MANUAL = "Manual"
OVERRIDE_FIELDS = (
	"custom_china_settlement_override_reason",
	"custom_china_settlement_override_by",
	"custom_china_settlement_override_on",
)
STATUS_DRAFT = "草稿"
STATUS_PENDING_CUSTOMER = "待客户确认"
STATUS_PENDING_INTERNAL = "待内部复核"
STATUS_INVOICED = "已生成应收"
STATUS_CANCELLED = "已取消"

PREPARER_ROLES = ("Sales User", "Accounts User", "Accounts Manager", "China Finance Manager", "System Manager")
MANAGER_ROLES = ("Accounts Manager", "China Finance Manager", "System Manager")


def _has_any_role(roles):
	return bool(set(frappe.get_roles()) & set(roles))


def _require_roles(roles):
	if not _has_any_role(roles):
		frappe.throw(_("无权执行销售结算操作"), frappe.PermissionError)


def _precision(company):
	return frappe.get_precision("Sales Invoice Item", "qty") or 3, frappe.get_precision("Sales Invoice Item", "rate") or 2


def _amount_tolerance(company):
	return flt(frappe.db.get_value("China Finance Settings", company, "reconciliation_tolerance") or 0.01)


def _settings_mode(company, transaction_date):
	settings = frappe.db.get_value(
		"China Finance Settings", company,
		["sales_settlement_mode", "sales_settlement_activation_date"], as_dict=True,
	)
	if not settings:
		return MODE_DIRECT, None, CONFIRM_EXTERNAL
	if not settings.sales_settlement_activation_date or getdate(transaction_date) < getdate(settings.sales_settlement_activation_date):
		return MODE_DIRECT, None, CONFIRM_EXTERNAL
	return settings.sales_settlement_mode or MODE_DIRECT, None, CONFIRM_EXTERNAL


def resolve_sales_settlement_mode(company, customer, transaction_date, override_mode=None):
	"""Resolve only from persisted configuration; callers store the result on the Sales Order."""
	mode, rule, confirmation_method = _settings_mode(company, transaction_date)
	rules = frappe.get_all(
		"China Sales Settlement Rule",
		filters={"company": company, "customer": customer, "enabled": 1, "effective_from": ["<=", transaction_date]},
		fields=["name", "settlement_mode", "confirmation_method", "effective_from", "effective_to"],
		order_by="effective_from desc, modified desc",
	)
	for candidate in rules:
		if not candidate.effective_to or getdate(candidate.effective_to) >= getdate(transaction_date):
			mode, rule, confirmation_method = candidate.settlement_mode, candidate.name, candidate.confirmation_method
			break
	if override_mode:
		mode, rule = override_mode, None
	return {"mode": mode, "rule": rule, "confirmation_method": confirmation_method}


def apply_sales_order_settlement_mode(doc, method=None):
	if doc.doctype != "Sales Order" or not doc.company or not doc.customer:
		return
	previous = doc.get_doc_before_save()
	if previous and previous.docstatus != 0:
		return

	mode = doc.get("custom_china_settlement_mode")
	same_mode = previous and mode == previous.get("custom_china_settlement_mode")
	previous_override = bool(same_mode and previous.get("custom_china_settlement_override"))
	source = previous.get("custom_china_settlement_mode_source") if same_mode else SOURCE_MANUAL
	if same_mode and not source:
		# A legacy direct value with no audit record may be the old field default.
		manual = previous_override or (mode == MODE_SETTLEMENT and not previous.get("custom_china_settlement_rule"))
		source = SOURCE_MANUAL if manual else SOURCE_AUTOMATIC

	doc.custom_china_settlement_override = int(bool(mode and previous_override))
	for field in OVERRIDE_FIELDS:
		doc.set(field, previous.get(field) if doc.custom_china_settlement_override else None)

	if mode and (source == SOURCE_MANUAL or previous_override):
		doc.custom_china_settlement_mode_source = SOURCE_MANUAL
		doc.custom_china_settlement_rule = None
		doc.custom_china_settlement_confirmation_method = (
			previous.get("custom_china_settlement_confirmation_method") if same_mode else None
		) or CONFIRM_EXTERNAL
		return

	resolved = resolve_sales_settlement_mode(
		doc.company,
		doc.customer,
		doc.get("transaction_date") or today(),
	)
	doc.custom_china_settlement_mode = resolved["mode"]
	doc.custom_china_settlement_rule = resolved["rule"]
	doc.custom_china_settlement_confirmation_method = resolved["confirmation_method"]
	doc.custom_china_settlement_mode_source = SOURCE_AUTOMATIC


@frappe.whitelist()
def set_sales_order_settlement_override(sales_order, settlement_mode, reason):
	_require_roles(MANAGER_ROLES)
	if settlement_mode not in (MODE_DIRECT, MODE_SETTLEMENT):
		frappe.throw(_("无效的销售结算模式"))
	if not (reason or "").strip():
		frappe.throw(_("修改订单结算模式必须填写原因"))
	doc = frappe.get_doc("Sales Order", sales_order, for_update=True)
	doc.check_permission("read")
	if doc.docstatus != 0:
		frappe.throw(_("仅草稿销售订单可覆盖结算模式"))
	if frappe.db.exists("Delivery Note Item", {"against_sales_order": sales_order, "docstatus": 1}):
		frappe.throw(_("销售订单已有已提交出库，不能修改结算模式"))
	doc.db_set({
		"custom_china_settlement_mode": settlement_mode,
		"custom_china_settlement_mode_source": SOURCE_MANUAL,
		"custom_china_settlement_rule": None,
		"custom_china_settlement_override": 1,
		"custom_china_settlement_override_reason": reason.strip(),
		"custom_china_settlement_override_by": frappe.session.user,
		"custom_china_settlement_override_on": now_datetime(),
	})
	return {"name": doc.name, "mode": settlement_mode}


def validate_delivery_note_settlement_mode(doc, method=None):
	if not doc.customer or doc.is_return:
		return
	modes = set()
	confirmation_methods = set()
	for item in doc.items:
		if not item.against_sales_order:
			continue
		values = frappe.db.get_value(
			"Sales Order", item.against_sales_order,
			["custom_china_settlement_mode", "custom_china_settlement_confirmation_method"], as_dict=True,
		)
		if values:
			modes.add(values.custom_china_settlement_mode or MODE_DIRECT)
			confirmation_methods.add(values.custom_china_settlement_confirmation_method or CONFIRM_EXTERNAL)
	if len(modes) > 1:
		frappe.throw(_("一个销售出库单不能混合直接确认应收和对账结算后确认应收的订单"))
	doc.custom_china_settlement_mode = modes.pop() if modes else MODE_DIRECT
	doc.custom_china_settlement_confirmation_method = confirmation_methods.pop() if confirmation_methods else CONFIRM_EXTERNAL


def _active_settled_quantity(delivery_note_item, exclude_settlement=None):
	conditions = "ssi.delivery_note_item=%s AND ss.docstatus=1 AND ss.status=%s"
	values = [delivery_note_item, STATUS_INVOICED]
	if exclude_settlement:
		conditions += " AND ss.name!=%s"
		values.append(exclude_settlement)
	return flt(frappe.db.sql(
		f"""SELECT COALESCE(SUM(ssi.settlement_qty), 0)
		FROM `tabChina Sales Settlement Item` ssi
		INNER JOIN `tabChina Sales Settlement` ss ON ss.name=ssi.parent
		WHERE {conditions}""", values,
	)[0][0])


def _delivery_item_snapshot(delivery_note_item, delivery_amounts=None):
	item = frappe.db.get_value(
		"Delivery Note Item", delivery_note_item,
		["name", "parent", "against_sales_order", "item_code", "item_name", "uom", "qty", "rate", "amount", "returned_qty"],
		as_dict=True,
	)
	if not item:
		frappe.throw(_("销售出库明细不存在：{0}").format(delivery_note_item))
	delivery_doc = frappe.get_doc("Delivery Note", item.parent)
	delivery_doc.check_permission("read")
	delivery = frappe.db.get_value(
		"Delivery Note", item.parent,
		["company", "customer", "currency", "posting_date", "docstatus", "is_return", "taxes_and_charges", "tax_category"], as_dict=True,
	)
	if not delivery or delivery.docstatus != 1 or delivery.is_return:
		frappe.throw(_("仅可结算已提交且非退货的销售出库单"))
	if delivery.company != delivery_doc.company:
		frappe.throw(_("销售出库公司不一致"))
	item.update(delivery)
	if delivery_amounts is None:
		delivery_amounts = {}
	if item.parent not in delivery_amounts:
		delivery_amounts[item.parent] = delivery_settlement_amounts(delivery_doc)
	item.posted_amounts = delivery_amounts[item.parent][item.name]
	item.amount_precision = delivery_doc.precision("grand_total")
	item.already_settled_qty = _active_settled_quantity(item.name)
	item.remaining_qty = max(0, flt(item.qty) - flt(item.returned_qty) - item.already_settled_qty)
	return item


def _amounts_for_qty(snapshot, qty):
	source = snapshot.posted_amounts
	precision = snapshot.amount_precision
	allocation = (flt(snapshot.qty), snapshot.already_settled_qty, qty, precision)
	net_amount = prorated_amount(source.net_amount, *allocation)
	taxes = {idx: prorated_amount(amount, *allocation) for idx, amount in source.taxes.items()}
	tax_amount = flt(sum(taxes.values()), precision)
	discount = prorated_amount(source.discount_amount, *allocation)
	return frappe._dict(
		net_amount=net_amount,
		tax_amount=tax_amount,
		taxes=taxes,
		discount_amount=discount,
		settlement_amount=flt(net_amount + tax_amount - discount, precision),
	)


def _load_settlement_item(snapshot, settlement_qty=None):
	qty = flt(settlement_qty if settlement_qty is not None else snapshot.remaining_qty)
	amounts = _amounts_for_qty(snapshot, qty)
	return {
		"delivery_note": snapshot.parent,
		"delivery_note_item": snapshot.name,
		"sales_order": snapshot.against_sales_order,
		"item_code": snapshot.item_code,
		"item_name": snapshot.item_name,
		"uom": snapshot.uom,
		"delivery_date": snapshot.posting_date,
		"delivered_qty": snapshot.qty,
		"already_settled_qty": snapshot.already_settled_qty,
		"remaining_qty": snapshot.remaining_qty,
		"settlement_qty": qty,
		"original_rate": snapshot.rate,
		"settlement_rate": amounts.net_amount / qty if qty else 0,
		"discount_amount": amounts.discount_amount,
		"net_amount": amounts.net_amount,
		"tax_amount": amounts.tax_amount,
		"tax_rate": (100 * amounts.tax_amount / amounts.net_amount) if amounts.net_amount else 0,
		"settlement_amount": amounts.settlement_amount,
	}


@frappe.whitelist()
def get_settleable_delivery_items(delivery_notes):
	_require_roles(PREPARER_ROLES)
	names = frappe.parse_json(delivery_notes) if isinstance(delivery_notes, str) else delivery_notes
	result = []
	delivery_amounts = {}
	for name in names or []:
		for item in frappe.get_all("Delivery Note Item", {"parent": name}, pluck="name"):
			snapshot = _delivery_item_snapshot(item, delivery_amounts)
			mode = frappe.db.get_value("Delivery Note", name, "custom_china_settlement_mode")
			if mode == MODE_SETTLEMENT and snapshot.remaining_qty > 0:
				result.append(_load_settlement_item(snapshot))
	return result


@frappe.whitelist()
def get_customer_settleable_items(company, customer):
	"""Return delivered, unbilled rows available for a new customer settlement."""
	_require_roles(PREPARER_ROLES)
	if not company or not customer:
		return {"items": []}
	frappe.has_permission("Customer", "read", customer, throw=True)
	delivery_notes = frappe.get_all(
		"Delivery Note",
		filters={
			"company": company,
			"customer": customer,
			"docstatus": 1,
			"is_return": 0,
			"custom_china_settlement_mode": MODE_SETTLEMENT,
		},
		pluck="name",
		order_by="posting_date asc, name asc",
	)
	items = get_settleable_delivery_items(delivery_notes)
	if not items:
		return {"items": []}
	first = frappe.db.get_value(
		"Delivery Note", items[0]["delivery_note"],
		["currency", "custom_china_settlement_confirmation_method"], as_dict=True,
	)
	return {
		"customer_name": frappe.db.get_value("Customer", customer, "customer_name"),
		"currency": first.currency,
		"confirmation_method": first.custom_china_settlement_confirmation_method or CONFIRM_EXTERNAL,
		"items": items,
	}


def _confirmed_reconciliation(name):
	statement = frappe.get_doc("China Reconciliation Statement", name)
	statement.check_permission("read")
	if statement.docstatus != 1 or statement.status != "Confirmed":
		frappe.throw(_("仅可从已确认的客户对账单创建销售结算单"))
	if statement.statement_type != "Customer" or statement.statement_basis != "Delivery":
		frappe.throw(_("销售结算仅支持送货口径的客户对账单"))
	return statement


def _settled_qty_for_reconciliation_line(line_name, exclude_settlement=None):
	conditions = "ssi.reconciliation_line=%s AND ss.docstatus=1 AND ss.status=%s"
	values = [line_name, STATUS_INVOICED]
	if exclude_settlement:
		conditions += " AND ss.name!=%s"
		values.append(exclude_settlement)
	return flt(frappe.db.sql(
		f"""SELECT COALESCE(SUM(ssi.settlement_qty), 0)
		FROM `tabChina Sales Settlement Item` ssi
		INNER JOIN `tabChina Sales Settlement` ss ON ss.name=ssi.parent
		WHERE {conditions}""", values,
	)[0][0])


def _reconciliation_item(statement, line, exclude_settlement=None, snapshot=None):
	if line.voucher_type != "Delivery Note" or not line.source_detail_name:
		frappe.throw(_("对账明细 {0} 缺少有效的销售出库明细").format(line.idx))
	snapshot = snapshot or _delivery_item_snapshot(line.source_detail_name)
	if snapshot.parent != line.voucher_no:
		frappe.throw(_("对账明细 {0} 与销售出库明细不一致").format(line.idx))
	if snapshot.company != statement.company or snapshot.customer != statement.party or snapshot.currency != statement.currency:
		frappe.throw(_("对账明细 {0} 与对账单公司、客户或币种不一致").format(line.idx))
	if frappe.db.get_value("Delivery Note", snapshot.parent, "custom_china_settlement_mode") != MODE_SETTLEMENT:
		frappe.throw(_("销售出库单 {0} 未启用对账结算模式").format(snapshot.parent))
	precision = snapshot.amount_precision
	if (
		flt(line.qty) != flt(snapshot.qty)
		or flt(line.amount, precision) != snapshot.posted_amounts.amount
		or flt(line.balance, precision) != snapshot.posted_amounts.amount
	):
		frappe.throw(_("Confirmed reconciliation line {0} differs from the posted delivery amount. Reconcile the delivery again before settlement.").format(line.idx))
	confirmed_qty = flt(line.qty)
	already_settled = _settled_qty_for_reconciliation_line(line.name, exclude_settlement)
	remaining_qty = max(0, min(confirmed_qty - already_settled, snapshot.remaining_qty))
	item = _load_settlement_item(snapshot, remaining_qty)
	item.update({
		"reconciliation_line": line.name,
		"already_settled_qty": already_settled,
		"remaining_qty": remaining_qty,
	})
	return item


@frappe.whitelist()
def get_reconciliation_settleable_items(reconciliation_statement):
	_require_roles(PREPARER_ROLES)
	statement = _confirmed_reconciliation(reconciliation_statement)
	items = []
	delivery_amounts = {}
	for line in statement.lines:
		snapshot = _delivery_item_snapshot(line.source_detail_name, delivery_amounts) if line.source_detail_name else None
		item = _reconciliation_item(statement, line, snapshot=snapshot)
		if item["remaining_qty"] > 0:
			items.append(item)
	return {
		"company": statement.company, "customer": statement.party, "currency": statement.currency,
		"customer_name": frappe.db.get_value("Customer", statement.party, "customer_name"),
		"confirmation_method": CONFIRM_INTERNAL, "items": items,
	}


@frappe.whitelist()
def create_settlement_from_reconciliation(reconciliation_statement, posting_date=None):
	_require_roles(PREPARER_ROLES)
	data = get_reconciliation_settleable_items(reconciliation_statement)
	if not data["items"]:
		frappe.throw(_("该对账单没有剩余可结算明细"))
	return _insert_settlement(reconciliation_statement, data, posting_date=posting_date)


def _insert_settlement(reconciliation_statement, data, *, posting_date=None, automatic=False):
	doc = frappe.get_doc({
		"doctype": "China Sales Settlement", "company": data["company"], "customer": data["customer"],
		"customer_name": data["customer_name"], "currency": data["currency"],
		"reconciliation_statement": reconciliation_statement, "posting_date": posting_date or today(),
		"auto_reconciliation_statement": reconciliation_statement if automatic else None,
		"status": STATUS_DRAFT, "confirmation_method": CONFIRM_INTERNAL,
		"internal_confirmation_reason": _("依据已确认客户对账单 {0}").format(reconciliation_statement),
		"items": data["items"],
	})
	doc.insert()
	return {"name": doc.name}


def ensure_initial_settlement_from_reconciliation(reconciliation_statement):
	"""Create only the first automatic draft; manual partial settlements remain unrestricted."""
	frappe.db.sql(
		"SELECT name FROM `tabChina Reconciliation Statement` WHERE name=%s FOR UPDATE",
		reconciliation_statement,
	)
	existing = frappe.db.get_value(
		"China Sales Settlement", {"auto_reconciliation_statement": reconciliation_statement}, "name"
	)
	if existing:
		return {"name": existing}
	data = get_reconciliation_settleable_items(reconciliation_statement)
	if not data["items"]:
		return {"name": None}
	return _insert_settlement(reconciliation_statement, data, automatic=True)


def _validate_header(doc):
	if not doc.reconciliation_statement:
		frappe.throw(_("请先确认客户送货对账单，再创建销售结算单"))
	if not doc.company or not doc.customer or not doc.currency:
		frappe.throw(_("销售结算单必须填写公司、客户和币种"))
	if not doc.items:
		frappe.throw(_("销售结算单至少需要一条结算明细"))
	if doc.status in (STATUS_INVOICED, STATUS_CANCELLED) and not doc.flags.ignore_settlement_state:
		frappe.throw(_("已完成或已取消的销售结算单不可修改"))


def validate_sales_settlement(doc):
	_validate_header(doc)
	statement = _confirmed_reconciliation(doc.reconciliation_statement)
	if (doc.company, doc.customer, doc.currency) != (statement.company, statement.party, statement.currency):
		frappe.throw(_("销售结算单与关联对账单的公司、客户或币种不一致"))
	lines = {line.name: line for line in statement.lines}
	if len({row.reconciliation_line for row in doc.items}) != len(doc.items):
		frappe.throw(_("同一对账明细不能在一张结算单中重复"))
	# Derive the display status from the confirmation method while the document is a draft.
	if doc.docstatus == 0:
		doc.status = STATUS_PENDING_CUSTOMER if doc.confirmation_method == CONFIRM_EXTERNAL else STATUS_PENDING_INTERNAL
	qty_precision, _ = _precision(doc.company)
	dates = []
	adjustment_count = 0
	delivery_amounts = {}
	for row in doc.items:
		line = lines.get(row.reconciliation_line)
		if not line or line.source_detail_name != row.delivery_note_item:
			frappe.throw(_("结算明细必须来自关联对账单"))
		snapshot = _delivery_item_snapshot(row.delivery_note_item, delivery_amounts)
		reconciled = _reconciliation_item(statement, line, doc.name, snapshot)
		qty = flt(row.settlement_qty, qty_precision)
		if qty <= 0 or qty > flt(reconciled["remaining_qty"], qty_precision):
			frappe.throw(_("物料 {0} 的结算数量超过对账剩余额度").format(row.item_code))
		row.update(_load_settlement_item(snapshot, qty))
		if row.net_amount < 0:
			frappe.throw(_("物料 {0} 的折扣/扣款不能超过结算金额").format(row.item_code))
		if qty != flt(reconciled["remaining_qty"], qty_precision):
			adjustment_count += 1
			if not (row.adjustment_reason or "").strip():
				frappe.throw(_("Enter a reason for the partial settlement of item {0}.").format(row.item_code))
		dates.append(getdate(snapshot.posting_date))
	doc.adjustment_count = adjustment_count
	doc.from_date = min(dates) if dates else None
	doc.to_date = max(dates) if dates else None


def _validate_combination_compatibility(doc):
	values = set()
	for delivery_note in {row.delivery_note for row in doc.items}:
		delivery = frappe.db.get_value("Delivery Note", delivery_note, ["taxes_and_charges", "tax_category", "selling_price_list"], as_dict=True)
		values.add((delivery.taxes_and_charges or "", delivery.tax_category or "", delivery.selling_price_list or ""))
	if len(values) > 1:
		frappe.throw(_("合并结算的销售出库单必须使用相同的税费模板、税务类别和价目表"))


@frappe.whitelist()
def create_settlement_from_delivery_notes(delivery_notes, posting_date=None):
	_require_roles(PREPARER_ROLES)
	frappe.throw(_("请先从已确认的客户送货对账单创建销售结算单"))
	items = get_settleable_delivery_items(delivery_notes)
	if not items:
		frappe.throw(_("没有可结算的销售出库明细"))
	first = frappe.db.get_value("Delivery Note", items[0]["delivery_note"], ["company", "customer", "currency", "custom_china_settlement_confirmation_method"], as_dict=True)
	doc = frappe.get_doc({
		"doctype": "China Sales Settlement", "company": first.company, "customer": first.customer,
		"customer_name": frappe.db.get_value("Customer", first.customer, "customer_name"), "currency": first.currency,
		"posting_date": posting_date or today(), "status": STATUS_DRAFT,
		"confirmation_method": first.custom_china_settlement_confirmation_method or CONFIRM_EXTERNAL,
		"items": items,
	})
	doc.insert()
	return {"name": doc.name}


@frappe.whitelist()
def create_settlement_from_sales_order(sales_order, posting_date=None):
	"""Create a draft settlement from all currently settleable deliveries for an order."""
	_require_roles(PREPARER_ROLES)
	frappe.throw(_("请先从已确认的客户送货对账单创建销售结算单"))
	order = frappe.get_doc("Sales Order", sales_order)
	order.check_permission("read")
	if order.docstatus != 1:
		frappe.throw(_("仅可从已提交的销售订单创建销售结算单"))
	if order.get("custom_china_settlement_mode") != MODE_SETTLEMENT:
		frappe.throw(_("仅可从“对账结算后确认应收”模式的销售订单创建销售结算单"))
	delivery_notes = frappe.get_all(
		"Delivery Note Item",
		filters={"against_sales_order": sales_order, "docstatus": 1},
		pluck="parent",
	)
	delivery_notes = list(dict.fromkeys(delivery_notes))
	items = get_settleable_delivery_items(delivery_notes)
	if not items:
		frappe.throw(_("该销售订单没有可结算的销售出库明细"))
	first = frappe.db.get_value(
		"Delivery Note", items[0]["delivery_note"],
		["company", "customer", "currency", "custom_china_settlement_confirmation_method"],
		as_dict=True,
	)
	doc = frappe.get_doc({
		"doctype": "China Sales Settlement", "company": first.company, "customer": first.customer,
		"customer_name": frappe.db.get_value("Customer", first.customer, "customer_name"),
		"currency": first.currency, "posting_date": posting_date or today(), "status": STATUS_DRAFT,
		"confirmation_method": first.custom_china_settlement_confirmation_method or CONFIRM_EXTERNAL,
		"items": items,
	})
	doc.insert()
	return {"name": doc.name}


def validate_settlement_confirmation(doc):
	if doc.confirmation_method == CONFIRM_EXTERNAL and not doc.confirmation_file:
		frappe.throw(_("外部客户确认必须上传回函、邮件或平台文件后才能提交"))
	if doc.confirmation_method == CONFIRM_INTERNAL and not (doc.internal_confirmation_reason or "").strip():
		frappe.throw(_("内部复核必须填写原因后才能提交"))


def _lock_and_validate_balance(doc):
	qty_precision, _ = _precision(doc.company)
	for row in doc.items:
		if doc.reconciliation_statement:
			frappe.db.sql("SELECT name FROM `tabChina Reconciliation Line` WHERE name=%s FOR UPDATE", row.reconciliation_line)
		frappe.db.sql("SELECT name FROM `tabDelivery Note Item` WHERE name=%s FOR UPDATE", row.delivery_note_item)
		snapshot = _delivery_item_snapshot(row.delivery_note_item)
		if flt(row.settlement_qty, qty_precision) > flt(snapshot.remaining_qty, qty_precision):
			frappe.throw(_("销售出库明细 {0} 已被其他结算单占用，剩余数量不足").format(row.delivery_note_item))
		if doc.reconciliation_statement:
			line = frappe.get_doc("China Reconciliation Line", row.reconciliation_line)
			remaining = flt(line.qty) - _settled_qty_for_reconciliation_line(line.name, doc.name)
			if flt(row.settlement_qty, qty_precision) > flt(remaining, qty_precision):
				frappe.throw(_("对账明细 {0} 已被其他结算单占用，剩余额度不足").format(line.idx))


def _make_sales_invoice(doc):
	from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice

	_validate_combination_compatibility(doc)
	invoice = None
	tax_signature = None
	actual_charges = defaultdict(float)
	delivery_amounts = {}
	grouped_rows = defaultdict(list)
	for row in doc.items:
		grouped_rows[row.delivery_note].append(row)
	for delivery_note, rows in grouped_rows.items():
		mapped = make_sales_invoice(delivery_note, args={"filtered_children": [row.delivery_note_item for row in rows]})
		signature = [
			(tax.charge_type, tax.account_head, tax.row_id, flt(tax.rate) if tax.charge_type != "Actual" else 0,
			 tax.cost_center, tax.included_in_print_rate)
			for tax in mapped.taxes
		]
		if invoice is None:
			invoice = mapped
			tax_signature = signature
		else:
			if signature != tax_signature:
				frappe.throw(_("Delivery notes in one settlement invoice must have matching tax and charge rows."))
			for item in mapped.items:
				invoice.append("items", item.as_dict())
		for row in rows:
			snapshot = _delivery_item_snapshot(row.delivery_note_item, delivery_amounts)
			for idx, amount in _amounts_for_qty(snapshot, flt(row.settlement_qty)).taxes.items():
				actual_charges[idx] += amount
	if not invoice:
		frappe.throw(_("无法由销售出库单生成正式销售发票"))
	invoice.posting_date = doc.posting_date
	invoice.set_posting_time = 0
	invoice.custom_china_sales_settlement = doc.name
	invoice.flags.use_settlement_rate_precision = True
	invoice.discount_amount = sum(flt(row.discount_amount) for row in doc.items)
	invoice.additional_discount_percentage = 0
	invoice.apply_discount_on = "Grand Total"
	invoice.is_cash_or_non_trade_discount = bool(invoice.discount_amount)
	invoice.ignore_pricing_rule = 1
	invoice.shipping_rule = None
	invoice.disable_rounded_total = 1
	for tax in invoice.taxes:
		tax.included_in_print_rate = 0
		if tax.charge_type == "Actual":
			tax.tax_amount = actual_charges[tax.idx]
	by_delivery_item = {row.delivery_note_item: row for row in doc.items}
	if len(invoice.items) != len(doc.items) or {item.dn_detail for item in invoice.items} != set(by_delivery_item):
		frappe.throw(_("The invoice must include all delivery lines selected for settlement."))
	for item in invoice.items:
		row = by_delivery_item[item.dn_detail]
		item.qty = row.settlement_qty
		item.rate = row.net_amount / row.settlement_qty
		item.price_list_rate = item.rate
		item.pricing_rules = None
		item.margin_type = None
		item.margin_rate_or_amount = 0
		item.discount_amount = 0
		item.discount_percentage = 0
	invoice.run_method("set_missing_values")
	invoice.calculate_taxes_and_totals()
	_validate_invoice_amounts(doc, invoice)
	return invoice


def _validate_invoice_amounts(settlement, invoice):
	precision = invoice.precision("grand_total")
	expected_total = flt(sum(row.settlement_amount for row in settlement.items), precision)
	expected_net = {row.delivery_note_item: flt(row.net_amount, precision) for row in settlement.items}
	invoice_net = {row.dn_detail: flt(row.net_amount, precision) for row in invoice.items}
	if (
		expected_net != invoice_net
		or expected_total != flt(invoice.grand_total, precision)
		or flt(sum(row.tax_amount for row in settlement.items), precision) != flt(invoice.total_taxes_and_charges, precision)
	):
		frappe.throw(_("The invoice net amount, taxes or total differ from the confirmed settlement."))


def create_receivable_for_settlement(doc):
	"""Create and submit the Sales Invoice; called from the settlement's before_submit hook."""
	if not frappe.has_permission("Sales Invoice", "create") or not frappe.has_permission("Sales Invoice", "submit"):
		frappe.throw(_("当前用户没有创建和提交 ERPNext 销售发票的权限"), frappe.PermissionError)
	_lock_and_validate_balance(doc)
	invoice = _make_sales_invoice(doc)
	previous_approval = frappe.flags.get("china_sales_settlement_approval")
	frappe.flags.china_sales_settlement_approval = doc.name
	try:
		invoice.insert()
		invoice.submit()
		_validate_invoice_amounts(doc, invoice)
	finally:
		frappe.flags.china_sales_settlement_approval = previous_approval
	doc.sales_invoice = invoice.name
	doc.status = STATUS_INVOICED
	doc.customer_confirmed_by = frappe.session.user
	doc.customer_confirmed_on = now_datetime()
	doc.finance_approved_by = frappe.session.user
	doc.finance_approved_on = now_datetime()
	for row in doc.items:
		for invoice_item in invoice.items:
			if invoice_item.dn_detail == row.delivery_note_item:
				row.sales_invoice_item = invoice_item.name
				break
	refresh_settlement_summaries(doc)


def validate_sales_invoice_settlement(doc, method=None):
	if doc.is_return:
		return
	settlement_mode_deliveries = {
		item.delivery_note for item in doc.items
		if item.delivery_note and frappe.db.get_value("Delivery Note", item.delivery_note, "custom_china_settlement_mode") == MODE_SETTLEMENT
	}
	if not settlement_mode_deliveries:
		return
	settlement_name = doc.get("custom_china_sales_settlement")
	if not settlement_name or frappe.flags.get("china_sales_settlement_approval") != settlement_name:
		frappe.throw(_("对账结算模式的销售出库必须通过已审批的销售结算单生成正式销售发票"))
	settlement = frappe.get_doc("China Sales Settlement", settlement_name)
	if settlement.docstatus == 2 or settlement.status == STATUS_CANCELLED:
		frappe.throw(_("销售结算单已取消，不能生成正式销售发票"))


def handle_sales_invoice_cancellation(doc, method=None):
	settlement_name = doc.get("custom_china_sales_settlement")
	if not settlement_name or not frappe.db.exists("China Sales Settlement", settlement_name):
		return
	settlement = frappe.get_doc("China Sales Settlement", settlement_name)
	if settlement.docstatus == 1 and settlement.status == STATUS_INVOICED:
		settlement.db_set("status", STATUS_CANCELLED, update_modified=False)
		settlement.db_set("cancellation_reason", _("正式销售发票 {0} 已取消，结算结果失效").format(doc.name), update_modified=False)
		refresh_settlement_summaries(settlement)


def refresh_settlement_summaries(settlement):
	for delivery_note in {row.delivery_note for row in settlement.items}:
		rows = frappe.db.sql(
			"""SELECT ssi.settlement_amount, ssi.settlement_qty
			FROM `tabChina Sales Settlement Item` ssi
			INNER JOIN `tabChina Sales Settlement` ss ON ss.name=ssi.parent
			WHERE ssi.delivery_note=%s AND ss.docstatus=1 AND ss.status=%s""",
			(delivery_note, STATUS_INVOICED), as_dict=True,
		)
		settled_amount = sum(flt(row.settlement_amount) for row in rows)
		delivery = frappe.get_doc("Delivery Note", delivery_note)
		delivery.db_set("custom_china_settled_amount", settled_amount, update_modified=False)
		delivery.db_set("custom_china_pending_settlement_amount", max(0, flt(delivery.grand_total) - settled_amount), update_modified=False)
		for order in {row.sales_order for row in settlement.items if row.sales_order}:
			order_rows = frappe.db.sql(
				"""SELECT ssi.settlement_amount FROM `tabChina Sales Settlement Item` ssi
				INNER JOIN `tabChina Sales Settlement` ss ON ss.name=ssi.parent
				WHERE ssi.sales_order=%s AND ss.docstatus=1 AND ss.status=%s""",
				(order, STATUS_INVOICED), as_dict=True,
			)
			frappe.db.set_value("Sales Order", order, "custom_china_settled_amount", sum(flt(row.settlement_amount) for row in order_rows), update_modified=False)


def get_sales_settlement_closing_check(company, from_date, to_date):
	rows = frappe.db.sql(
		"""
		SELECT dni.parent AS delivery_note, dni.name AS delivery_note_item, dni.item_code,
			GREATEST(0, dni.qty - COALESCE(dni.returned_qty, 0) - COALESCE(SUM(CASE WHEN ss.docstatus=1 AND ss.status=%s THEN ssi.settlement_qty ELSE 0 END), 0)) AS pending_qty,
			GREATEST(0, dni.amount - COALESCE(SUM(CASE WHEN ss.docstatus=1 AND ss.status=%s THEN ssi.net_amount ELSE 0 END), 0)) AS pending_amount
		FROM `tabDelivery Note Item` dni
		INNER JOIN `tabDelivery Note` dn ON dn.name=dni.parent
		LEFT JOIN `tabChina Sales Settlement Item` ssi ON ssi.delivery_note_item=dni.name
		LEFT JOIN `tabChina Sales Settlement` ss ON ss.name=ssi.parent
		WHERE dn.company=%s AND dn.posting_date BETWEEN %s AND %s AND dn.docstatus=1 AND dn.is_return=0
			AND dn.custom_china_settlement_mode=%s
		GROUP BY dni.name HAVING pending_qty>0.0001 OR pending_amount>0.01
		""", (STATUS_INVOICED, STATUS_INVOICED, company, from_date, to_date, MODE_SETTLEMENT), as_dict=True,
	)
	return {
		"passed": not rows,
		"count": len(rows),
		"amount": sum(flt(row.pending_amount) for row in rows),
		"details": _("已出库但未完成正式结算 {0} 条，金额 {1}").format(len(rows), sum(flt(row.pending_amount) for row in rows)),
		"rows": rows,
	}


def get_sales_settlement_dashboard(company, from_date, to_date):
	draft = frappe.db.count("China Sales Settlement", {"company": company, "docstatus": 0})
	coverage = get_sales_settlement_closing_check(company, from_date, to_date)
	return {"draft": draft, "coverage": coverage}
