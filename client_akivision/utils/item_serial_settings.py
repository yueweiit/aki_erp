import frappe
from frappe import _
from frappe.utils import cint, cstr


def validate_item_serial_settings(doc, method=None):
	if not cint(doc.is_stock_item) or not cint(doc.has_serial_no):
		return

	previous = doc.get_doc_before_save()
	enabling_tracking = not previous or not (
		cint(previous.is_stock_item) and cint(previous.has_serial_no)
	)
	if enabling_tracking and not cint(
		frappe.db.get_single_value("Stock Settings", "enable_serial_and_batch_no_for_item", cache=False)
	):
		frappe.throw(_("Serial and Batch No for Item Disabled"))

	series = cstr(doc.serial_no_series)
	if not enabling_tracking and series == cstr(previous.serial_no_series):
		return

	# ERPNext generates serials from the stored expression without appending a counter.
	series = series.strip()
	if series and not any(part.startswith("#") for part in series.split(".")):
		frappe.throw(_("The serial number series must include a counter such as SN-.#####."))
	doc.serial_no_series = series or None
