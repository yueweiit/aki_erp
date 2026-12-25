import frappe
from erpnext.stock.doctype.stock_entry.stock_entry import StockEntry
from client_akivision.utils.quality_release import (
	get_quarantine_warehouse,
	prepare_receipt,
	quarantine_receipt,
	receipt_destination,
	validate_receipt,
)
from client_akivision.utils.stock_entry_types import is_work_order_return
from client_akivision.utils.stock_movement import set_classification


class QuarantineStockEntry(StockEntry):
	def check_if_latest(self):
		from client_akivision.utils.purchase_receiving_automation import lock_before_document_save
		from client_akivision.utils import supply_setup, supply_stock
		from client_akivision.utils.supply_transfer import LINK

		moves_claims = self.docstatus != 0 and (
			self.get("custom_quality_inspection") or any(row.get(LINK) for row in self.items)
		)
		if (self.work_order or moves_claims) and supply_setup.enabled(self.company):
			# Use the same lock as a production plan adjustment before validating any stock movement.
			supply_stock.lock_company(self.company)
		lock_before_document_save(self)
		return super().check_if_latest()

	def add_transfered_raw_materials_in_items(self):
		if self.is_new() and self.work_order and is_work_order_return(self):
			# ERPNext's Return Components factory starts with the user's default company.
			# Generate the rows, accounts and any serial/batch bundles in the work order's company.
			# Native return rows come from the original issue, so keep the same
			# BOM depth even if the site default is to expand subassemblies.
			self.company, self.use_multi_level_bom = frappe.get_cached_value(
				"Work Order", self.work_order, ["company", "use_multi_level_bom"]
			)
			set_classification(self)
		return super().add_transfered_raw_materials_in_items()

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
