from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from client_akivision.utils.quality_release import quarantine_receipt, validate_receipt


class QuarantineStockEntry(StockEntry):
	def validate_inspection(self):
		if quarantine_receipt(self):
			# Inspection is mandatory before release rather than before this held receipt.
			validate_receipt(self)
			return
		return super().validate_inspection()
