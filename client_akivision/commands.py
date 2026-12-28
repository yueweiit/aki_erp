import click


@click.command("aki-fulfilment-worker")
@click.option("--quiet", is_flag=True, help="Show warnings and errors only.")
@click.option("--burst", is_flag=True, help="Exit once the short queue is empty.")
def fulfilment_worker(quiet, burst):
	"""Start a Frappe short worker with common fulfilment modules preloaded."""
	from frappe.utils.background_jobs import start_worker

	preload_fulfilment_modules()
	start_worker(queue="short", quiet=quiet, burst=burst)


def preload_fulfilment_modules():
	from importlib import import_module

	# Import Python modules before RQ forks. Each child still initializes its
	# own Frappe site, database transaction and user via execute_job.
	for path in (
		"erpnext.selling.doctype.sales_order.sales_order",
		"erpnext.stock.doctype.delivery_note.delivery_note",
		"erpnext.buying.doctype.purchase_order.purchase_order",
		"erpnext.stock.doctype.purchase_receipt.purchase_receipt",
		"erpnext.stock.doctype.quality_inspection.quality_inspection",
		"erpnext.manufacturing.doctype.work_order.work_order",
		"erpnext.stock.doctype.stock_entry.stock_entry",
		"client_akivision.utils.automatic_delivery",
		"client_akivision.utils.production_drafts",
		"client_akivision.utils.purchase_receiving_automation",
	):
		import_module(path)


commands = [fulfilment_worker]
