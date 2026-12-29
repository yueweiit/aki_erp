"""Authoritative standard AKI job grants. Manual Frappe roles remain independent."""

from typing import NamedTuple

import frappe
from frappe import _

from client_akivision.utils.master_data_sidebar import SIDEBAR_NAME as MASTER

SALES = "AKI Sales"
LEAD = "AKI Sales Lead"
BUY = "AKI Purchasing"
WAREHOUSE = "AKI Warehouse"
PRODUCTION = "AKI Production"
QUALITY = "AKI Quality"
ENGINEERING = "AKI Engineering"
PROJECTS = "AKI Engineering Projects"
DATA = "AKI Master Data"
FINANCE = "AKI Finance"
GM = "AKI General Management"
MANAGERS = {FINANCE, GM}
ENGINEERS = {ENGINEERING, PROJECTS}
SELLERS = {SALES, LEAD}
PROJECT_READER = "AKI Project Reader"
SAMPLE_READER = "AKI Sample Loan Reader"
PRODUCTION_READER = "AKI Production Reader"
QUALITY_WORK_ORDER_READER = "AKI Quality Work Order Reader"
BOM_MAINTAINER = "AKI BOM Maintainer"


class Job(NamedTuple):
	roles: tuple[str, ...]
	modules: tuple[str, ...]
	operate: str
	view: str
	scope: str
	prices: str


def definitions(_=str):
	# Literal translations are evaluated in the administrator's language on form load.
	management = Job(
		("AKI Business Administrator", "AKI Cost Viewer", "Accounts Manager", "Sales User",
			"Purchase User", "Stock User", "Manufacturing User", "Projects Manager", "Quality Manager",
			"AKI Project Contributor", "BOM Cost Viewer", BOM_MAINTAINER),
		("Selling", "CRM", "Stock", "Projects", "Contacts", "Accounts", "Assets", "Buying", "China Finance",
			"Manufacturing", "Quality Management", "Subcontracting", "KPI Dashboard", MASTER),
		_("All business modules and delegated project actions"), _("All business documents"),
		_("Permitted companies"), _("Transaction prices and costs"))
	selling = ("Selling", "CRM", "Stock", "Projects", "Contacts")
	sales_roles = ("Sales User", "AKI Finished Stock Reader", "AKI Stock Reader", PROJECT_READER, SAMPLE_READER)
	project_roles = ("Projects User", "AKI Project Contributor")
	return {
		GM: management, FINANCE: management,
		SALES: Job(sales_roles, selling, _("Sales"), _("Finished goods and sample stock by model, assigned projects"),
			_("Own and team orders, own sample loans and returns"), _("Sales prices")),
		LEAD: Job((*sales_roles, "AKI Sales Order Reader"), selling, _("Sales"),
			_("All sales orders and deliveries, finished goods and sample stock by model, assigned projects"),
			_("All company sample loans and returns, edit only own sales orders and outgoing loans"), _("Sales prices")),
		BUY: Job(("Purchase User", "AKI Purchase Price Entry", "AKI Stock Reader", PROJECT_READER),
			("Buying", "Stock", "Projects", "Contacts", MASTER), _("Purchasing and suppliers"),
			_("Inventory quantities and assigned projects"), _("Shared within the company"), _("Purchase prices")),
		ENGINEERING: Job((*project_roles, PRODUCTION_READER, "AKI Stock Reader"),
			("Projects", "Manufacturing", "Stock"), _("Projects and tasks"),
			_("Inventory quantities, related production orders and BOMs"), _("Assigned projects"), _("No prices or costs")),
		PROJECTS: Job(project_roles, ("Projects",), _("Projects and tasks"), _("Assigned projects"),
			_("Assigned projects"), _("No prices or costs")),
		PRODUCTION: Job(("Manufacturing User", "AKI Stock Reader", "AKI Warehouse Scoped User", "AKI Production Operator"),
			("Manufacturing", "Stock"), _("Production, material issue and receipt"),
			_("Workshop inventory and related BOMs"), _("Assigned operating warehouses"), _("No prices or costs")),
		WAREHOUSE: Job(("Stock User", "AKI Warehouse Scoped User", "AKI Warehouse Operator"),
			("Stock", "Buying", MASTER), _("Warehouse operations"),
			_("Related orders, inspections and company inventory quantities"),
			_("Company inventory quantities and assigned operating warehouses"), _("No prices or costs")),
		QUALITY: Job(("Quality Manager", "AKI Quality Operator", QUALITY_WORK_ORDER_READER),
			("Quality Management",), _("Quality inspection"), _("Inspection sources and related work orders"),
			_("Shared within the company"), _("No prices or costs")),
		DATA: Job(("AKI Master Data Maintainer", BOM_MAINTAINER), (MASTER, "Stock", "Contacts"),
			_("Items, products, BOMs and master data"), _("Master data references"),
			_("Permitted companies"), _("No prices or costs")),
	}


def summaries():
	return {name: dict(operate=job.operate, view=job.view, scope=job.scope, prices=job.prices)
		for name, job in definitions(_).items()}


def invalidate(doc, method=None):
	if doc.doctype == "User":
		frappe.flags.get("aki_role_profiles", {}).pop(doc.name, None)


def assigned(user=None):
	user = user or frappe.session.user
	if not user or user in ("Administrator", "Guest"):
		return frozenset()
	cache = frappe.flags.setdefault("aki_role_profiles", {})
	if user not in cache:
		# Name the parent and type explicitly. Looking up User through its own permissions recurses.
		rows = frappe.get_all("User Role Profile", filters={"parenttype": "User", "parent": user},
			pluck="role_profile")
		cache[user] = frozenset(rows).intersection(STANDARD)
	return cache[user]


STANDARD = SELLERS | ENGINEERS | MANAGERS | {BUY, WAREHOUSE, QUALITY, DATA, PRODUCTION}
