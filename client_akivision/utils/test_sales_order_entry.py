"""Run on an initialized QA site; all business writes are rolled back."""
import unittest
from unittest.mock import patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.desk.search import search_widget

from client_akivision.client_akivision.page.sales_order_entry.sales_order_entry import get_context
from client_akivision.utils import item_excel_import
from client_akivision.utils.sales_order_entry import PAGE, configure_boot_entry


class TestSalesOrderEntry(unittest.TestCase):
	def setUp(self):
		self.user = frappe.session.user
		self.response = frappe.local.response
		frappe.set_user("Administrator")
		frappe.db.savepoint("sales_order_entry_test")

	def tearDown(self):
		frappe.db.rollback(save_point="sales_order_entry_test")
		frappe.local.response = self.response
		frappe.set_user(self.user)

	def test_entry_requires_native_create_permission(self):
		with patch("frappe.has_permission", return_value=False):
			with self.assertRaises(frappe.PermissionError):
				get_context()
		frappe.set_user("Guest")
		with patch("frappe.has_permission", return_value=True):
			with self.assertRaises(frappe.PermissionError):
				get_context()

	def test_context_exposes_no_write_or_permission_override(self):
		with patch("frappe.has_permission", return_value=True) as checker:
			self.assertEqual(get_context(), {"doctype": "Sales Order"})
			checker.assert_called_once_with("Sales Order", "create")

	def test_item_search_returns_the_internal_model_and_respects_selling_eligibility(self):
		suffix = frappe.generate_hash(length=10)
		code = f"SO-LOOKUP-QA-{suffix}"
		model = f"MODEL-QA-{suffix}"
		item_excel_import.save_row({"分类": "成品", "物料编码": code, "物料名称": code}, "Insert New Records")
		frappe.db.set_value("Item", code, "custom_internal_model", model)
		query = "client_akivision.utils.sales_order_entry.search_sales_order_items"
		for value in (model, code):
			rows = search_widget("Item", value, query=query)
			self.assertTrue(any(row[0] == code and model in row[1:] for row in rows))

		frappe.db.set_value("Item", code, "is_sales_item", 0)
		for value in (model, code):
			self.assertFalse(any(row[0] == code for row in search_widget("Item", value, query=query)))

	def test_page_and_context_check_the_current_permission(self):
		page = frappe.get_doc("Page", PAGE)
		with patch("frappe.has_permission", return_value=False):
			self.assertFalse(page.is_permitted())
			with self.assertRaises(frappe.PermissionError):
				get_context()
		with patch("frappe.has_permission", return_value=True):
			self.assertTrue(page.is_permitted())
			self.assertEqual(get_context()["doctype"], "Sales Order")

	def test_boot_entry_preserves_other_links_and_does_not_save_a_sidebar(self):
		customer = {"link_type": "DocType", "link_to": "Customer"}
		order = {"link_type": "DocType", "link_to": "Sales Order"}
		legacy = {"link_type": "Page", "link_to": PAGE, "child": 1}
		selling = {"items": [customer, legacy, order, legacy]}
		boot = {"page_info": {PAGE: {}}, "workspace_sidebar_item": {"selling": selling}}
		with patch("frappe.get_doc", side_effect=AssertionError("Sidebar generation must only use boot data")):
			with patch("frappe.has_permission", return_value=True):
				configure_boot_entry(boot)
				configure_boot_entry(boot)
			self.assertEqual(selling["items"][:2], [customer, order])
			self.assertEqual(len(selling["items"]), 3)
			self.assertEqual(selling["items"][2]["link_to"], PAGE)
			self.assertFalse(selling["items"][2]["child"])

			with patch("frappe.has_permission", return_value=False):
				configure_boot_entry(boot)
			self.assertNotIn(PAGE, boot["page_info"])
			self.assertEqual(selling["items"], [customer, order])

	def test_native_save_creates_distinct_drafts_without_fulfilment(self):
		# Reuse QA masters from an existing order instead of creating business
		# masters or bypassing any item, tax or pricing validation.
		source_name = frappe.db.get_value("Sales Order", {}, "name")
		self.assertTrue(source_name, "QA site must provide an existing Sales Order fixture")
		source = frappe.get_doc("Sales Order", source_name)
		before = {dt: frappe.db.count(dt) for dt in ("Sales Order", "Delivery Note", "Work Order", "GL Entry", "Stock Ledger Entry")}
		created = []
		with patch("frappe.enqueue"):
			for index in range(2):
				doc = frappe.copy_doc(source)
				doc.docstatus = 0
				doc.po_no = f"ENTRY-QA-{frappe.generate_hash(length=8)}-{index}"
				doc.name = "new-sales-order-" + frappe.generate_hash(length=10)
				frappe.local.response = frappe._dict(docs=[])
				savedocs(frappe.as_json(doc.as_dict()), "Save")
				result = frappe.local.response.docs[0]
				self.assertEqual(result.docstatus, 0)
				self.assertEqual(result.po_no, doc.po_no)
				created.append(result.name)
		self.assertEqual(len(set(created)), 2)
		self.assertEqual(frappe.db.count("Sales Order"), before["Sales Order"] + 2)
		for doctype in before.keys() - {"Sales Order"}:
			self.assertEqual(frappe.db.count(doctype), before[doctype])

	def test_manual_order_prices_survive_native_save_and_never_update_the_price_list(self):
		from erpnext.stock import get_item_details as native

		source = frappe.get_doc("Sales Order", frappe.db.get_value("Sales Order", {}, "name"))
		doc = frappe.copy_doc(source)
		doc.docstatus = 0
		doc.po_no = "PRICING-QA-" + frappe.generate_hash(length=8)
		line = doc.items[0]
		ctx = frappe._dict(doctype="Sales Order", item_code=line.item_code, currency=doc.currency,
			customer=doc.customer, company=doc.company, price_list=doc.selling_price_list, qty=1,
			price_list_currency=doc.price_list_currency, conversion_rate=doc.conversion_rate,
			plc_conversion_rate=doc.plc_conversion_rate, uom=line.uom, warehouse=line.warehouse)
		with (
			patch.object(native, "get_price_list_rate_for", side_effect=AssertionError("unexpected price lookup")),
			patch.object(native, "insert_item_price", side_effect=AssertionError("unexpected price write")),
			patch.object(native, "get_pricing_rule_for_item", side_effect=AssertionError("unexpected pricing rule")),
			patch("frappe.enqueue"),
		):
			details = native.get_item_details(ctx, doc)
			self.assertFalse(details.rate)
			self.assertFalse(details.price_list_rate)
			self.assertEqual(native.get_batch_based_item_price(ctx, line.item_code), 0)
			self.assertEqual(native.apply_price_list_on_item(ctx, doc), {})
			# Different orders can negotiate different prices for the same item.
			# Keep the site's native restriction on duplicate lines intact.
			for rate in (101, 203, 0):
				doc = frappe.copy_doc(source)
				doc.docstatus = 0
				doc.po_no = "PRICING-QA-" + frappe.generate_hash(length=8)
				doc.items[0].update(dict(rate=rate, price_list_rate=0, discount_percentage=0,
					discount_amount=0, pricing_rules="", margin_rate_or_amount=0, margin_type="", qty=1))
				doc.insert()
				doc.reload()
				self.assertEqual(doc.items[0].rate, rate)
				self.assertTrue(doc.ignore_pricing_rule)
			for dt, link in (("Delivery Note", "against_sales_order"), ("Sales Invoice", "sales_order")):
				mapped = frappe._dict(ctx, doctype=dt, **{link: doc.name})
				self.assertEqual(native.get_price_list_rate(mapped, line), {})
				self.assertEqual(native.apply_price_list_on_item(mapped), {})

	def test_mapping_keeps_target_rule_switch_and_prices_only_independent_lines(self):
		from frappe.model.mapper import map_fields
		from erpnext.accounts.doctype.pricing_rule import pricing_rule, utils as pricing
		from erpnext.stock import get_item_details as native

		order = frappe.get_doc({"doctype": "Sales Order", "ignore_pricing_rule": 1})
		for dt in ("Delivery Note", "Sales Invoice"):
			for ignore in (0, 1):
				target = frappe.get_doc({"doctype": dt, "ignore_pricing_rule": ignore, "__islocal": 1})
				maps = {"Sales Order": {"doctype": dt, "field_no_map": ["payment_terms_template"]}}
				target.run_method("before_mapping", order, maps)
				map_fields(order, target, maps["Sales Order"], None)
				self.assertEqual(target.ignore_pricing_rule, ignore)
				self.assertIn("payment_terms_template", maps["Sales Order"]["field_no_map"])
			target.ignore_pricing_rule = 0
			linked = target.append("items", {"item_code": "A", "rate": 100, "so_detail": "SOI"})
			manual = target.append("items", {"item_code": "B", "rate": 0})
			with (
				patch.object(frappe, "get_cached_doc", return_value=frappe._dict()),
				patch.object(native, "get_price_list_rate", return_value=frappe._dict(price_list_rate=200)),
				patch.object(native, "get_pricing_rule_for_item", return_value={"discount_percentage": 10}) as rule,
			):
				self.assertEqual(native.apply_price_list_on_item(linked.as_dict()), {})
				self.assertEqual(native.apply_price_list_on_item(manual.as_dict())["discount_percentage"], 10)
				rule.assert_called_once()
			# A client sending every line to the pricing endpoint must get changes only for B.
			with patch.object(pricing_rule, "get_pricing_rule_for_item", side_effect=lambda args, doc: args.item_code):
				prices = pricing_rule.apply_pricing_rule({"doctype": dt, "items": [linked.as_dict(), manual.as_dict()]})
				self.assertEqual(prices, ["B"])
			with patch.object(frappe.db, "sql", side_effect=AssertionError("unexpected header promotion")):
				pricing.apply_pricing_rule_on_transaction(target)
			self.assertEqual(linked.rate, 100)
			linked.update({"is_free_item": 1, "pricing_rules": "R1", "qty": 1})
			pricing.apply_pricing_rule_for_free_items(target, [
				{"item_code": "A", "pricing_rules": "R1", "is_free_item": 1, "qty": 3},
			])
			self.assertEqual(linked.qty, 1)
			self.assertEqual(target.items[-1].qty, 3)

	def test_manual_pricing_is_site_and_source_specific(self):
		from erpnext.stock.get_item_details import uses_manual_order_price

		for dt in ("Quotation", "Purchase Order", "Supplier Quotation", "Purchase Invoice",
			"Delivery Note", "Sales Invoice", "POS Invoice"):
			self.assertFalse(uses_manual_order_price({"doctype": dt}))
		self.assertTrue(uses_manual_order_price({"parenttype": "Sales Order", "doctype": "Sales Order Item"}))
		for dt in ("Delivery Note Item", "Sales Invoice Item"):
			self.assertFalse(uses_manual_order_price({"doctype": dt}))
			self.assertTrue(uses_manual_order_price({"doctype": dt, "so_detail": "SOI"}))
		for hooks in ([], [False]):
			with patch.object(frappe, "get_hooks", return_value=hooks):
				self.assertFalse(uses_manual_order_price({"doctype": "Sales Order"}))
