from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import getdate

from erpnext.buying.utils import update_last_purchase_rate


class TestLastPurchaseRate(IntegrationTestCase):
	def test_same_rate_leaves_modified_time_and_changed_rate_is_recorded(self):
		code = f"QA-PURCHASE-RATE-{frappe.generate_hash(length=10)}"
		item = frappe.get_doc({"doctype": "Item", "item_code": code, "item_name": code,
			"item_group": "Products", "stock_uom": "Nos"}).insert()
		row = frappe._dict(item_code=item.name, idx=1, conversion_factor=4, base_net_rate=12)
		voucher = frappe._dict(name="RATE-TEST", transaction_date="2026-01-10", docstatus=1, items=[row])

		with patch("erpnext.buying.utils.get_last_purchase_details", return_value={}):
			update_last_purchase_rate(voucher, is_submit=1)
			first = frappe.db.get_value("Item", item.name, ["last_purchase_rate", "modified"])
			self.assertEqual(first[0], 3)
			with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
				update_last_purchase_rate(voucher, is_submit=1)
			self.assertFalse(any(str(call.args[0]).lstrip().upper().startswith("UPDATE") for call in sql.call_args_list))
			self.assertEqual(first, frappe.db.get_value("Item", item.name, ["last_purchase_rate", "modified"]))
			row.base_net_rate = 20
			update_last_purchase_rate(voucher, is_submit=1)
			self.assertEqual(frappe.db.get_value("Item", item.name, "last_purchase_rate"), 5)

		details = frappe._dict(purchase_date=getdate("2026-01-01"), base_net_rate=2)
		with patch("erpnext.buying.utils.get_last_purchase_details", return_value=details):
			voucher.docstatus = 2
			update_last_purchase_rate(voucher, is_submit=0)
			self.assertEqual(frappe.db.get_value("Item", item.name, "last_purchase_rate"), 2)
