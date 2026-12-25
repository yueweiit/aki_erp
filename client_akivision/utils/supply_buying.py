"""Confirmed, priced purchase requests to editable PO drafts. All quantities are reconciled by request row."""

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import flt, getdate, nowdate

from client_akivision.utils import access_policy, supply_setup
from client_akivision.utils import purchase_comparison as comparison
from client_akivision.utils.auto_draft_origin import register_generated_draft
from client_akivision.utils.auto_draft_rules import DRAFT_REVISION
from client_akivision.utils.purchase_order_payment_flow import sync_purchase_order_flow
from client_akivision.utils.purchase_destination import matches_demand
from client_akivision.utils.submit_retry import retry_job
from client_akivision.utils.supply_stock import EPSILON, excess_supply, lock_company


def queue_purchase(doc, method=None):
	if frappe.flags.aki_buying_supply or frappe.flags.aki_fulfilment_running:
		return
	if doc.doctype == "Material Request" and doc.docstatus != 1:
		return
	if doc.doctype == "Purchase Comparison" and (not doc.get_doc_before_save() or doc.status == "PO Created"):
		return
	name = doc.name if doc.doctype == "Material Request" else doc.get("material_request")
	if name and doc.docstatus != 2 and supply_setup.enabled(doc.company):
		if frappe.db.get_value("Material Request", name, "custom_aki_supply_demand"):
			frappe.enqueue(
				process_request,
				material_request=name,
				confirmed_by=frappe.session.user,
				comparison_name=doc.name if doc.doctype == "Purchase Comparison" else None,
				enqueue_after_commit=True,
				queue="short",
			)


def ordered_rows(request_row, exclude="", comparison_name=None):
	return orders_by_request([request_row], exclude, comparison_name, lock=True)


def orders_by_request(request_rows, exclude="", comparison_name=None, *, lock=False, split_by_comparison=False):
	"""Native links and source allocations can describe the same row. Count that row once."""
	if not request_rows:
		return []
	lock_sql = "FOR UPDATE" if lock else ""
	batch_column = ", a.purchase_comparison" if split_by_comparison else ""
	other_batch = (
		"OR COALESCE(other.purchase_comparison,'')!=COALESCE(a.purchase_comparison,'')"
		if split_by_comparison else ""
	)
	return frappe.db.sql(
		f"""SELECT src.request_row, p.name, p.supplier, p.status, p.docstatus, i.name AS item_row, CASE
		WHEN i.material_request_item=src.request_row AND NOT EXISTS (
			SELECT 1 FROM `tabPurchase Order Source Allocation` other
			WHERE other.parent=p.name AND other.purchase_order_item=i.name
		AND (other.material_request_item!=src.request_row OR (%(comparison)s IS NOT NULL
			AND COALESCE(other.purchase_comparison,'')!=%(comparison)s) {other_batch})) THEN i.stock_qty
		ELSE SUM(COALESCE(a.qty,0))*i.conversion_factor END *
		CASE WHEN p.status='Closed' THEN LEAST(GREATEST(COALESCE(i.received_qty,0),0),i.qty)
		ELSE i.qty END / NULLIF(i.qty,0) AS stock_qty {batch_column}
		FROM (
			(SELECT name item_row,material_request_item request_row FROM `tabPurchase Order Item`
				WHERE material_request_item IN %(rows)s {lock_sql})
			UNION
			(SELECT purchase_order_item,material_request_item FROM `tabPurchase Order Source Allocation`
				WHERE material_request_item IN %(rows)s {lock_sql})
		) src JOIN `tabPurchase Order Item` i ON i.name=src.item_row JOIN `tabPurchase Order` p ON p.name=i.parent
		LEFT JOIN `tabPurchase Order Source Allocation` a ON a.parent=p.name AND a.purchase_order_item=i.name
			AND a.material_request_item=src.request_row
			AND (%(comparison)s IS NULL OR a.purchase_comparison=%(comparison)s)
		WHERE p.docstatus<2 AND p.name!=%(exclude)s
		AND (%(comparison)s IS NULL OR a.name IS NOT NULL)
		GROUP BY src.request_row,p.name,i.name {batch_column}
		ORDER BY src.request_row,p.name,i.name {batch_column} {lock_sql}""",
		{"rows": tuple(request_rows), "exclude": exclude or "", "comparison": comparison_name},
		as_dict=True,
	)


def sync_submitted_qty(item, orders):
	"""Keep the request's ordered quantity aligned with effective stock coverage."""
	qty = sum(flt(r.stock_qty) for r in orders if r.docstatus == 1)
	if abs(flt(item.ordered_qty) - qty) <= EPSILON:
		return False
	frappe.db.set_value("Material Request Item", item.name, "ordered_qty", qty, update_modified=False)
	return True


class SupplyPurchaseOrderMixin:
	def check_if_latest(self):
		if (
			self.get("custom_source_allocations") or any(row.get("material_request_item") for row in self.items)
		) and supply_setup.enabled(self.company):
			lock_company(self.company)
		return super().check_if_latest()

	def update_billing_percentage(self, update_modified=True):
		super().update_billing_percentage(update_modified=update_modified)
		# Update Items recalculates the received percentage before updating billing.
		sync_purchase_order_flow(self)

	def _sync_supply_requests(self):
		links = {
			r.material_request_item
			for r in (*self.items, *(self.get("custom_source_allocations") or []))
			if r.material_request_item
		}
		if not links or not frappe.get_meta("Material Request").has_field("custom_aki_supply_demand"):
			return set()
		rows = frappe.db.sql(
			"""SELECT i.name,i.parent,i.ordered_qty FROM `tabMaterial Request Item` i
			JOIN `tabMaterial Request` m ON m.name=i.parent WHERE i.name IN %s
			AND (COALESCE(m.custom_aki_supply_demand,'')!='' OR m.custom_production_shortage_request=1)
			ORDER BY i.parent,i.name FOR UPDATE""",
			(tuple(links),),
			as_dict=True,
		)
		orders = defaultdict(list)
		for po in orders_by_request([r.name for r in rows], lock=True):
			orders[po.request_row].append(po)
		return {r.parent for r in rows if sync_submitted_qty(r, orders[r.name])}

	def _update_children(self, args, update_modified):
		super()._update_children(args, update_modified)
		if args["target_dt"] == "Material Request Item" and args["target_field"] == "ordered_qty":
			# The native percentage update and over-order check run immediately after this step.
			self._sync_supply_requests()
		elif args["target_dt"] == "Sales Order Item" and args["target_field"] == "ordered_qty":
			self._sync_supply_sales_rows()

	def _sync_supply_sales_rows(self):
		lines = {r.sales_order_item for r in self.items if r.sales_order_item}
		if not lines or not frappe.get_meta("Sales Order").has_field("custom_aki_plan_supply"):
			return
		rows = frappe.db.sql(
			"""SELECT s.name,s.ordered_qty,COALESCE(SUM(CASE WHEN p.status='Closed'
				AND COALESCE(m.custom_aki_supply_demand,'')!=''
				THEN LEAST(i.stock_qty,GREATEST(i.received_qty,0)*i.conversion_factor)
				ELSE i.stock_qty END),0) effective_qty
			FROM `tabSales Order Item` s JOIN `tabSales Order` so ON so.name=s.parent
			LEFT JOIN `tabPurchase Order Item` i ON i.sales_order_item=s.name AND i.docstatus=1
			LEFT JOIN `tabPurchase Order` p ON p.name=i.parent
			LEFT JOIN `tabMaterial Request` m ON m.name=i.material_request
			WHERE s.name IN %s AND so.custom_aki_plan_supply=1 GROUP BY s.name FOR UPDATE""",
			(tuple(lines),),
			as_dict=True,
		)
		for r in rows:
			if abs(flt(r.ordered_qty) - flt(r.effective_qty)) > EPSILON:
				frappe.db.set_value(
					"Sales Order Item", r.name, "ordered_qty", r.effective_qty, update_modified=False
				)

	def update_status(self, status):
		was_closed = self.status == "Closed"
		if (
			was_closed != (status == "Closed")
			and supply_setup.enabled(self.company)
			and any(r.material_request for r in (*self.items, *(self.get("custom_source_allocations") or [])))
		):
			lock_company(self.company)
		if was_closed and status != "Closed":
			validate_order(self)
		super().update_status(status)
		if was_closed != (self.status == "Closed"):
			self._sync_supply_sales_rows()
			requests = self._sync_supply_requests()
			if was_closed and requests:
				self.validate_qty()
			for request in requests:
				update_request_progress(request)


def update_request_progress(name):
	mr = frappe.get_doc("Material Request", name)
	mr._update_percent_field(
		dict(
			name=name,
			target_parent_dt=mr.doctype,
			target_dt="Material Request Item",
			target_ref_field="stock_qty",
			target_field="ordered_qty",
			target_parent_field="per_ordered",
		)
	)
	mr.update_requested_qty()


def active_request(mr, *, skip_inactive=False):
	d = frappe.get_doc("AKI Supply Demand", mr.custom_aki_supply_demand, for_update=True)
	order = frappe.get_doc("Sales Order", d.sales_order, for_update=True)
	if (
		d.status == "Released"
		or order.docstatus != 1
		or order.status in ("Closed", "Cancelled", "On Hold")
		or order.get("custom_aki_fulfilment_paused")
		or not order.get("custom_aki_plan_supply")
	):
		if skip_inactive:
			return None
		frappe.throw(_("The source demand is inactive. Review its linked documents."))
	if d.work_order:
		state = frappe.db.get_value(
			"Work Order", d.work_order, ["docstatus", "status"], as_dict=True, for_update=True
		)
		if not state or state.docstatus == 2 or state.status in ("Closed", "Stopped", "Completed"):
			if skip_inactive:
				return None
			frappe.throw(_("The source demand is inactive. Review its linked documents."))
	if not matches_demand(mr, d):
		frappe.throw(_("The request no longer matches its source material and warehouse."))
	return d


def validate_order(doc, method=None):
	if not supply_setup.enabled(doc.company):
		return
	amounts = defaultdict(float)
	shares = defaultdict(list)
	for allocation in doc.get("custom_source_allocations") or []:
		if allocation.material_request_item:
			shares[allocation.purchase_order_item].append(allocation)
	for r in doc.items:
		factor = flt(r.conversion_factor) or 1
		split = shares.get(r.name, [])
		if r.material_request_item and all(s.material_request_item == r.material_request_item for s in split):
			amounts[r.material_request_item] += flt(r.qty) * factor
		else:
			for s in split:
				amounts[s.material_request_item] += flt(s.qty) * factor
	if not amounts:
		return
	requests = frappe.db.sql(
		"""SELECT i.name,i.parent FROM `tabMaterial Request Item` i
		JOIN `tabMaterial Request` mr ON mr.name=i.parent WHERE i.name IN %s
		AND COALESCE(mr.custom_aki_supply_demand,'')!='' ORDER BY i.parent,i.name""",
		(tuple(amounts),),
		as_dict=True,
	)
	if requests:
		lock_company(doc.company)
	for r in requests:
		mr = frappe.get_doc("Material Request", r.parent, for_update=True)
		demand = active_request(mr)
		allowed = max(flt(mr.items[0].stock_qty) - excess_supply(demand), 0)
		if (
			amounts[r.name] + sum(flt(p.stock_qty) for p in ordered_rows(r.name, doc.name))
			> allowed + EPSILON
		):
			frappe.throw(_("Existing purchase orders already cover this request quantity."))


@retry_job
def process_request(material_request, confirmed_by=None, comparison_name=None):
	from client_akivision.utils.automatic_delivery import service_user
	from client_akivision.utils.auto_draft_read import notify_follow_up

	company = frappe.db.get_value("Material Request", material_request, "company")
	if not supply_setup.enabled(company):
		return []
	with service_user(company):
		# The notification is sent only when the worker commits the result.
		notify_follow_up("Material Request", material_request)
		buyer = confirmed_by or frappe.db.get_value("Material Request", material_request, "modified_by")
		creator_scope = _creator_scope()
		if (
			buyer
			and buyer not in (frappe.session.user, "Guest")
			and _active_user(buyer)
			and frappe.has_permission("Purchase Order", "create", user=buyer)
			and frappe.has_permission("Material Request", "read", doc=material_request, user=buyer)
			and (not creator_scope or (
				access_policy.can_view_costs(buyer) and frappe.has_permission("Purchase Order", "submit", user=buyer)
			))
		):
			frappe.set_user(buyer)
			return handle_request(material_request, comparison_name=comparison_name)
		if creator_scope:
			return handle_request(material_request, comparison_name=comparison_name, creator_confirmation=buyer or "")
		return handle_request(material_request, comparison_name=comparison_name)


def _creator_scope():
	return access_policy.enabled() and access_policy.settings().procurement_scope == "Creator"


def _active_user(user):
	return user and frappe.db.exists("User", {"name": user, "enabled": 1, "user_type": "System User"})


def _can_receive_draft(user, request, supplier):
	return (
		_active_user(user) and frappe.has_permission("Purchase Order", "create", user=user)
		and frappe.has_permission("Purchase Order", "submit", user=user)
		and request.has_permission("read", user=user)
		and frappe.has_permission("Supplier", "read", doc=supplier, user=user)
		and access_policy.matches("Supplier", supplier, user, "write")
	)


def _draft_owner(request, supplier, confirmer):
	responsible = frappe.db.get_value("Supplier", supplier, "custom_responsible_buyer")
	# Prefer a supplier's buyer when the service account was itself the confirmer.
	buyers = (responsible, confirmer) if confirmer == frappe.session.user else (confirmer, responsible)
	for user in buyers:
		if _can_receive_draft(user, request, supplier):
			return user
	frappe.throw(_("Assign a buyer who can access the supplier and submit purchase orders for this request."))


def _set_draft_owner(order, buyer):
	if order.owner != buyer:
		order.owner = buyer
		frappe.db.set_value("Purchase Order", order.name, "owner", buyer)
	if not all(order.has_permission(action, user=buyer) for action in ("read", "write", "submit")):
		frappe.throw(_("The buyer cannot access or submit this purchase draft."), frappe.PermissionError)


def _claimable_purchase_draft(request, *, lock=False):
	if not (
		_creator_scope() and request.docstatus == 1 and request.material_request_type == "Purchase"
		and request.status not in ("Stopped", "Cancelled") and request.get(supply_setup.SUPPLY_DEMAND_FIELD)
		and request.has_permission("read")
	):
		return None
	user = frappe.session.user
	service = frappe.get_cached_value("Company", request.company, "custom_aki_fulfilment_user")
	if not service or service == user:
		return None
	candidates = orders_by_request([row.name for row in request.items], lock=lock)
	drafts = {row.name for row in candidates if row.docstatus == 0 and row.status not in ("Closed", "On Hold")}
	for name in sorted(drafts):
		order = frappe.get_doc("Purchase Order", name, for_update=lock)
		if not (
			order.docstatus == 0 and order.status not in ("Closed", "On Hold")
			and order.company == request.company and order.owner == service
			and order.get(DRAFT_REVISION) and order.get("custom_supplier_consolidation")
			and frappe.db.get_value("Supplier", order.supplier, "custom_responsible_buyer", for_update=lock) == user
			and _can_receive_draft(user, request, order.supplier)
		):
			continue
		allocations = order.get("custom_source_allocations") or []
		if not allocations or {row.purchase_order_item for row in allocations} != {row.name for row in order.items}:
			continue
		source_rows = {(row.material_request, row.material_request_item) for row in allocations}
		source_names = {row.material_request for row in allocations}
		if not all(source_names) or not any((request.name, row.name) in source_rows for row in request.items):
			continue
		requests = [frappe.get_doc("Material Request", source) for source in sorted(source_names)]
		allowed_rows = {
			(source.name, row.name)
			for source in requests if source.company == order.company and source.has_permission("read")
			for row in source.items
		}
		if source_rows <= allowed_rows:
			return order


def can_claim_purchase_draft(request):
	return bool(_claimable_purchase_draft(request))


@frappe.whitelist(methods=["POST"])
def claim_purchase_draft(material_request: str):
	from client_akivision.utils.auto_draft_read import draft_changed

	request = frappe.get_doc("Material Request", material_request)
	request.check_permission("read")
	lock_company(request.company)
	request = frappe.get_doc("Material Request", material_request, for_update=True)
	order = _claimable_purchase_draft(request, lock=True)
	if not order:
		frappe.throw(_("No generated purchase draft is available for this buyer. Refresh the fulfilment tasks."))
	_set_draft_owner(order, frappe.session.user)
	order.add_comment("Comment", _("The responsible buyer took ownership of the generated purchase draft."))
	draft_changed(order)
	return order.name


def handle_request(name, selected_supplier=None, requested_stock_qty=None, comparison_name=None, *, creator_confirmation=None):
	frappe.has_permission("Purchase Order", "create", throw=True)
	company = frappe.db.get_value("Material Request", name, "company")
	lock_company(company)
	mr = frappe.get_doc("Material Request", name, for_update=True)
	mr.check_permission("read")
	if not (
		mr.get("custom_aki_supply_demand")
		and supply_setup.enabled(company)
		and mr.docstatus == 1
		and mr.material_request_type == "Purchase"
		and mr.status not in ("Stopped", "Cancelled")
	):
		return []
	d = active_request(mr, skip_inactive=not selected_supplier)
	if not d:
		return []
	source = mr.items[0]
	existing = ordered_rows(source.name)
	batch_orders = None
	if comparison_name:
		batch_orders = ordered_rows(source.name, comparison_name=comparison_name) if existing else []
	names = sorted(
		{
			p.name
			for p in (existing if batch_orders is None else batch_orders)
			if p.status != "Closed"
			and (not selected_supplier or p.supplier == selected_supplier)
			and frappe.has_permission("Purchase Order", "read", doc=p.name)
		}
	)
	remaining = flt(source.stock_qty) - sum(flt(r.stock_qty) for r in existing)
	if remaining <= EPSILON:
		if d.buying_note:
			from client_akivision.utils.supply_planning import clear_resolved_note

			clear_resolved_note(d)
			if not d.buying_note:
				record_buying_note(d, "")
		return names
	previous = frappe.flags.aki_buying_supply
	frappe.flags.aki_buying_supply = True
	try:
		frappe.db.savepoint("aki_supply_buying")
		try:
			if d.status == "Review" or excess_supply(d) > EPSILON:
				frappe.throw(
					_(
						d.reason
						or "Existing supply exceeds the outstanding demand. Review the linked documents."
					)
				)
			if sync_submitted_qty(source, existing):
				update_request_progress(mr.name)
			comp = purchase_confirmation(mr, comparison_name)
			supplier = (
				selected_supplier or comp.get("custom_preferred_supplier") or mr.custom_preferred_supplier
			)
			if comparison_name and not supplier:
				selected = {r.supplier for r in comp.rows if r.selected}
				supplier = next(iter(selected)) if len(selected) == 1 else None
			batch = purchase_batch_qty(comp, source, supplier, remaining, requested_stock_qty, batch_orders)
			if batch <= EPSILON:
				return names
			owner = _draft_owner(mr, supplier, creator_confirmation) if creator_confirmation is not None else None
			po = priced_draft(mr, source, batch, supplier, comp, owner=owner)
		except (frappe.ValidationError, frappe.PermissionError) as exc:
			frappe.db.rollback(save_point="aki_supply_buying")
			if selected_supplier:
				raise
			note = frappe.utils.strip_html(str(exc))
			record_buying_note(d, note)
			return names
		record_buying_note(d, "")
		from client_akivision.utils.supply_events import enqueue_order

		enqueue_order(d.sales_order)
		return sorted({*names, po.name})
	finally:
		frappe.flags.aki_buying_supply = previous


def record_buying_note(d, note):
	from client_akivision.utils.supply_planning import sync_review

	d.db_set("buying_note", note, update_modified=False)
	sync_review(d)


def purchase_batch_qty(comp, source, supplier, remaining, requested, batch_orders):
	if not supplier:
		frappe.throw(_("Confirm a supplier on the request or supplier comparison."))
	chosen = next((r for r in comp.rows if r.supplier == supplier and r.item_code == source.item_code), None)
	if chosen:
		unit = next((r.uom for r in comp.items if r.item_code == source.item_code), None)
		if unit not in (source.stock_uom, source.uom):
			frappe.throw(_("The comparison unit does not match the purchase request."))
		confirmed = flt(chosen.order_qty) * (1 if unit == source.stock_uom else flt(source.conversion_factor))
		if confirmed <= EPSILON:
			frappe.throw(_("Order quantity must be greater than zero."))
		if comp.status == "PO Created":
			orders = (
				batch_orders
				if batch_orders is not None
				else ordered_rows(source.name, comparison_name=comp.name)
			)
			covered = sum(flt(r.stock_qty) for r in orders)
			if covered >= confirmed - EPSILON or any(r.status != "Closed" for r in orders):
				return 0  # Preserve a buyer's edit to an open draft, including a replacement draft.
			if not frappe.db.sql(
				"""SELECT 1 FROM `tabPurchase Order Source Allocation` a JOIN `tabPurchase Order` p ON p.name=a.parent
				JOIN `tabPurchase Order Item` i ON i.name=a.purchase_order_item
				WHERE a.material_request_item=%s AND a.purchase_comparison=%s
				AND (p.docstatus=2 OR (p.status='Closed' AND i.received_qty<i.qty)) LIMIT 1 FOR UPDATE""",
				(source.name, comp.name),
			):
				return 0
			return min(remaining, max(confirmed - covered, 0))
		if requested is None and confirmed > remaining + EPSILON:
			frappe.throw(
				_("The supplier quantity or price break differs from the shortage. Review purchasing terms.")
			)
		remaining = min(remaining, confirmed)
	elif comp.rows or comp.status == "PO Created" or requested is not None:
		frappe.throw(_("A valid supplier price is required for this purchase request."))
	if requested is None:
		return remaining
	if not EPSILON < requested <= remaining + EPSILON:
		frappe.throw(_("Existing purchase orders already cover this request quantity."))
	return min(requested, remaining)


def purchase_confirmation(mr, name):
	if not name:
		# A late MR/price job may replace a closed batch, but cannot authorize a second batch.
		filters = {"material_request": mr.name, "docstatus": ["<", 2]}
		name = frappe.db.get_value(
			"Purchase Comparison",
			{**filters, "status": "PO Created"},
			"name",
			order_by="creation desc,name desc",
			for_update=True,
		)
		name = name or comparison.create_from_material_request(mr.name)
	comp = frappe.get_doc("Purchase Comparison", name, for_update=True)
	comp.check_permission("write")
	if comp.material_request != mr.name or comp.docstatus == 2:
		frappe.throw(_("Refresh the supply plan before selecting a source."))
	return comp


def priced_draft(mr, source, remaining, supplier, confirmation, *, owner=None):
	from erpnext.stock.doctype.material_request.material_request import make_purchase_order

	frappe.get_doc("Supplier", supplier).check_permission("read")
	if not source.schedule_date or getdate(source.schedule_date) < getdate(nowdate()):
		frappe.throw(_("Confirm a current delivery date on the purchase request."))
	# Re-price the actual uncovered quantity. Saved suggestions may be expired or for a different tier.
	# Keep the original confirmed quantity when re-pricing an unreceived replacement.
	completed = confirmation.status == "PO Created"
	comp = frappe.copy_doc(confirmation) if completed else confirmation
	comp.date = nowdate()
	comp.set("items", [])
	factor = flt(source.conversion_factor) or 1
	comp.append(
		"items",
		dict(
			item_code=source.item_code,
			item_name=source.item_name,
			qty=remaining / factor,
			uom=source.uom or source.stock_uom,
			warehouse=source.warehouse,
			material_request_item=source.name,
		),
	)
	comparison.run_comparison(comp, for_supply_plan=True)
	price = next((r for r in comp.rows if r.supplier == supplier), None)
	if (
		not price
		or not price.price_source
		or price.recommended_rate is None
		or flt(price.recommended_rate) <= 0
		or (price.quote_valid_till and getdate(price.quote_valid_till) < getdate(nowdate()))
	):
		frappe.throw(_("A valid supplier price is required for this purchase request."))
	if price.supplier_quotation and not frappe.db.exists(
		"Supplier Quotation",
		{"name": price.supplier_quotation, "supplier": supplier, "company": mr.company, "docstatus": 1},
	):
		frappe.throw(_("A valid supplier price is required for this purchase request."))
	if abs(flt(price.recommended_qty) * factor - remaining) > EPSILON:
		frappe.throw(
			_("The supplier quantity or price break differs from the shortage. Review purchasing terms.")
		)
	for r in comp.rows:
		r.selected = int(r.name == price.name) if r.name and price.name else int(r is price)
	comp.custom_preferred_supplier = supplier
	if not completed:
		comp.save()
	po = frappe.new_doc("Purchase Order")
	from erpnext.accounts.party import get_party_details

	currency = frappe.get_cached_value("Company", mr.company, "default_currency")
	party = get_party_details(
		party=supplier,
		party_type="Supplier",
		company=mr.company,
		posting_date=nowdate(),
		doctype="Purchase Order",
		currency=currency,
	)
	po.update({k: v for k, v in party.items() if po.meta.has_field(k) and v is not None})
	po.update(
		dict(
			company=mr.company,
			supplier=supplier,
			custom_supplier_consolidation=1,
			currency=frappe.get_cached_value("Supplier", supplier, "default_currency") or currency,
		)
	)
	po = make_purchase_order(mr.name, target_doc=po, args={"filtered_children": [source.name]})
	row = po.items[0]
	if po.currency != currency:
		frappe.throw(_("Confirm the supplier price in the purchase order currency."))
	row.qty = remaining / (flt(row.conversion_factor) or 1)
	row.rate = flt(price.recommended_rate) * (flt(row.conversion_factor) or 1) / factor
	row.price_list_rate = row.rate
	row.schedule_date = source.schedule_date
	row.supplier_quotation = price.supplier_quotation
	po.calculate_taxes_and_totals()
	po.set_payment_schedule()
	target = compatible_draft(po, owner=owner)
	if target:
		row = target.append("items", row.as_dict(no_default_fields=True))
		po = target
	po.save()
	# The native mapper preserves the MR item and (for traded goods) the sales item.
	po.append(
		"custom_source_allocations",
		dict(
			purchase_order_item=row.name,
			material_request=mr.name,
			material_request_item=source.name,
			purchase_comparison=confirmation.name,
			work_order=mr.custom_layered_work_order,
			qty=row.qty,
		),
	)
	register_generated_draft(po)
	po.save()
	if owner:
		_set_draft_owner(po, owner)
	order_names = [n.strip() for n in (confirmation.purchase_orders or "").split(",") if n.strip()]
	confirmation.db_set(
		{"status": "PO Created", "purchase_orders": ", ".join(dict.fromkeys([*order_names, po.name]))}
	)
	return po


def compatible_draft(po, *, owner=None):
	filters = dict(
		company=po.company,
		supplier=po.supplier,
		currency=po.currency,
		docstatus=0,
		custom_supplier_consolidation=1,
		is_subcontracted=0,
	)
	if owner:
		filters["owner"] = owner
	for field in (
		"payment_terms_template",
		"taxes_and_charges",
		"project",
		"incoterm",
		"named_place",
		"tax_category",
		"supplier_address",
		"shipping_address",
		"billing_address",
		"tc_name",
	):
		filters[field] = po.get(field) or ["is", "not set"]
	while True:
		names = frappe.get_list(
			"Purchase Order", filters=filters, pluck="name", order_by="name", limit_page_length=20
		)
		for name in names:
			target = frappe.get_doc("Purchase Order", name, for_update=True)
			if target.docstatus == 0 and target.has_permission("write") and compatible_terms(target, po):
				return target
		if len(names) < 20:
			return None
		filters["name"] = [">", names[-1]]


def compatible_terms(left, right):
	existing_items = {r.item_code for r in left.items}
	if any(r.item_code in existing_items for r in right.items) and not frappe.db.get_single_value(
		"Buying Settings", "allow_multiple_items"
	):
		return False

	def taxes(doc):
		return [
			(r.charge_type, r.account_head, flt(r.rate), r.row_id, r.add_deduct_tax, r.included_in_print_rate)
			for r in doc.taxes
		]

	def payments(doc):
		return [
			(
				r.payment_term or "",
				flt(r.invoice_portion),
				getdate(r.due_date) if r.due_date else None,
				r.mode_of_payment or "",
				(r.discount_type, flt(r.discount), getdate(r.discount_date) if r.discount_date else None)
				if flt(r.discount)
				else None,
			)
			for r in doc.payment_schedule
		]

	return (
		flt(left.conversion_rate) == flt(right.conversion_rate)
		and (left.terms or "") == (right.terms or "")
		and (left.buying_price_list or "") == (right.buying_price_list or "")
		and payments(left) == payments(right)
		and not any(
			flt(doc.discount_amount) or flt(doc.additional_discount_percentage) for doc in (left, right)
		)
		and all(r.charge_type != "Actual" for doc in (left, right) for r in doc.taxes)
		and taxes(left) == taxes(right)
	)
