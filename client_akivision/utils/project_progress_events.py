"""Propagate downstream stock, inspection and invoicing changes after commit."""
from collections import defaultdict

import frappe
from pypika import Criterion

from client_akivision.utils import fulfilment_queue
from client_akivision.utils.project_business_progress import MODE
from client_akivision.utils.project_lifecycle import checks_enabled

REFRESH_PROJECT = "client_akivision.utils.project_business_progress.refresh_project"


def on_business_change(doc, method=None):
	if method == "on_update" and getattr(doc, "_action", None) == "submit":
		# Frappe invokes on_update and then on_submit in the same save.
		return
	targets = {(doc.doctype, doc.name)}
	for doctype, field in (("Purchase Order", "custom_purchase_order"), ("Work Order", "work_order"), ("Purchase Order", "purchase_order")):
		if doc.get(field):
			targets.add((doctype, doc.get(field)))
	order_items = set()
	for row in doc.get("items") or []:
		for doctype, field in (("Purchase Order", "purchase_order"), ("Sales Order", "sales_order"), ("Sales Order", "against_sales_order")):
			if row.get(field):
				targets.add((doctype, row.get(field)))
		if row.get("purchase_order_item"):
			order_items.add(row.purchase_order_item)
	if order_items:
		targets.update(("Purchase Order", name) for name in frappe.get_all(
			"Purchase Order Item", filters={"name": ["in", order_items]}, pluck="parent", distinct=True,
		) if name)
	projects = _linked_projects(targets)
	if not projects:
		return
	for progress in frappe.get_all("Project", filters={"name": ["in", projects], "custom_progress_mode": MODE},
		fields=["name", "company", "custom_check_progress_conditions"]):
		if checks_enabled(progress):
			fulfilment_queue.enqueue(REFRESH_PROJECT, project=progress.name, queue="default",
				coalesce_company=progress.company)


def _linked_projects(targets):
	names_by_type = defaultdict(set)
	for doctype, name in targets:
		names_by_type[doctype].add(name)

	def sources(table):
		return Criterion.any([
			(table.reference_doctype == doctype) & table.reference_name.isin(sorted(names))
			for doctype, names in sorted(names_by_type.items())
		])

	reference = frappe.qb.DocType("Project Progress Reference")
	item = frappe.qb.DocType("Project Progress Item")
	links = frappe.qb.from_(reference).select(reference.project, reference.reference_doctype,
		reference.reference_name).where(sources(reference))
	legacy = frappe.qb.from_(item).select(item.parent, item.reference_doctype,
		item.reference_name).where((item.parenttype == "Project") & sources(item))
	return {project for project, doctype, name in links.union_all(legacy).run()
		if project and (doctype, name) in targets}


def after_project_update(doc, method=None):
	if doc.get("custom_progress_mode") != MODE:
		return

	previous = doc.get_doc_before_save()
	# A switch to manual completion still needs to clear the old evidence results.
	if checks_enabled(doc) or (previous and checks_enabled(previous)):
		fulfilment_queue.enqueue(REFRESH_PROJECT, project=doc.name, queue="default",
			coalesce_company=doc.company)


def ensure_schema():
	from client_akivision.utils.project_progress import ensure_schema as ensure_progress
	ensure_progress()
	frappe.reload_doc("client_akivision", "page", "project_workbench", force=True)
	position_project_workbench()


def ensure_indexes():
	frappe.db.add_index("Project Progress Reference", ["reference_doctype", "reference_name"], "aki_progress_ref_source")
	frappe.db.add_index("Project Progress Reference", ["project", "progress_item"], "aki_progress_ref_project_item")
	frappe.db.add_index("Project Progress Item", ["reference_doctype", "reference_name", "parenttype"], "aki_progress_item_source")


def position_project_workbench():
	"""Keep the project workbench immediately below the sidebar home link."""
	if frappe.db.exists("Workspace Sidebar", "Projects"):
		doc = frappe.get_doc("Workspace Sidebar", "Projects")
		workbench = next((r for r in doc.items if r.get("link_to") == "project-workbench"), None)
		if workbench is None:
			workbench = doc.append("items", {"type": "Link", "label": "项目工作台", "link_type": "Page", "link_to": "project-workbench"})
		items = [r for r in doc.items if r is not workbench]
		home_index = next((i for i, r in enumerate(items) if r.get("link_type") == "Workspace" and r.get("link_to") == "Projects"), -1)
		items.insert(home_index + 1, workbench)
		for index, item in enumerate(items, 1):
			item.idx = index
		doc.set("items", items)
		doc.save(ignore_permissions=True)
