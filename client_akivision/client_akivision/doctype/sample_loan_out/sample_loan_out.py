import re

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import today

from client_akivision.utils import sample_custody as custody, sample_loan_settings as settings


class SampleLoanOut(Document):
    def before_validate(self):
        if self.is_new() and self.name:
            self.contract_no = self.name

    def validate(self):
        self.set_defaults()
        custody.prepare_opening_balances(self)
        for row in self.items:
            self.set_item_customer_defaults(row)
            custody.sample_number(row)
        settings.prepare(self)
        settings.routing(self)
        self.validate_contract_no()
        if not (self.flags.aki_sample_history_import and self.docstatus == 0):
            custody.validate_lending(self)
        self.total_qty = sum(row.qty for row in self.items)

    def validate_contract_no(self):
        """New loan documents use the contract number as their permanent document ID."""
        if self.is_new() and not re.fullmatch(r"AKI\d{8}-\d{2,}", self.contract_no or ""):
            frappe.throw(
                _("合同号格式必须为 AKIYYYYMMDD-##，例如 AKI20220527-01。")
            )

    def set_defaults(self):
        if not self.company:
            self.company = frappe.defaults.get_user_default("Company")
        if not self.loan_date:
            self.loan_date = today()
        if not self.loaned_by:
            self.loaned_by = frappe.session.user

    def set_item_customer_defaults(self, row):
        """Carry legacy header values into rows while new documents use row-level data."""
        if not row.customer and not row.get("supplier") and self.customer:
            row.customer = self.customer
        if not row.loaned_by:
            row.loaned_by = self.loaned_by or frappe.session.user
        if not row.contact_person and self.contact_person:
            row.contact_person = self.contact_person
        if not row.phone and self.phone:
            row.phone = self.phone
        if not row.loan_form and self.loan_form:
            row.loan_form = self.loan_form

    def on_submit(self):
        custody.stock_entry(self, [(r, r.source_warehouse, r.loan_warehouse, r.loan_in_item) for r in self.items])
        self.db_set("status", custody.opening_status(self))

    def on_cancel(self):
        if any(row.disposition in ("Sold", "Scrapped") for row in self.items):
            frappe.throw(_("A sold or scrapped sample prevents cancellation of its loan."))
        if any(row.returned_qty > (row.historical_returned_qty or 0) for row in self.items):
            frappe.throw(_("Cannot cancel a Sample Loan Out that has returns."))
        custody.cancel_stock(self)
        self.db_set("status", "Cancelled")

    @frappe.whitelist()
    def convert_to_sales(self, serial_nos, customer_orders=None):
        """Convert selected serial numbers to a Sales Order."""
        from client_akivision.utils.sample_loan import create_sales_order_from_loan

        if isinstance(serial_nos, str):
            import json

            serial_nos = json.loads(serial_nos)

        return create_sales_order_from_loan(self, serial_nos, frappe.parse_json(customer_orders) if customer_orders else {})
