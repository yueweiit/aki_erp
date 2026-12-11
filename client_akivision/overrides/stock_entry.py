from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from client_akivision.utils.quality_release import (
	get_quarantine_warehouse,
	prepare_receipt,
	quarantine_receipt,
	receipt_destination,
	validate_receipt,
)


class QuarantineStockEntry(StockEntry):
	def add_to_stock_entry_detail(self, item_dict, bom_no=None):
		first_new_row = len(self.get("items") or [])
		super().add_to_stock_entry_detail(item_dict, bom_no=bom_no)
		if self.purpose == "Manufacture" and self.work_order:
			# Valuation and serial allocation read the generated row's destination.
			prepare_receipt(self, rows=self.items[first_new_row:])

	def _set_work_order_output_warehouse(self, args, existing_row=None):
		if self.work_order and self.purpose == "Manufacture" and quarantine_receipt(self):
			# get_items() rebuilds the output from the Work Order even after a user changes the target.
			default = get_quarantine_warehouse(self.company)
			target = self.to_warehouse or args.get("to_warehouse")
			target = receipt_destination(target, default, company=self.company)
			if existing_row is not None:
				target = receipt_destination(existing_row.t_warehouse, target, company=self.company)
			args["to_warehouse"] = target

	def add_finished_goods(self, args, item):
		self._set_work_order_output_warehouse(args)
		return super().add_finished_goods(args, item)

	def set_batchwise_finished_goods(self, args, item, existing_row=None):
		# Native allocation creates the bundle before add_finished_goods appends the row.
		self._set_work_order_output_warehouse(args, existing_row)
		return super().set_batchwise_finished_goods(args, item, existing_row=existing_row)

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
