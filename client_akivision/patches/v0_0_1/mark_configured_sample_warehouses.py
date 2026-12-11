import frappe

from client_akivision.utils import sample_loan_settings as settings


def execute():
	"""Enable per-warehouse sample storage and load the line-level sample number controls."""
	for doctype in (
		"aki_sample_unit",
		"sample_loan_in_item",
		"sample_loan_out_item",
		"sample_loan_in_return_item",
		"sample_loan_out_return_item",
	):
		frappe.reload_doc("client_akivision", "doctype", doctype, force=True)
	settings.ensure_schema()
	for company in frappe.get_all("Company", pluck="name"):
		settings.mark_previous_storage(company, settings.warehouses(company)[0])
	from frappe.translate import clear_cache

	clear_cache()
