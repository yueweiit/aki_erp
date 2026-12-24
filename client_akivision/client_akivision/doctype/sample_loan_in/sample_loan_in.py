import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import today

from client_akivision.utils import sample_custody as custody, sample_loan_settings as settings


class SampleLoanIn(Document):
    def validate(self):
        self.set_defaults()
        custody.prepare_opening_balances(self)
        settings.prepare(self)
        settings.routing(self)
        seen = set()
        for row in self.items:
            custody.sample_number(row)
            if not row.returned and not (self.flags.aki_sample_history_import and self.docstatus == 0):
                custody.validate_identity(row, self.company, incoming=True)
            identity = (row.item_code, (row.get("sample_number") or row.serial_no or "").casefold())
            if identity[1] and identity in seen:
                frappe.throw(_("Row {0}: Duplicate item/serial combination.").format(row.idx))
            seen.add(identity)
            item = frappe.get_cached_doc("Item", row.item_code)
            row.internal_model = item.custom_internal_model
            row.external_model = item.custom_external_model
        self.total_qty = sum(row.qty for row in self.items)

    def set_defaults(self):
        if not self.company:
            self.company = frappe.defaults.get_user_default("Company")
        if not self.loan_date:
            self.loan_date = today()
        if not self.loaned_by and self.is_new() and not self.flags.aki_sample_history_import:
            self.loaned_by = frappe.session.user

    def on_submit(self):
        custody.lock_company(self.company)
        custody.stock_entry(self, [(r, None, r.loan_warehouse, r.name) for r in self.items])
        self.db_set("status", custody.opening_status(self))

    def on_cancel(self):
        if any(row.returned_qty > (row.historical_returned_qty or 0) for row in self.items):
            frappe.throw(_("Cannot cancel a Sample Loan In that has returns."))
        custody.cancel_stock(self)
        self.db_set("status", "Cancelled")
