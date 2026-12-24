"""Production-shortage Material Request splitting and supplier-batched PO drafts."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import flt, getdate, nowdate

from client_akivision.utils.auto_draft_origin import register_generated_draft
from client_akivision.utils.purchase_order_draft import _make_item, run_purchase_draft_transaction
from client_akivision.utils.supply_stock import EPSILON


def ensure_schema():
	create_custom_fields({
		"Material Request": [
			{
				"fieldname": "custom_production_shortage_request", "label": "生产缺料采购申请", "fieldtype": "Check",
				"default": "0", "read_only": 1, "no_copy": 1, "insert_after": "material_request_type",
			},
			{
				"fieldname": "custom_shortage_source_work_order", "label": "来源生产工单", "fieldtype": "Link",
				"options": "Work Order", "read_only": 1, "no_copy": 1,
				"insert_after": "custom_production_shortage_request",
			},
			{
				"fieldname": "custom_shortage_source_stock_entry", "label": "来源库存移动", "fieldtype": "Link",
				"options": "Stock Entry", "read_only": 1, "no_copy": 1,
				"insert_after": "custom_shortage_source_work_order",
			},
			{
				"fieldname": "custom_shortage_source_item_row", "label": "来源库存移动明细", "fieldtype": "Data",
				"read_only": 1, "no_copy": 1, "insert_after": "custom_shortage_source_stock_entry",
			},
			{
				"fieldname": "custom_shortage_source_sales_order", "label": "来源销售订单", "fieldtype": "Link",
				"options": "Sales Order", "read_only": 1, "no_copy": 1,
				"insert_after": "custom_shortage_source_item_row",
			},
			{
				"fieldname": "custom_shortage_source_allocations", "label": "缺料来源明细", "fieldtype": "Table",
				"options": "Material Request Source Detail", "no_copy": 1,
				"insert_after": "custom_shortage_source_sales_order",
			},
		],
		"Purchase Order": [
			{"fieldname": "custom_supplier_consolidation", "label": "供应商汇总采购单", "fieldtype": "Check", "default": "0", "read_only": 1, "insert_after": "custom_material_request"},
			{"fieldname": "custom_source_allocations_section", "label": "采购需求来源分摊", "fieldtype": "Section Break", "insert_after": "supplier_warehouse"},
			{"fieldname": "custom_source_allocations", "label": "采购需求来源分摊", "fieldtype": "Table", "options": "Purchase Order Source Allocation", "insert_after": "custom_source_allocations_section"},
		],
	}, update=True)
	for doctype in ("Material Request", "Purchase Order", "Purchase Comparison Row"):
		frappe.db.updatedb(doctype)
		frappe.clear_cache(doctype=doctype)


@frappe.whitelist(methods=["POST"])
def create_purchase_requests_for_shortages(source_doctype, source_name, shortages):
	"""Create one draft Purchase Material Request per shortage row."""
	if source_doctype not in ("Stock Entry", "Work Order"):
		frappe.throw(_("仅支持从生产工单或库存移动单发起缺料采购申请。"))
	if not frappe.has_permission(source_doctype, "read", source_name):
		frappe.throw(_("没有读取来源单据的权限。"), frappe.PermissionError)
	source = frappe.get_doc(source_doctype, source_name)
	if source.docstatus == 2:
		frappe.throw(_("已取消的来源单据不能发起采购申请。"))
	if source_doctype == "Stock Entry" and source.docstatus != 0:
		frappe.throw(_("只能从尚未提交的库存移动单发起缺料采购申请。"))
	if isinstance(shortages, str):
		shortages = frappe.parse_json(shortages)
	if not isinstance(shortages, list) or not shortages or not all(isinstance(row, dict) for row in shortages):
		frappe.throw(_("没有有效的缺料明细。"))
	if source_doctype == "Stock Entry":
		work_order = source.get("work_order")
		company = source.company
	else:
		work_order = source.name
		company = source.company
	if work_order:
		from client_akivision.utils.supply_view import manual_shortages
		wo = source if source_doctype == "Work Order" else frappe.get_doc("Work Order", work_order)
		# This shortcut has no reviewed planning revision. Leave manual choices to the plan dialog.
		selections = [
			dict(item_code=r.get("item_code"), warehouse=r.get("warehouse"), plan_only=True)
			for r in shortages
		]
		plan = manual_shortages(wo, selections, detailed=True)
		if plan is not None:
			return {
				"created": [
					{"item_code": r["item_code"], "material_request": r["name"], "status": kind}
					for kind in ("created", "existing") for r in plan[kind] if r["doctype"] == "Material Request"
				],
				"failures": [{"item_code": r["item_code"], "error": r["reason"]} for r in plan["unresolved"]],
			}
	created, failures = [], []
	for idx, shortage in enumerate(shortages, 1):
		frappe.db.savepoint(f"shortage_mr_{idx}")
		try:
			item_code = shortage.get("item_code")
			warehouse = shortage.get("warehouse")
			qty = flt(shortage.get("shortage_qty"))
			if not frappe.db.exists("Item", item_code) or not warehouse or qty <= 0:
				frappe.throw(_("缺料物料、仓库或数量无效。"))
			if not frappe.get_cached_value("Item", item_code, "is_stock_item"):
				frappe.throw(_("物料 {0} 不是库存物料。" ).format(item_code))
			if not frappe.has_permission("Material Request", "create"):
				frappe.throw(_("没有创建采购申请的权限。"), frappe.PermissionError)
			row_id = shortage.get("source_row") or ""
			if source_doctype == "Stock Entry":
				matching = next((row for row in source.items if row.name == row_id and row.item_code == item_code and row.s_warehouse == warehouse), None)
				if not matching or qty > flt(matching.qty) * flt(matching.conversion_factor or 1):
					frappe.throw(_("缺料明细与已保存的库存移动单不一致，请保存并刷新后重试。"))
				if flt(shortage.get("conversion_factor") or 1) != flt(matching.conversion_factor or 1):
					frappe.throw(_("缺料明细的单位换算已变化，请刷新后重试。"))
			else:
				matching = next((row for row in source.required_items if row.item_code == item_code), None)
				# Work Order required_qty is stored in stock UOM; the dialog may send
				# transaction-UOM quantities from an unsaved Stock Entry row.
				requested_stock_qty = qty * (flt(shortage.get("conversion_factor")) or 1)
				if not matching or requested_stock_qty > flt(matching.required_qty):
					frappe.throw(_("缺料物料或数量与生产工单不一致，请刷新后重试。"))
				row_id = ""
			existing = _find_open_shortage_request(company, source_doctype, source_name, item_code, warehouse, row_id)
			if existing:
				created.append({"item_code": item_code, "material_request": existing, "status": "existing"})
				continue
			mr = frappe.new_doc("Material Request")
			mr.update({"company": company, "material_request_type": "Purchase", "transaction_date": nowdate(), "schedule_date": getdate(shortage.get("schedule_date") or nowdate()), "custom_production_shortage_request": 1,
				"custom_shortage_source_work_order": work_order, "custom_shortage_source_stock_entry": source_name if source_doctype == "Stock Entry" else None,
				"custom_shortage_source_item_row": row_id, "custom_shortage_source_sales_order": frappe.db.get_value("Work Order", work_order, "sales_order") if work_order else None,
				"title": _("生产缺料采购申请-{0}").format(frappe.get_cached_value("Item", item_code, "item_name") or item_code)[:100]})
			mr.append("items", {"item_code": item_code, "qty": qty, "uom": shortage.get("uom") or frappe.db.get_value("Item", item_code, "stock_uom"),
				"stock_uom": shortage.get("stock_uom") or frappe.db.get_value("Item", item_code, "stock_uom"), "conversion_factor": flt(shortage.get("conversion_factor")) or 1,
				"schedule_date": mr.schedule_date, "description": _("生产缺料，来源 {0}").format(source_name)})
			mr.insert()
			if mr.meta.has_field("custom_shortage_source_allocations"):
				mr.append("custom_shortage_source_allocations", {"source_doctype": source_doctype, "source_name": source_name, "source_row": row_id,
					"work_order": work_order, "item_code": item_code, "warehouse": warehouse, "qty": qty})
				mr.save()
			mr.db_set("custom_purchase_scene", "常规采购", update_modified=False) if mr.meta.has_field("custom_purchase_scene") else None
			created.append({"item_code": item_code, "material_request": mr.name, "status": "created"})
		except Exception as exc:
			frappe.db.rollback(save_point=f"shortage_mr_{idx}")
			failures.append({"item_code": shortage.get("item_code"), "error": str(exc)})
	return {"created": created, "failures": failures}


def _find_open_shortage_request(company, source_doctype, source_name, item_code, warehouse, source_row):
	rows = frappe.db.sql("""
		select mr.name from `tabMaterial Request` mr
		join `tabMaterial Request Item` mri on mri.parent=mr.name
			and mri.parenttype='Material Request' and mri.parentfield='items'
		where mr.company=%(company)s and mr.docstatus<2 and mr.custom_production_shortage_request=1
			and (mr.docstatus=0 or coalesce(mri.ordered_qty,0)<mri.stock_qty)
			and mri.item_code=%(item_code)s
			and (
				exists (
					select 1 from `tabMaterial Request Source Detail` src
					where src.parent=mr.name and src.parenttype='Material Request'
						and src.parentfield='custom_shortage_source_allocations'
						and src.source_doctype=%(source_doctype)s and src.source_name=%(source_name)s
						and (coalesce(src.source_row,'')=%(source_row)s or (%(source_doctype)s='Work Order' and %(source_row)s=''))
						and src.item_code=mri.item_code
						and coalesce(nullif(src.warehouse,''),mri.warehouse)=%(warehouse)s
				)
				or (
					not exists (
						select 1 from `tabMaterial Request Source Detail` src
						where src.parent=mr.name and src.parenttype='Material Request'
							and src.parentfield='custom_shortage_source_allocations'
					)
					and mri.warehouse=%(warehouse)s
					and ((%(source_doctype)s='Stock Entry' and mr.custom_shortage_source_stock_entry=%(source_name)s)
						or (%(source_doctype)s='Work Order' and coalesce(mr.custom_shortage_source_stock_entry,'')=''
							and mr.custom_shortage_source_work_order=%(source_name)s))
					and coalesce(mr.custom_shortage_source_item_row,'')=%(source_row)s
				)
			)
		limit 1
	""", {"company": company, "source_doctype": source_doctype, "source_name": source_name, "source_row": source_row,
		"item_code": item_code, "warehouse": warehouse}, as_dict=True)
	return rows[0].name if rows else None


def sync_legacy_shortage_header(doc, method=None):
	"""Keep the header used by downstream legacy purchasing in sync when the draft's allocations change."""
	if not doc.get("custom_production_shortage_request") or doc.get("custom_aki_supply_demand") or doc.get("custom_layered_work_order"):
		return
	previous = doc.get_doc_before_save()
	if not previous:
		return
	rows = doc.get("custom_shortage_source_allocations") or []
	old = previous.get("custom_shortage_source_allocations") or []
	fields = ("source_doctype", "source_name", "source_row")
	if [tuple(row.get(f) for f in fields) for row in rows] == [tuple(row.get(f) for f in fields) for row in old]:
		return
	stock_entry = stock_line = work_order = sales_order = None
	if len(rows) == 1:
		row = rows[0]
		if row.source_doctype == "Stock Entry":
			stock_entry, stock_line = row.source_name, row.source_row
			work_order = frappe.db.get_value("Stock Entry", {"name": stock_entry, "company": doc.company}, "work_order")
		elif row.source_doctype == "Work Order":
			work_order = row.source_name
		elif row.source_doctype == "Sales Order":
			sales_order = row.source_name
		row.work_order = work_order
		if work_order:
			sales_order = frappe.db.get_value("Work Order", {"name": work_order, "company": doc.company}, "sales_order")
	doc.update({
		"custom_shortage_source_stock_entry": stock_entry,
		"custom_shortage_source_item_row": stock_line,
		"custom_shortage_source_work_order": work_order,
		"custom_shortage_source_sales_order": sales_order,
	})


@frappe.whitelist()
def get_pending_sources(company=None, supplier=None):
	"""List selected, priced and not-yet-ordered shortage comparison rows."""
	return _get_pending_sources(company=company, supplier=supplier)


def shortage_order_quantities(request_rows, legacy_rows, *, lock=False):
	from client_akivision.utils.supply_buying import orders_by_request

	orders = orders_by_request(request_rows, lock=lock)
	ordered = defaultdict(float)
	for row in orders:
		ordered[row.request_row] += flt(row.stock_qty)
	batches = defaultdict(float)
	for row in orders_by_request(legacy_rows, lock=lock, split_by_comparison=True):
		batches[row.request_row, row.purchase_comparison, row.supplier] += flt(row.stock_qty)
	return orders, ordered, batches


def remaining_shortage_order_qty(stock_qty, conversion, confirmed_qty, ordered_stock, batch_stock):
	"""Cap the purchase quantity by both the uncovered request and the unused comparison quantity."""
	conversion = flt(conversion) or 1
	return max(min(stock_qty - ordered_stock, confirmed_qty * conversion - batch_stock), 0) / conversion


def _get_pending_sources(company=None, supplier=None, *, locked_requests=(), comparison_rows=()):
	if not frappe.has_permission("Purchase Order", "create"):
		frappe.throw(_("没有创建采购订单的权限。"), frappe.PermissionError)
	filters = ["mr.docstatus=1", "mr.custom_production_shortage_request=1", "mri.item_code is not null",
		"pc.docstatus < 2", "pcr.selected=1", "pcr.supplier is not null", "pcr.recommended_rate is not null"]
	values = {}
	managed = "mr.custom_aki_supply_demand" if frappe.get_meta("Material Request").has_field("custom_aki_supply_demand") else "NULL"
	for key in ("company",):
		if locals()[key]: filters.append(f"mr.{key}=%({key})s"); values[key] = locals()[key]
	if supplier: filters.append("pcr.supplier=%(supplier)s"); values["supplier"] = supplier
	if locked_requests:
		filters.append("mr.name in %(requests)s")
		values["requests"] = tuple(locked_requests)
	if comparison_rows:
		filters.append("pcr.name in %(comparison_rows)s")
		values["comparison_rows"] = tuple(comparison_rows)
	verified = (
		"pcr.material_request_item_verified=1"
		if frappe.db.has_column("Purchase Comparison Row", "material_request_item_verified") else "1=0"
	)
	lock_sql = "FOR UPDATE" if locked_requests else ""
	rows = frappe.db.sql(f"""select mr.company, mr.name material_request, mri.name material_request_item,
		pc.name purchase_comparison, pc.status comparison_status, {managed} supply_demand,
		pcr.name comparison_row, pcr.supplier, pcr.supplier_name,
		mri.item_code, mri.item_name, mri.warehouse, mri.schedule_date, mri.stock_qty, mri.uom, mri.conversion_factor,
		coalesce(nullif(pcr.order_qty,0),pcr.recommended_qty,mri.qty) ordered_qty,
		pcr.recommended_rate rate, pcr.supplier_quotation, pcr.quote_valid_till, pcr.item_supplier_pricing_rule,
		mr.custom_shortage_source_work_order work_order,
		mr.custom_shortage_source_stock_entry source_stock_entry
		from `tabMaterial Request` mr join `tabMaterial Request Item` mri on mri.parent=mr.name
		join `tabPurchase Comparison` pc on pc.material_request=mr.name and pc.company=mr.company and pc.docstatus<2
		join `tabPurchase Comparison Row` pcr on pcr.parent=pc.name and pcr.item_code=mri.item_code
		and pcr.parenttype='Purchase Comparison' and pcr.parentfield='rows'
		and (
			(pcr.material_request_item=mri.name and ({verified} or (
				select count(*) from `tabPurchase Comparison Item` demand
				where demand.parent=pc.name and demand.parenttype='Purchase Comparison'
					and demand.parentfield='items' and demand.item_code=pcr.item_code
			) <= 1))
			or (pcr.material_request_item is null and not exists (
				select 1 from `tabPurchase Comparison Row` other_row
				where other_row.parent=pc.name and other_row.parenttype='Purchase Comparison'
					and other_row.parentfield='rows' and other_row.material_request_item is not null
			) and not exists (
				select 1 from `tabMaterial Request Item` other_item
				where other_item.parent=mr.name and other_item.parenttype='Material Request'
					and other_item.parentfield='items' and other_item.item_code=mri.item_code and other_item.name!=mri.name
			))
		)
		and not exists (select 1 from `tabPurchase Comparison` newer where newer.material_request=mr.name
			and newer.docstatus<2 and (newer.creation>pc.creation or (newer.creation=pc.creation and newer.name>pc.name)))
		where {' and '.join(filters)} order by pcr.supplier, mr.name {lock_sql}""", values, as_dict=True)
	readable = {mr for mr in {r.material_request for r in rows} if frappe.has_permission("Material Request", "read", mr)}
	rows = [
		row for row in rows
		if row.material_request in readable and (not row.supply_demand or row.comparison_status != "PO Created")
	]
	_, ordered_by_row, batches = shortage_order_quantities(
		{row.material_request_item for row in rows},
		{row.material_request_item for row in rows if not row.supply_demand},
		lock=bool(locked_requests),
	)
	result = []
	for row in rows:
		row.pop("comparison_status")
		factor = flt(row.conversion_factor) or 1
		requested = flt(row.stock_qty)
		ordered = ordered_by_row[row.material_request_item]
		row.ordered_source_qty = ordered / factor
		approved = flt(row.ordered_qty) * factor
		if row.pop("supply_demand"):
			remaining = min(approved, max(requested - ordered, 0)) / factor
		else:
			remaining = remaining_shortage_order_qty(
				requested, factor, flt(row.ordered_qty), ordered,
				batches[row.material_request_item, row.purchase_comparison, row.supplier],
			)
		if remaining > EPSILON:
			row.available_qty = remaining
			result.append(row)
	return result


@frappe.whitelist()
def create_supplier_purchase_order(supplier, allocations):
	"""Create one draft PO per supplier/company/compatible currency and link source allocations."""
	return run_purchase_draft_transaction(_create_supplier_purchase_order, supplier, allocations)


def _create_supplier_purchase_order(supplier, allocations):
	if isinstance(allocations, str): allocations = frappe.parse_json(allocations)
	if not allocations: frappe.throw(_("请至少选择一条待下单需求。"))
	if not frappe.has_permission("Purchase Order", "create"):
		frappe.throw(_("没有创建采购订单的权限。"), frappe.PermissionError)
	if not isinstance(allocations, list) or any(not isinstance(row, dict) for row in allocations):
		frappe.throw(_("采购需求格式无效。"))
	comparison_rows = [row.get("comparison_row") for row in allocations]
	if any(not name for name in comparison_rows) or len(set(comparison_rows)) != len(comparison_rows):
		frappe.throw(_("同一采购需求不能重复选择。"))
	# Serialize orders for all affected requests before calculating the available quantities.
	requests = frappe.db.sql("""select pc.material_request,pc.company,pcr.name as comparison_row from `tabPurchase Comparison Row` pcr
		join `tabPurchase Comparison` pc on pc.name=pcr.parent where pcr.name in %(names)s""",
		{"names": tuple(comparison_rows)}, as_dict=True)
	if len(requests) != len(comparison_rows) or any(not row.material_request for row in requests):
		frappe.throw(_("采购需求已变化，请刷新列表。"))
	from client_akivision.utils import supply_buying, supply_setup
	from client_akivision.utils.supply_stock import lock_company
	managed_companies = {r.company for r in requests if supply_setup.enabled(r.company)}
	for company in sorted(managed_companies):
		lock_company(company)
	request_names = sorted({row.material_request for row in requests})
	for request_name in request_names:
		frappe.db.sql("select name from `tabMaterial Request` where name=%s for update", request_name)
	all_rows = {
		row.comparison_row: row
		for row in _get_pending_sources(
			supplier=supplier, locked_requests=request_names, comparison_rows=comparison_rows
		)
	}
	locked_requests = {row.comparison_row: row.material_request for row in requests}
	selected = []
	requested_by_row = defaultdict(float)
	for allocation in allocations:
		row = all_rows.get(allocation.get("comparison_row"))
		if not row or row.material_request != locked_requests[row.comparison_row]:
			frappe.throw(_("采购需求已变化或不属于所选供应商，请刷新列表。"))
		if not frappe.has_permission("Material Request", "read", row.material_request):
			frappe.throw(_("没有读取采购申请的权限。"), frappe.PermissionError)
		qty = flt(allocation.get("qty"))
		requested_by_row[row.material_request_item] += qty
		if qty <= 0 or requested_by_row[row.material_request_item] > flt(row.available_qty) + EPSILON:
			frappe.throw(_("{0} 下单数量无效或超过可下单数量。" ).format(row.item_code))
		if row.quote_valid_till and getdate(row.quote_valid_till) < getdate(nowdate()):
			frappe.throw(_("{0} 的供应商报价已过期，请重新比价。" ).format(row.item_code))
		if row.item_supplier_pricing_rule:
			from custom_filters.pricing_formula import evaluate_supplier_rule

			from client_akivision.utils.purchase_comparison import comparison_formula

			rule = comparison_formula(row.item_code, supplier, row.company, nowdate(), qty, row.uom)
			if not rule or rule.name != row.item_supplier_pricing_rule:
				frappe.throw(_("{0} 的供应商价格规则已变化，请重新比价。" ).format(row.item_code))
			verified = evaluate_supplier_rule(rule, qty)
			if abs(flt(verified["rate"]) - flt(row.rate)) > 0.000001 or abs(flt(verified["calculation_qty"]) - qty) > 0.000001:
				frappe.throw(_("{0} 当前公式价格或起订数量发生变化，请重新比价。" ).format(row.item_code))
		selected.append((row, qty))
	drafts_by_company = {}
	allow_multiple_items = frappe.db.get_single_value("Buying Settings", "allow_multiple_items")
	planned_orders = {}
	for row, qty in selected:
		company = row.company
		if company in managed_companies and frappe.db.get_value("Material Request", row.material_request, "custom_aki_supply_demand"):
			names = supply_buying.handle_request(row.material_request, selected_supplier=supplier,
				requested_stock_qty=qty * (flt(row.conversion_factor) or 1), comparison_name=row.purchase_comparison)
			for name in names:
				planned_orders[name] = {"supplier": supplier, "company": company, "purchase_order": name}
			continue
		currency = frappe.get_cached_value("Company", company, "default_currency")
		key = (company, row.supplier)
		if key not in drafts_by_company:
			drafts_by_company[key] = []
			existing = frappe.db.get_value(
				"Purchase Order",
				{"supplier": supplier, "company": company, "currency": currency, "docstatus": 0, "custom_supplier_consolidation": 1},
				"name", order_by="creation desc", for_update=True,
			)
			if existing:
				draft = frappe.get_doc("Purchase Order", existing, for_update=True)
				if not draft.has_permission("write"):
					frappe.throw(_("没有修改采购订单 {0} 的权限。").format(existing), frappe.PermissionError)
				drafts_by_company[key].append(draft)
		drafts = drafts_by_company[key]
		po = next((
			draft for draft in drafts
			if allow_multiple_items or all(item.item_code != row.item_code for item in draft.items)
		), None)
		if po is None:
			po = frappe.get_doc({
				"doctype": "Purchase Order", "supplier": supplier, "company": company, "transaction_date": nowdate(),
				"currency": currency, "conversion_rate": 1,
				"custom_preferred_supplier": supplier, "custom_supplier_consolidation": 1,
			})
			drafts.append(po)
		item = _make_item(
			row.item_code, qty, row.rate, company, row.material_request, row.material_request_item,
			row.warehouse, row.supplier_quotation, uom=row.uom, conversion_factor=flt(row.conversion_factor) or 1,
		)
		po_item = po.append("items", item)
		source = po.append("custom_source_allocations", {
			"material_request": row.material_request, "material_request_item": row.material_request_item,
			"purchase_comparison": row.purchase_comparison, "work_order": row.work_order,
			"source_stock_entry": row.source_stock_entry, "qty": qty,
		})
		po.flags.setdefault("source_allocation_items", []).append((po_item, source))
		# Save once after all chosen source rows have been appended.
	for drafts in drafts_by_company.values():
		for po in drafts:
			if not po.flags.get("source_allocation_items"):
				continue
			register_generated_draft(po)
			if po.is_new():
				po.insert()
			else:
				po.save()
			planned_orders[po.name] = {"supplier": supplier, "company": po.company, "purchase_order": po.name}
	return list(planned_orders.values())


def sync_purchase_order_sources(doc, method=None):
	"""Derive one allocation per linked item on ordinary purchase orders."""
	# The native Update Items operation has already validated changes to the items.
	if method == "before_update_after_submit" and not doc.flags.ignore_validate_update_after_submit:
		return
	# Carry the request category to the PO header for list/reporting purposes.
	if doc.meta.has_field("custom_excel_category") and not doc.get("custom_excel_category"):
		request_name = doc.get("custom_material_request") or next(
			(item.get("material_request") for item in doc.items if item.get("material_request")), None
		)
		if request_name and frappe.get_meta("Material Request").has_field("custom_excel_category"):
			doc.custom_excel_category = frappe.db.get_value("Material Request", request_name, "custom_excel_category")
	# Bind explicit allocations after Frappe has named the purchase items.
	for item, source in doc.flags.pop("source_allocation_items", ()):
		source.purchase_order_item = item.name
	# Supplier consolidation writes its own allocations, including split quantities.
	if not doc.meta.has_field("custom_source_allocations") or doc.get("custom_supplier_consolidation"):
		return

	table = "custom_source_allocations"
	existing = {
		(row.get("purchase_order_item"), row.get("material_request"), row.get("material_request_item")): row
		for row in doc.get(table) or []
	}
	doc.set(table, [])
	source_details = {}
	comparison = doc.get("custom_purchase_comparison")
	comparison_request = None
	if comparison:
		comparison_request = frappe.db.get_value(
			"Purchase Comparison",
			{"name": comparison, "company": doc.company, "docstatus": ("<", 2)},
			"material_request",
		)
	for item in doc.items:
		material_request = item.get("material_request")
		if not material_request:
			continue
		material_request_item = item.get("material_request_item")
		if not material_request_item:
			matches = frappe.get_all(
				"Material Request Item",
				filters={"parent": material_request, "item_code": item.item_code},
				pluck="name",
				limit=2,
			)
			if len(matches) != 1:
				continue
			material_request_item = matches[0]
		item_name = item.get("name")
		key = (item_name, material_request, material_request_item)
		row = existing.get(key) if item_name else None
		if row is None:
			if material_request not in source_details:
				work_order, stock_entry = frappe.db.get_value(
					"Material Request", material_request,
					["custom_shortage_source_work_order", "custom_shortage_source_stock_entry"],
				) or (None, None)
				source_details[material_request] = {
					"work_order": work_order,
					"source_stock_entry": stock_entry,
				}
			row = {
				"material_request": material_request,
				"material_request_item": material_request_item,
				"purchase_order_item": item_name,
				**source_details[material_request],
			}
		row = doc.append(table, row)
		row.idx = len(doc.get(table))
		row.qty = item.qty
		row.purchase_comparison = comparison if material_request == comparison_request else None


def backfill_purchase_order_source_allocations(purchase_order=None):
	"""Backfill allocation rows for existing purchase orders created from requests."""
	names = [purchase_order] if purchase_order else frappe.get_all(
		"Purchase Order", filters={"docstatus": ["<", 2]}, pluck="name",
	)
	for name in names:
		po = frappe.get_doc("Purchase Order", name, for_update=True)
		if po.docstatus == 2 or po.get("custom_source_allocations"):
			continue
		sync_purchase_order_sources(po)
		for row in po.get("custom_source_allocations") or []:
			row.docstatus = po.docstatus
			row.insert(ignore_permissions=True)
