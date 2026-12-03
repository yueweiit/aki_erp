from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from client_akivision.utils.quality_release import quarantine_receipt, validate_receipt


class QuarantineStockEntry(StockEntry):
	def update_cost_in_project(self):
		from client_akivision.utils.project_permissions import native_stock_project_costs
		with native_stock_project_costs(self):
			return super().update_cost_in_project()

	def validate_inspection(self):
		if quarantine_receipt(self):
			# Inspection is mandatory before release rather than before this held receipt.
			validate_receipt(self)
			return
		return super().validate_inspection()
