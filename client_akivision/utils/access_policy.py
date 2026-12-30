"""AKI business responsibility policy. Native role/company permissions still apply.

Responsibility scoping is opt-in. Item maintenance and inventory valuation
have independent role requirements even when that scoping is disabled.
"""

import re

import frappe
from frappe import _
from frappe.utils.caching import request_cache

from client_akivision.utils import job_profiles as jobs, job_scope, quality_work_orders, sample_loan_access as samples

SETTINGS = "AKI Permission Settings"
ADMIN = "AKI Business Administrator"
COST = "AKI Cost Viewer"
INVENTORY_VALUE = "AKI Inventory Value Reader"
INVENTORY_VALUE_FIELDS = ("valuation_rate", "stock_value")
STOCK_READER = "AKI Stock Reader"
SALES_READER = "AKI Sales Order Reader"
MAINTAINER = "AKI Master Data Maintainer"
ITEM_MASTERS = {"Item", "Product List"}
CREATE_PRODUCT = "client_akivision.utils.item_product_identity.create_sales_product"
PRICE_ENTRY = "AKI Purchase Price Entry"
FINISHED_STOCK = "AKI Finished Stock Reader"
WAREHOUSE_SCOPE = "AKI Warehouse Scoped User"
READ = {None, "read", "select", "report", "export", "print", "email"}
MASTERS = {"Customer", "Supplier", "Item", "Item Group", "Brand", "UOM", "Warehouse", "Address", "Contact"}
SALES = {"Sales Order", "Quotation", "Delivery Note", "Sales Invoice", "Sample Loan Out"}
PURCHASE = {"Purchase Order", "Supplier Quotation", "Purchase Receipt", "Purchase Invoice",
	"Item Supplier Pricing Rule", "Supplier Quote Import", "Supplier Rating Record", "Sample Loan In",
	"Purchase Receiving Notice", "Purchase Quality Return"}
STOCK = {"Stock Entry": ("Stock Entry Detail", ("s_warehouse", "t_warehouse")),
	"Stock Reconciliation": ("Stock Reconciliation Item", ("warehouse",)),
	"Material Request": ("Material Request Item", ("warehouse",))}
COST_DOCUMENTS = {"GL Entry", "Payment Ledger Entry", "Journal Entry", "Payment Entry", "Account",
	"Product Cost Quotation", "Sales Order Cost Quote Snapshot", "Inventory Impairment",
	"Project Cost Detail", "Project Development Budget Detail", "Purchase Comparison"}
INTERNAL_LEDGERS = {"GL Entry", "Payment Ledger Entry"}
SCOPED = SALES | PURCHASE | set(STOCK) | {"Sample Loan Out Return", "Sample Loan In Return", "Customer", "Supplier", "Project", "Task", "Item Price", "Pricing Rule",
	"Bin", "Stock Ledger Entry", "Stock Reservation Entry", "Warehouse", "Work Order", "Job Card", "Quality Inspection", "Item", "Project Progress Reference"}


@request_cache
def _settings_schema_ready():
	return bool(frappe.db.exists("DocType", SETTINGS) and frappe.db.table_exists("AKI Finished Item Group"))


def settings():
	# Cache schema discovery only. Keep the native invalidation of policy settings.
	if not _settings_schema_ready():
		return frappe._dict(enabled=0)
	return frappe.get_cached_doc(SETTINGS)


def enabled():
	return bool(settings().get("enabled"))


def protect_amounts(user=None):
	"""Standard jobs always protect costs. Legacy sites may additionally scope manual roles."""
	return (enabled() or bool(jobs.assigned(user))) and not can_view_costs(user)


def roles(user=None):
	return set(frappe.get_roles(user or frappe.session.user))


def is_admin(user=None):
	return (user or frappe.session.user) == "Administrator" or ADMIN in roles(user)


def can_view_costs(user=None):
	return (user or frappe.session.user) == "Administrator" or COST in roles(user)


def can_view_inventory_value(user=None):
	"""Inventory is stricter than general costing, even with responsibility scoping off."""
	return is_admin(user) and can_view_costs(user)


def can_maintain_items(user=None):
	"""A management or sales role never substitutes for the master data job."""
	user = user or frappe.session.user
	return user == "Administrator" or MAINTAINER in roles(user)


def require_item_maintenance(doc=None, method=None, *args, **kwargs):
	if not can_maintain_items():
		frappe.throw(_("Contact the master data maintainer to add or change an item or product."), frappe.PermissionError)


def require_item_creation():
	require_item_maintenance()
	frappe.has_permission("Item", "create", throw=True)


def _stale_inventory_grant(user):
	# A derived field grant must never be sufficient on its own, including while
	# reconciling legacy users or after an out-of-band role change.
	return INVENTORY_VALUE in roles(user) and not can_view_inventory_value(user)


def require_costs():
	if not can_view_costs():
		frappe.throw(_("Cost access is required."), frappe.PermissionError)


def customer_condition(alias, user):
	return f"""EXISTS (SELECT 1 FROM `tabSales Person` sp JOIN `tabEmployee` emp ON emp.name=sp.employee
		WHERE sp.name={alias}.custom_responsible_sales_person AND sp.enabled=1 AND sp.is_group=0
		AND emp.status='Active' AND emp.user_id={frappe.db.escape(user)})"""


def supplier_condition(alias, user):
	if settings().get("procurement_scope") == "Supplier":
		return f"{alias}.custom_responsible_buyer={frappe.db.escape(user)}"
	u = frappe.db.escape(user)
	return f"({alias}.custom_responsible_buyer={u} OR (IFNULL({alias}.custom_responsible_buyer,'')='' AND {alias}.owner={u}))"


def finished_condition(alias):
	groups = [row.item_group for row in settings().get("finished_item_groups", []) if row.item_group]
	if not groups:
		return "1=0"
	values = ",".join(frappe.db.escape(group) for group in groups)
	return f"""EXISTS (SELECT 1 FROM `tabItem Group` fg JOIN `tabItem Group` ig
		ON ig.lft>=fg.lft AND ig.rgt<=fg.rgt WHERE fg.name IN ({values}) AND ig.name={alias}.item_group)"""


def warehouse_condition(alias, user, field="name"):
	if WAREHOUSE_SCOPE not in roles(user):
		return "1=1"  # Native Company/Warehouse User Permissions remain additional restrictions.
	return f"""EXISTS (SELECT 1 FROM `tabUser Permission` up JOIN `tabWarehouse` allowed ON allowed.name=up.for_value
		JOIN `tabWarehouse` target ON target.name={alias}.{field}
		WHERE up.user={frappe.db.escape(user)} AND up.allow='Warehouse'
		AND target.lft>=allowed.lft AND target.rgt<=allowed.rgt
		AND (COALESCE(up.hide_descendants,0)=0 OR target.name=allowed.name))"""


def is_warehouse_operator(user=None):
	return WAREHOUSE_SCOPE in roles(user) and bool(roles(user) & {"Stock User", "Stock Manager"})


def warehouse_rows_condition(child, alias, user, columns=("warehouse",)):
	checks = [f"(IFNULL(wi.{field},'')='' OR ({warehouse_condition('wi', user, field)}))" for field in columns]
	present = " OR ".join(f"IFNULL(wi.{field},'')!=''" for field in columns)
	return (f"EXISTS (SELECT 1 FROM `tab{child}` wi WHERE wi.parent={alias}.name AND ({present})) "
		f"AND NOT EXISTS (SELECT 1 FROM `tab{child}` wi WHERE wi.parent={alias}.name AND NOT ({' AND '.join(checks)}))")


def _direct_receiving_condition(doctype, alias, user):
	"""Without quarantine, scope unassigned receipts to the operator's available company warehouses."""
	if "AKI Warehouse Operator" not in roles(user) or not frappe.has_permission(
		"Purchase Receipt", "create", user=user
	):
		return "1=0"
	warehouses = frappe.qb.get_query("Warehouse", fields=["name", "company", "custom_aki_stock_state"],
		filters={"is_group": 0, "disabled": 0}, user=user, ignore_permissions=False)
	order = f"{alias}.name" if doctype == "Purchase Order" else f"{alias}.purchase_order"
	return f"""(COALESCE(receiving_company.custom_aki_quality_hold,0)=0 AND {alias}.docstatus=1
		AND EXISTS (SELECT 1 FROM ({warehouses.get_sql()}) dest
			WHERE dest.company={alias}.company AND COALESCE(NULLIF(dest.custom_aki_stock_state,''),'Available')='Available'
			AND ({warehouse_condition('dest', user)}))
		AND EXISTS (SELECT 1 FROM `tabPurchase Order` direct_po
			JOIN `tabPurchase Order Item` line ON line.parent=direct_po.name
			JOIN tabItem stock_item ON stock_item.name=line.item_code AND stock_item.is_stock_item=1
			WHERE direct_po.name={order} AND direct_po.company={alias}.company AND direct_po.supplier={alias}.supplier
			AND direct_po.docstatus=1 AND direct_po.status NOT IN ('Closed','On Hold','Cancelled')
			AND COALESCE(direct_po.is_subcontracted,0)=0 AND COALESCE(line.delivered_by_supplier,0)=0
			AND line.qty>COALESCE(line.received_qty,0)
			AND NOT EXISTS (SELECT 1 FROM `tabPurchase Order Item` fixed
				WHERE fixed.parent=direct_po.name AND IFNULL(fixed.warehouse,'')!='')))"""


def receiving_source_condition(doctype, alias, user, ptype="read"):
	"""Keep explicitly assigned sources scoped, even when the company permits direct receipt."""
	child = doctype + " Item"
	legacy = warehouse_rows_condition(child, alias, user)
	if not frappe.has_permission("Warehouse", "read", user=user):
		return legacy
	warehouses = frappe.qb.get_query("Warehouse", fields=["name", "company"], user=user,
		filters={"is_group": 0, "disabled": 0, "custom_aki_stock_state": "Quarantine"}, ignore_permissions=False)
	status = f"{alias}.docstatus=1" if doctype == "Purchase Order" else f"{alias}.docstatus<2"
	direct = _direct_receiving_condition(doctype, alias, user) if ptype in {None, "read", "select"} else "1=0"
	return f"""(({legacy}) OR ({status}
		AND EXISTS (SELECT 1 FROM `tab{child}` wi WHERE wi.parent={alias}.name AND wi.parenttype='{doctype}')
		AND NOT EXISTS (SELECT 1 FROM `tab{child}` wi WHERE wi.parent={alias}.name AND IFNULL(wi.warehouse,'')!='')
		AND EXISTS (SELECT 1 FROM tabCompany receiving_company WHERE receiving_company.name={alias}.company
			AND ((receiving_company.custom_aki_quality_hold=1
				AND EXISTS (SELECT 1 FROM ({warehouses.get_sql()}) permitted
					WHERE permitted.name=receiving_company.custom_aki_quarantine_warehouse
					AND permitted.company=receiving_company.name))
			OR {direct}))))"""


def operational_purchase_condition(doctype, alias, user, ptype):
	if is_warehouse_operator(user):
		if doctype in {"Purchase Order", "Purchase Receiving Notice"} and ptype in READ:
			return receiving_source_condition(doctype, alias, user, ptype)
		if doctype == "Purchase Receipt":
			return warehouse_rows_condition(doctype + " Item", alias, user)
	if "AKI Quality Operator" in roles(user) and doctype == "Purchase Receipt" and ptype in READ:
		return f"{alias}.docstatus=1 AND {alias}.custom_aki_quarantine_receipt=1"
	return None


def _inspection_receipt_scope(alias, user, *, require_receipt_read):
	from client_akivision.utils.auto_draft_read import _apply_document_read

	if not frappe.has_permission("Warehouse", "read", user=user):
		return "1=0"
	warehouses = frappe.qb.get_query("Warehouse", fields=["name", "company"], user=user, ignore_permissions=False)
	sources = []
	for doctype, child, warehouse, filters in (
		("Purchase Receipt", "Purchase Receipt Item", "warehouse", {"is_return": 0}),
		("Stock Entry", "Stock Entry Detail", "t_warehouse", {}),
	):
		if require_receipt_read and not frappe.has_permission(doctype, "read", user=user):
			continue
		receipts = frappe.qb.get_query(
			doctype, fields=["name", "company"],
			filters={**filters, "docstatus": 1, "custom_aki_quarantine_receipt": 1},
			user=user, ignore_permissions=not require_receipt_read,
		)
		if require_receipt_read:
			receipts = _apply_document_read(receipts, doctype, user)
		sources.append(f"""({alias}.reference_type={frappe.db.escape(doctype)}
			AND EXISTS (SELECT 1 FROM ({receipts.get_sql()}) permitted
			JOIN `tab{child}` ri ON ri.parent=permitted.name AND ri.parenttype={frappe.db.escape(doctype)}
			JOIN ({warehouses.get_sql()}) wh ON wh.name=ri.{warehouse} AND wh.company=permitted.company
			WHERE permitted.name={alias}.reference_name AND permitted.company={alias}.company
			  AND ri.name={alias}.custom_aki_source_row AND ri.item_code={alias}.item_code))""")
	return "(" + (" OR ".join(sources) or "1=0") + ")"


def _unclaimed_inspection_drafts(alias):
	from client_akivision.utils.purchase_receiving_automation import GENERATED

	if not frappe.db.has_column("Quality Inspection", GENERATED):
		return "1=0"
	return f"""({alias}.docstatus=0 AND {alias}.{GENERATED}=1
		AND NOT EXISTS (SELECT 1 FROM `tabToDo` todo WHERE todo.reference_type='Quality Inspection'
			AND todo.reference_name={alias}.name AND todo.status='Open'))"""


def _quality_stock_receipts(alias, user):
	quarantine = f"{alias}.docstatus=1 AND {alias}.custom_aki_quarantine_receipt=1"
	if WAREHOUSE_SCOPE not in roles(user):
		return quarantine
	return f"""({quarantine} AND EXISTS (
		SELECT 1 FROM `tabStock Entry Detail` receipt_row JOIN `tabWarehouse` wh ON wh.name=receipt_row.t_warehouse
		WHERE receipt_row.parent={alias}.name AND receipt_row.parenttype='Stock Entry'
		AND wh.company={alias}.company AND wh.custom_aki_stock_state='Quarantine'
		AND ({warehouse_condition('receipt_row', user, 't_warehouse')})))"""


def _direct_receiving_inspection(alias, user):
	# The direct-receipt button is on the submitted inspection, before a receipt exists.
	from client_akivision.utils.auto_draft_read import _apply_document_read

	if not frappe.has_permission("Purchase Order", "read", user=user):
		return "1=0"
	orders = frappe.qb.get_query("Purchase Order", fields=["name", "company", "supplier", "docstatus"], filters={"docstatus": 1},
		user=user, ignore_permissions=False)
	orders = _apply_document_read(orders, "Purchase Order", user)
	return f"""({alias}.inspection_type='Incoming' AND IFNULL({alias}.reference_name,'')=''
		AND EXISTS (SELECT 1 FROM ({orders.get_sql()}) src_po
			JOIN tabCompany receiving_company ON receiving_company.name=src_po.company
			WHERE src_po.name={alias}.custom_purchase_order AND src_po.company={alias}.company
			AND {_direct_receiving_condition('Purchase Order', 'src_po', user)}))"""


def condition(doctype, user=None, alias=None, ptype="read"):
	user = user or frappe.session.user
	scope = _condition(doctype, user, alias, ptype)
	if doctype == "Work Order" and quality_work_orders.applies(user, ptype):
		return quality_work_orders.read_condition(alias or "`tabWork Order`", user, ptype, scope)
	return scope


def _condition(doctype, user, alias, ptype):
	if doctype == "Bin" and _stale_inventory_grant(user):
		return "1=0"
	if user == "Administrator":
		return ""
	if doctype == "Supplier Quotation":
		profiles = jobs.assigned(user)
		if profiles and jobs.BUY not in profiles and not can_view_inventory_value(user):
			return job_scope.DENY
	if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", alias or "record"):
		frappe.throw(_("Invalid SQL table alias"))
	a = alias or f"`tab{doctype}`"
	if doctype in samples.DOCUMENTS:
		sample_scope = samples.condition(doctype, a, user, ptype)
		if sample_scope is not None and (
			not enabled() or sample_scope == job_scope.DENY or doctype in samples.RETURNS
			or is_admin(user) or (jobs.LEAD in jobs.assigned(user) and ptype in READ)
		):
			return sample_scope
	if not enabled():
		if doctype not in job_scope.SCOPED | COST_DOCUMENTS | {"Version", "Prepared Report"}:
			return ""
		profiles = jobs.assigned(user)
		if profiles and doctype in COST_DOCUMENTS | {"Version", "Prepared Report"} and not can_view_costs(user):
			return job_scope.DENY
		return job_scope.condition(doctype, a, user, profiles, ptype)
	u = frappe.db.escape(user)
	if doctype in {"Version", "Prepared Report"}:
		return "" if can_view_costs(user) and is_admin(user) else "1=0"
	if doctype in COST_DOCUMENTS:
		return "" if can_view_costs(user) else "1=0"
	if is_admin(user):
		return ""
	if doctype in {"Customer", "Supplier"} and MAINTAINER in roles(user):
		return ""
	if doctype == "Customer":
		return customer_condition(a, user)
	if doctype == "Supplier":
		if ptype in READ and is_warehouse_operator(user):
			return f"({supplier_condition(a, user)} OR EXISTS (SELECT 1 FROM `tabPurchase Order` po WHERE po.supplier={a}.name AND po.docstatus=1 AND ({receiving_source_condition('Purchase Order', 'po', user, ptype)})))"
		return supplier_condition(a, user)
	if doctype == "Item Supplier":
		return f"EXISTS (SELECT 1 FROM `tabSupplier` s WHERE s.name={a}.supplier AND ({supplier_condition('s', user)}))"
	if doctype == "Stock Reservation Entry":
		return warehouse_condition(a, user, "warehouse")
	if doctype == "Delivery Note":
		from client_akivision.utils import sales_warehouse

		if ptype in READ and WAREHOUSE_SCOPE in roles(user) and roles(user) & {"Stock User", "Stock Manager"}:
			allowed = f"NOT EXISTS (SELECT 1 FROM `tabDelivery Note Item` wi WHERE wi.parent={a}.name AND NOT ({warehouse_condition('wi', user, 'warehouse')}))"
			if sales_warehouse.configured() and sales_warehouse.has_warehouse_role(user):
				pending = sales_warehouse.draft_scope(a, user)
				return f"({pending}) OR (COALESCE({a}.{sales_warehouse.STATUS},'')!='Awaiting Warehouse' AND {allowed})"
			return allowed
		if ptype in {"write", "submit"} and sales_warehouse.has_warehouse_role(user):
			drafts = sales_warehouse.draft_scope(a, user, include_confirmed=True)
			return f"({drafts}) OR EXISTS (SELECT 1 FROM `tabCustomer` c WHERE c.name={a}.customer AND ({customer_condition('c', user)}))"
	if doctype in samples.RETURNS:
		parent, link = samples.RETURNS[doctype]
		source = condition(parent, user, "sl", ptype)
		return f"""EXISTS (SELECT 1 FROM `tab{parent}` sl
			WHERE sl.name={a}.{link} AND sl.company={a}.company AND ({source or '1=1'}))"""
	if doctype in samples.LOANS:
		def sample_party(row):
			customer = f"EXISTS (SELECT 1 FROM `tabCustomer` c WHERE c.name={row}.customer AND ({customer_condition('c', user)}))"
			supplier = (f"{a}.owner={u}" if settings().get("procurement_scope") == "Creator" else
				f"EXISTS (SELECT 1 FROM `tabSupplier` s WHERE s.name={row}.supplier AND ({supplier_condition('s', user)}))")
			return f"(({row}.customer IS NOT NULL AND {customer}) OR (IFNULL({row}.supplier,'')!='' AND {supplier}))"
		if doctype == "Sample Loan In":
			parties = sample_party(a)
			if WAREHOUSE_SCOPE in roles(user):
				parties += f" AND ({warehouse_rows_condition('Sample Loan In Item', a, user, ('loan_warehouse',))})"
			return f"({sample_scope}) AND ({parties})" if sample_scope else parties
		valid = sample_party("si")
		legacy = f"(IFNULL(si.customer,'')='' AND IFNULL(si.supplier,'')='' AND EXISTS (SELECT 1 FROM `tabCustomer` c WHERE c.name={a}.customer AND ({customer_condition('c',user)})))"
		parties = f"EXISTS (SELECT 1 FROM `tabSample Loan Out Item` si WHERE si.parent={a}.name) AND NOT EXISTS (SELECT 1 FROM `tabSample Loan Out Item` si WHERE si.parent={a}.name AND NOT ({valid} OR {legacy}))"
		if WAREHOUSE_SCOPE in roles(user):
			parties += f" AND ({warehouse_rows_condition('Sample Loan Out Item', a, user, ('source_warehouse','loan_warehouse'))})"
		return f"({sample_scope}) AND ({parties})" if sample_scope else parties
	if doctype in SALES:
		if doctype == "Sales Order" and ptype in READ and SALES_READER in roles(user):
			return ""
		field = "party_name" if doctype == "Quotation" else "customer"
		return f"EXISTS (SELECT 1 FROM `tabCustomer` c WHERE c.name={a}.{field} AND ({customer_condition('c', user)}))"
	if doctype in PURCHASE:
		operational = operational_purchase_condition(doctype, a, user, ptype)
		purchase = f"{a}.owner={u}" if settings().get("procurement_scope") == "Creator" else f"EXISTS (SELECT 1 FROM `tabSupplier` s WHERE s.name={a}.supplier AND ({supplier_condition('s', user)}))"
		if doctype == "Purchase Receiving Notice" and settings().get("procurement_scope") == "Creator":
			from client_akivision.utils.purchase_receiving_automation import GENERATED

			if frappe.db.has_column(doctype, GENERATED):
				purchase = f"""({purchase} OR ({a}.{GENERATED}=1 AND EXISTS
					(SELECT 1 FROM `tabPurchase Order` notice_order WHERE notice_order.name={a}.purchase_order
					AND notice_order.owner={u} AND notice_order.company={a}.company AND notice_order.supplier={a}.supplier)))"""
		if (doctype == "Purchase Receipt" and ptype in READ and settings().get("procurement_scope") == "Creator"
			and roles(user) & {"Purchase User", "Purchase Manager"}):
			from client_akivision.utils.purchase_receiving_automation import DIRECT_RECEIPT, GENERATED, direct_schema_ready

			if direct_schema_ready() and frappe.db.has_column(doctype, GENERATED):
				# The service creates the receipt. The creator of its one source order may track it.
				purchase = f"""({purchase} OR ({a}.{GENERATED}=1 AND {a}.is_return=0
					AND IFNULL({a}.custom_receiving_notice,'')='' AND EXISTS (
						SELECT 1 FROM `tabPurchase Order` receipt_order WHERE receipt_order.name={a}.custom_purchase_order
						AND receipt_order.{DIRECT_RECEIPT}=1 AND receipt_order.owner={u}
						AND receipt_order.company={a}.company AND receipt_order.supplier={a}.supplier)))"""
		if operational is not None:
			if is_warehouse_operator(user) and roles(user) & {"Purchase User", "Purchase Manager", PRICE_ENTRY}:
				return f"({purchase} OR ({operational}))"
			return operational
		return purchase
	if doctype in {"Item Price", "Pricing Rule"}:
		# Global selling lists and mixed-party pricing rules disclose other customers' amounts.
		return f"{a}.supplier IS NOT NULL AND {a}.supplier!='' AND " + (
			f"{a}.owner={u}" if settings().get("procurement_scope") == "Creator" else
			f"EXISTS (SELECT 1 FROM `tabSupplier` s WHERE s.name={a}.supplier AND ({supplier_condition('s', user)}))")
	if doctype == "Project":
		return f"""({a}.owner={u} OR {a}.custom_project_leader={u} OR EXISTS
			(SELECT 1 FROM `tabProject User` pu WHERE pu.parent={a}.name AND pu.parenttype='Project' AND pu.user={u}))"""
	if doctype in {"Task", "Project Progress Reference"}:
		pc = condition("Project", user, "p", ptype)
		return f"EXISTS (SELECT 1 FROM `tabProject` p WHERE p.name={a}.project AND ({pc}))"
	quality_stock_reader = doctype == "Stock Entry" and "AKI Quality Operator" in roles(user) and ptype in READ
	if quality_stock_reader and not roles(user) & {"Stock User", "Stock Manager", "Manufacturing User", "Manufacturing Manager"}:
		return _quality_stock_receipts(a, user)
	if doctype in STOCK and WAREHOUSE_SCOPE in roles(user):
		child, columns = STOCK[doctype]
		checks = [f"(IFNULL(st.{field},'')='' OR ({warehouse_condition('st', user, field)}))" for field in columns]
		stock_scope = f"NOT EXISTS (SELECT 1 FROM `tab{child}` st WHERE st.parent={a}.name AND NOT ({' AND '.join(checks)}))"
		if doctype == "Material Request" and not roles(user) & {"Purchase User", "Purchase Manager"}:
			# Empty destinations must not silently give every scoped warehouse user access.
			stock_scope += f""" AND ({a}.material_request_type!='Purchase' OR {a}.owner={u}
				OR EXISTS (SELECT 1 FROM `tabMaterial Request Item` mi WHERE mi.parent={a}.name AND IFNULL(mi.warehouse,'')!='')
				OR (EXISTS (SELECT 1 FROM `tabMaterial Request Source Detail` src WHERE src.parent={a}.name
					AND src.parenttype='Material Request' AND src.parentfield='custom_shortage_source_allocations')
					AND NOT EXISTS (SELECT 1 FROM `tabMaterial Request Source Detail` src WHERE src.parent={a}.name
						AND NOT ({warehouse_condition('src', user, 'warehouse')})))
				OR EXISTS (SELECT 1 FROM tabToDo todo WHERE todo.reference_type='Material Request'
					AND todo.reference_name={a}.name AND todo.allocated_to={u} AND todo.status='Open'))"""
		if quality_stock_reader:
			return f"({stock_scope} OR ({_quality_stock_receipts(a, user)}))"
		return stock_scope
	if doctype in {"Warehouse", "Bin", "Stock Ledger Entry"}:
		wc = warehouse_condition(a, user, "name" if doctype == "Warehouse" else "warehouse")
		if doctype != "Warehouse" and FINISHED_STOCK in roles(user):
			return f"({wc}) AND EXISTS (SELECT 1 FROM `tabItem` i WHERE i.name={a}.item_code AND ({finished_condition('i')}))"
		return wc
	if doctype == "Item" and FINISHED_STOCK in roles(user) and not can_maintain_items(user):
		return finished_condition(a)
	if doctype in {"Work Order", "Job Card", "Quality Inspection"}:
		# Ownership and explicit assignment are operational responsibility, not Manager roles.
		assignment = f"""({a}.owner={u} OR EXISTS (SELECT 1 FROM `tabToDo` todo WHERE todo.reference_type={frappe.db.escape(doctype)}
			AND todo.reference_name={a}.name AND todo.allocated_to={u} AND todo.status!='Cancelled'))"""
		if doctype in {"Work Order", "Job Card"}:
			pc = condition("Project", user, "p", ptype)
			return f"({assignment} OR EXISTS (SELECT 1 FROM `tabProject` p WHERE p.name={a}.project AND ({pc})))"
		if not frappe.db.has_column(doctype, "custom_aki_source_row"):
			return assignment
		source_scope = _inspection_receipt_scope(a, user, require_receipt_read=True)
		linked = f"(COALESCE({a}.custom_aki_source_row,'')!='' AND {a}.reference_type IN ('Purchase Receipt','Stock Entry'))"
		unclaimed = "1=0"
		if ptype in {None, "read", "select"} and "AKI Quality Operator" in roles(user):
			unclaimed = _unclaimed_inspection_drafts(a)
		quality = f"(({assignment} AND NOT {linked}) OR ({source_scope} AND ({assignment} OR {unclaimed})))"
		if is_warehouse_operator(user) and ptype in READ:
			warehouse_scope = _inspection_receipt_scope(a, user, require_receipt_read=False)
			if ptype in {None, "read", "select"} and "AKI Warehouse Operator" in roles(user):
				warehouse_scope = f"({warehouse_scope} OR {_direct_receiving_inspection(a, user)})"
			return f"({quality} OR ({a}.docstatus=1 AND {warehouse_scope}))"
		return quality
	return ""


def query_conditions(user=None, doctype=None):
	if doctype in {"Bin", "Warehouse"} and frappe.flags.get("aki_inventory_quantity_query") == (
		doctype, user or frappe.session.user,
	):
		# The inventory query applies its own company and item scope.
		return "1=0" if doctype == "Bin" and _stale_inventory_grant(user) else ""
	if doctype == "File" and samples.sales_only(user or frappe.session.user):
		# Native File lists filter by DocType. Limit attachments to the same individual loans.
		checks = []
		for dt in sorted(samples.DOCUMENTS):
			allowed = condition(dt, user, "sample_file") or "1=1"
			checks.append(f"""(COALESCE(`tabFile`.attached_to_doctype,'')!={frappe.db.escape(dt)}
				OR EXISTS (SELECT 1 FROM `tab{dt}` sample_file
					WHERE sample_file.name=`tabFile`.attached_to_name AND ({allowed})))""")
		return " AND ".join(checks)
	scope = condition(doctype, user)
	if (doctype in {"Sales Order", "Delivery Note"} and not frappe.flags.aki_dispatch_lookup
		and job_scope.mixed_sales(user)):
		price_scope = job_scope.sales_price_condition(doctype, f"`tab{doctype}`", user or frappe.session.user)
		return f"({scope}) AND ({price_scope})" if scope else price_scope
	return scope


def matches(doctype, name, user=None, ptype="read"):
	predicate = condition(doctype, user, "scoped", ptype)
	return not predicate or bool(frappe.db.sql(
		f"SELECT 1 FROM `tab{doctype}` scoped WHERE scoped.name=%s AND ({predicate}) LIMIT 1", (name,)))


def has_permission(doc, ptype=None, user=None, debug=False):
	if doc.doctype in ITEM_MASTERS and ptype in {"create", "write", "delete", "import"} and not can_maintain_items(user):
		return False
	if doc.doctype == "Bin" and _stale_inventory_grant(user):
		return False
	user = user or frappe.session.user
	if user == "Administrator":
		return True
	if doc.doctype == "Sales Order" and ptype in (None, "read") and frappe.flags.aki_warehouse_draft_source:
		from client_akivision.utils.sales_warehouse import is_draft_source_reader

		if is_draft_source_reader(doc, user):
			return True
	if not enabled() and doc.doctype not in job_scope.SCOPED | COST_DOCUMENTS | {"File", "Version", "Prepared Report"}:
		return True
	profiles = jobs.assigned(user)
	if (
		not enabled() and not profiles and doc.doctype not in samples.INBOUND | {"File"}
		and not (doc.doctype == "Work Order" and quality_work_orders.applies(user, ptype))
	):
		return True
	if ptype not in READ and doc.doctype in job_scope.read_only(profiles):
		return False
	if doc.doctype in COST_DOCUMENTS and not can_view_costs(user):
		return False
	if doc.doctype == "File" and doc.get("attached_to_doctype") in samples.DOCUMENTS:
		return bool(doc.get("attached_to_name") and matches(
			doc.attached_to_doctype, doc.attached_to_name, user, ptype
		))
	if ptype == "create" or doc.is_new():
		return not (enabled() and doc.doctype in MASTERS and settings().get("centralized_master_data")
			and not is_admin(user) and MAINTAINER not in roles(user))
	if doc.doctype == "Version":
		return can_view_costs(user) and matches(doc.ref_doctype, doc.docname, user)
	if doc.doctype == "File" and doc.get("attached_to_doctype"):
		if doc.attached_to_doctype == "Prepared Report" and not can_view_costs(user):
			return False
		if doc.get("attached_to_name") and doc.attached_to_doctype in SCOPED | job_scope.SCOPED | COST_DOCUMENTS:
			return matches(doc.attached_to_doctype, doc.attached_to_name, user)
	if doc.doctype in SCOPED | job_scope.SCOPED | COST_DOCUMENTS | {"Prepared Report"}:
		return matches(doc.doctype, doc.name, user, ptype)
	return True


def validate(doc, method=None):
	# Also covers legacy imports and synchronizers that save with ignore_permissions.
	if doc.doctype in ITEM_MASTERS or (doc.doctype == "Data Import" and doc.get("reference_doctype") in ITEM_MASTERS):
		require_item_maintenance()
	if doc.doctype == "DocShare" and doc.get("share_doctype") in job_scope.SCOPED | COST_DOCUMENTS:
		if doc.get("everyone") or (doc.get("user") and jobs.assigned(doc.user)):
			frappe.throw(_("Assign responsibility or a business role instead of sharing this document."), frappe.PermissionError)
	if doc.doctype in job_scope.SCOPED and frappe.session.user != "Administrator":
		job_scope.validate(doc, frappe.session.user, jobs.assigned())
	if not enabled():
		return
	if doc.doctype == "DocShare" and doc.get("share_doctype") in SCOPED | COST_DOCUMENTS:
		frappe.throw(_("Assign responsibility or a business role instead of sharing this document."), frappe.PermissionError)
	if frappe.session.user == "Administrator":
		return
	user = frappe.session.user
	if doc.doctype == "Delivery Note":
		from client_akivision.utils.sales_warehouse import can_handle_draft

		old = doc.get_doc_before_save()
		if old and can_handle_draft(old, user, include_confirmed=True):
			return  # The warehouse draft validator checks the source lines and warehouses.
	if doc.doctype in MASTERS and doc.is_new() and settings().get("centralized_master_data"):
		if not is_admin(user) and MAINTAINER not in roles(user):
			frappe.throw(_("Master data must be created by the designated maintainer."), frappe.PermissionError)
	# Native posting creates these ledger rows with a server-only permission flag.
	# Keep direct ledger reads/writes denied, and do not exempt financial vouchers.
	if doc.doctype in COST_DOCUMENTS and not (
		doc.doctype in INTERNAL_LEDGERS and doc.flags.ignore_permissions
	):
		require_costs()
	if is_admin(user):
		return
	if doc.doctype in SCOPED and not doc.is_new() and not matches(doc.doctype, doc.name, user, "write"):
		frappe.throw(_("This document is outside your responsibility scope."), frappe.PermissionError)
	# Validate the new target too: changing customer/supplier/project must not move a document out of scope.
	links = []
	if doc.doctype in ("Sample Loan In", "Sample Loan Out"):
		for row in ([doc] if doc.doctype == "Sample Loan In" else doc.get("items", [])):
			is_supplier = row.get("party_type") == "Supplier" or (not row.get("party_type") and row.get("supplier"))
			if is_supplier:
				links.append(("Supplier", row.get("supplier")))
			else:
				links.append(("Customer", row.get("customer") or doc.get("customer")))
	elif doc.doctype in SALES:
		links.append(("Customer", doc.get("party_name") if doc.doctype == "Quotation" else doc.get("customer")))
	if doc.doctype == "Purchase Receipt" and is_warehouse_operator(user):
		validate_warehouse_purchase_receipt(doc, user)
	elif doc.doctype in (PURCHASE - {"Sample Loan In"}) | {"Item Price", "Pricing Rule"}:
		links.append(("Supplier", doc.get("supplier")))
	if doc.doctype in {"Task", "Project Progress Reference"}:
		links.append(("Project", doc.get("project")))
	for dt, name in links:
		if not name or not matches(dt, name, user, "write"):
			frappe.throw(_("The linked party or project is outside your responsibility scope."), frappe.PermissionError)
	if doc.doctype in STOCK and WAREHOUSE_SCOPE in roles(user):
		if doc.doctype == "Material Request":
			for row in doc.get("custom_shortage_source_allocations") or []:
				if row.warehouse and not matches("Warehouse", row.warehouse, user):
					frappe.throw(_("You do not have permission to operate in this warehouse."), frappe.PermissionError)
		for row in doc.get("items") or []:
			for field in STOCK[doc.doctype][1]:
				if row.get(field) and not matches("Warehouse", row.get(field), user):
					frappe.throw(_("You do not have permission to operate in this warehouse."), frappe.PermissionError)
	if doc.doctype in {"Customer", "Supplier"}:
		field = "custom_responsible_sales_person" if doc.doctype == "Customer" else "custom_responsible_buyer"
		old = doc.get_doc_before_save()
		if old and old.get(field) != doc.get(field) and MAINTAINER not in roles(user):
			frappe.throw(_("Only an administrator or master data maintainer may transfer responsibility."), frappe.PermissionError)
		if doc.is_new() and MAINTAINER not in roles(user):
			if doc.doctype == "Customer":
				from client_akivision.utils.order_record_permissions import get_current_sales_person
				doc.set(field, get_current_sales_person(user))
				if not doc.get(field):
					frappe.throw(_("An active Sales Person linked to this user is required."))
			else:
				doc.set(field, user)
	if doc.doctype in {"Item Supplier Pricing Rule", "Item Price", "Pricing Rule"} and PRICE_ENTRY not in roles(user):
		frappe.throw(_("Purchase price entry access is required."), frappe.PermissionError)


def protect_cost_inputs(doc, method=None):
	"""Restore child cost inputs before controllers calculate authoritative values.

	Frappe skips child permlevel restoration when inserting a parent. BOM has its
	own pricing-basis-aware protection; other operational children need the same
	boundary for both new parents and rows added to an existing document.
	"""
	if doc.flags.ignore_permissions or doc.doctype == "BOM" or not doc.meta.get_table_fields():
		return
	if not protect_amounts():
		return
	from client_akivision.utils.access_policy_setup import LEVEL, operation_doctypes, protected_fields

	doctypes = operation_doctypes()
	if doc.doctype not in doctypes:
		return
	if enabled() and LEVEL in doc.get_permlevel_access("write"):
		return
	children = doc.get_all_children()
	if not children:
		return
	previous = doc.get_doc_before_save()
	old_rows = {(row.doctype, row.parentfield, row.name): row
		for row in previous.get_all_children()} if previous else {}
	defaults = {}
	for row in children:
		if row.doctype not in doctypes:
			continue
		fields = protected_fields(row.doctype)
		if row.doctype in {"Stock Entry Detail", "Stock Reconciliation Item"}:
			fields = fields | {field for field in ("set_basic_rate_manually", "allow_zero_valuation_rate")
				if row.meta.has_field(field)}
		if not fields:
			continue
		source = old_rows.get((row.doctype, row.parentfield, row.name))
		if source is None:
			if row.doctype not in defaults:
				defaults[row.doctype] = frappe.new_doc(row.doctype)
			source = defaults[row.doctype]
		for field in fields:
			row.set(field, source.get(field))


def before_request():
	if frappe.session.user in {"Administrator", "Guest"}:
		return
	form = frappe.form_dict
	path = getattr(getattr(frappe.local, "request", None), "path", "")
	cmd = form.get("cmd") or path.split("/method/")[-1]
	from client_akivision.utils import inventory_read_scope

	direct_method = path in {"", "/", f"/api/method/{cmd}", f"/api/v1/method/{cmd}", f"/api/v2/method/{cmd}"}
	if direct_method and cmd == "frappe.desk.query_report.run" and form.get("report_name") == inventory_read_scope.REPORT:
		form.filters = inventory_read_scope.company_inventory_report_filters(form.get("filters"))
	if cmd == "client_akivision.utils.access_policy_inventory.export_query":
		cmd = "frappe.desk.query_report.export_query"
	if cmd.startswith("frappe.desk.query_report.") and not can_view_inventory_value():
		# Never reuse prepared data or a saved custom layout with linked cost columns.
		report = form.get("report_name")
		if report == "Realtime Inventory":
			form.custom_columns = []
			if cmd == "frappe.desk.query_report.run":
				form.ignore_prepared_report = 1
				form.user = frappe.session.user
		elif isinstance(report, str) and report:
			# Frappe follows chains of saved custom reports when restoring columns.
			seen = set()
			while report and report not in seen:
				seen.add(report)
				report = frappe.db.get_value("Report", report, "reference_report", cache=True)
				if report == "Realtime Inventory":
					frappe.throw(_("Open the standard Realtime Inventory report."), frappe.PermissionError)
	if not enabled() and not protect_amounts():
		return
	if enabled() and not is_admin():
		# Only this RPC takes a new Item identifier. A caller-supplied cmd must
		# never reclassify a link on a different route, or inside nested args.
		creating_product = direct_method and cmd == CREATE_PRODUCT
		reading_inventory_tree = (
			direct_method and cmd == inventory_read_scope.WAREHOUSE_LEAVES
			and inventory_read_scope.can_view_company_inventory()
		)
		payloads = [form]
		if form.get("args"):
			args = frappe.parse_json(form.args) if isinstance(form.args, str) else form.args
			if isinstance(args, dict):
				payloads.append(args)
		for payload in payloads:
			links = [(dt, payload.get(field)) for field, dt in (("customer", "Customer"), ("supplier", "Supplier"),
				("project", "Project"), ("item_code", "Item"), ("warehouse", "Warehouse"),
				("s_warehouse", "Warehouse"), ("t_warehouse", "Warehouse"))]
			if payload.get("party_type") in {"Customer", "Supplier"}:
				links.append((payload.get("party_type"), payload.get("party")))
			for dt, name in links:
				if dt == "Item" and payload is form and creating_product:
					require_item_creation()
					continue
				if dt == "Warehouse" and name == form.get("warehouse") and reading_inventory_tree and payload is form:
					continue
				if name and not matches(dt, name):
					frappe.throw(_("The linked party or project is outside your responsibility scope."), frappe.PermissionError)
				if name and dt in {"Item", "Warehouse"}:
					frappe.has_permission(dt, "read", doc=name, throw=True)
	if not can_view_costs():
		if cmd == "erpnext.stock.utils.get_stock_balance":
			form.with_valuation_rate = False
		if cmd.startswith("china_finance.") or any(part in cmd for part in (
			".product_cost", ".purchase_average_cost.", ".estimated_material_cost.", ".china_cost_summary.", ".purchase_comparison.")):
			require_costs()
		# Reports may use raw SQL/prepared result files; do not infer safety from DocType roles.
		if cmd.startswith("frappe.desk.query_report.") and form.get("report_name") != "Realtime Inventory":
			frappe.throw(_("This report requires cost access. Use the scoped inventory or document list."), frappe.PermissionError)
		if cmd == "frappe.desk.query_report.run":
			form.ignore_prepared_report = 1
			form.user = frappe.session.user
		if form.get("print_format") not in (None, "", "Standard") or form.get("format") not in (None, "", "Standard"):
			frappe.throw(_("Only the standard permission-aware print format is available."), frappe.PermissionError)
	if not is_admin():
		# The dedicated timeout endpoints check the viewer role and select only
		# readable projects. Keep the broader aggregate restriction everywhere else.
		if (".operations_kpi" in cmd or ".business_form_overview." in cmd) and cmd not in {
			"client_akivision.client_akivision.api.operations_kpi.get_project_progress_timeout_data",
			"client_akivision.client_akivision.api.operations_kpi_export.export_project_progress_timeouts",
		}:
			frappe.throw(_("This aggregate endpoint requires business administrator access."), frappe.PermissionError)


def auth_guard():
	# Frappe before_request runs before API-key/OAuth authentication; enforce again afterwards.
	before_request()


def boot_session(bootinfo):
	bootinfo.aki_permission_policy = {"enabled": enabled(), "can_view_costs": can_view_costs()}
	if enabled() and settings().get("centralized_master_data") and not is_admin() and MAINTAINER not in roles():
		bootinfo.user.can_create = [dt for dt in bootinfo.user.can_create if dt not in MASTERS]


def validate_warehouse_purchase_receipt(doc, user):
	"""Receiving authority comes from scoped purchase rows, never supplier ownership."""
	if not doc.items:
		frappe.throw(_("Receipt items must belong to an accessible purchase order."), frappe.PermissionError)
	orders = {}
	for row in doc.items:
		if row.purchase_order not in orders:
			if not row.purchase_order:
				frappe.throw(_("Receipt items must belong to an accessible purchase order."), frappe.PermissionError)
			po = frappe.get_doc("Purchase Order", row.purchase_order)
			po.check_permission("read")
			orders[row.purchase_order] = po
		po = orders[row.purchase_order]
		source = next((r for r in po.items if r.name == row.purchase_order_item), None)
		if po.docstatus != 1 or po.company != doc.company or po.supplier != doc.supplier or not source or source.item_code != row.item_code:
			frappe.throw(_("Receipt items must belong to an accessible purchase order."), frappe.PermissionError)
		for warehouse in (row.warehouse, row.get("rejected_warehouse")):
			if warehouse and not matches("Warehouse", warehouse, user):
				frappe.throw(_("You do not have permission to operate in this warehouse."), frappe.PermissionError)


def preserve_receipt_prices(doc, method=None):
	if not protect_amounts() or is_admin() or not is_warehouse_operator() or can_view_purchase_prices():
		return
	validate_warehouse_purchase_receipt(doc, frappe.session.user)
	if doc.flags.pop("aki_receipt_prices_applied", False):
		return
	original = None
	if doc.get("is_return"):
		if not doc.get("return_against"):
			frappe.throw(_("Receipt items must belong to an accessible purchase order."), frappe.PermissionError)
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		financial = make_return_doc("Purchase Receipt", doc.return_against)
		original = frappe.get_doc("Purchase Receipt", doc.return_against)
		original.check_permission("read")
	else:
		financial = frappe.get_doc("Purchase Order", doc.items[0].purchase_order)
	apply_receipt_prices(doc, financial, original=original)


def apply_receipt_prices(doc, financial, *, original=None):
	"""Copy pricing inputs before the native receipt controller recomputes quantities and totals."""
	for field in ("currency", "conversion_rate", "buying_price_list", "price_list_currency", "plc_conversion_rate",
		"apply_discount_on", "additional_discount_percentage", "discount_amount", "taxes_and_charges",
		"tax_category", "shipping_rule"):
		if doc.meta.has_field(field):
			doc.set(field, financial.get(field))
	doc.set("taxes", [{df.fieldname: tax.get(df.fieldname) for df in tax.meta.fields
		if df.fieldtype not in {"Section Break", "Column Break", "Tab Break"}} for tax in financial.get("taxes", [])])
	sources = {r.name: r for r in financial.items}
	for row in doc.items:
		if original:
			source = next((r for r in original.items if r.name == row.get("purchase_receipt_item") and r.item_code == row.item_code), None)
			if not source:
				frappe.throw(_("Receipt items must belong to an accessible purchase order."), frappe.PermissionError)
		else:
			source = sources.get(row.purchase_order_item) or frappe.get_doc("Purchase Order Item", row.purchase_order_item)
		for field in ("rate", "price_list_rate", "base_price_list_rate", "discount_percentage", "discount_amount", "margin_type", "margin_rate_or_amount", "rate_with_margin"):
			if row.meta.has_field(field):
				row.set(field, source.get(field))


def can_view_purchase_prices(user=None):
	return can_view_costs(user) or bool(roles(user) & {"Purchase User", "Purchase Manager", PRICE_ENTRY})


def validate_stock_settings(doc, method=None):
	if enabled() and doc.get("auto_insert_price_list_rate_if_missing"):
		frappe.throw(_("Automatic generic Item Price creation is incompatible with responsibility-scoped pricing. Use the supplier price entry service instead."))
