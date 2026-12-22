"""Company-scoped purchase prices. Only run on the disposable AKI access site."""

from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

import frappe
from frappe.utils import add_days, today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request

from client_akivision.api import purchase_items
from client_akivision.utils import (
	access_policy,
	amount_fields,
	amount_output,
	amount_review,
	test_job_access,
)
from client_akivision.utils import access_policy_pricing as pricing
from client_akivision.utils import amount_guard as guard
from client_akivision.utils import amount_protection as amounts
from client_akivision.utils import job_profiles as jobs
from client_akivision.utils import purchase_order_pricing as orders
from client_akivision.utils import purchase_price_entry as entry
from client_akivision.utils.test_access_policy import record


class TestPurchasePriceEntry(TestCase):
	@classmethod
	def setUpClass(cls):
		if frappe.local.site != "aki-access-qa.localhost":
			raise RuntimeError("Requires the disposable AKI access site")
		cls.addClassCleanup(test_job_access.TestJobAccess.cleanup_site)
		cls.enterClassContext(patch.object(access_policy, "enabled", return_value=False))
		frappe.set_user("Administrator")
		cls.prefix = p = "ENTRY-" + uuid4().hex[:8]
		template = frappe.get_doc("Purchase Order", frappe.db.get_value("Purchase Order", {"docstatus": 1}))
		cls.company = template.company
		cls.other = frappe.db.get_value("Company", {"name": ["!=", cls.company]}, "name")
		cls.warehouse = template.items[0].warehouse
		cls.buyer = test_job_access.TestJobAccess.user(jobs.BUY)
		cls.reader = test_job_access.TestJobAccess.user(jobs.WAREHOUSE)
		for n, user in enumerate((cls.buyer, cls.reader)):
			record(
				"User Permission",
				p + str(n),
				user=user,
				allow="Company",
				for_value=cls.company,
				apply_to_all_doctypes=1,
			)
			frappe.clear_cache(user=user)
		for name in (p, p + "2"):
			record(
				"Item",
				name,
				item_code=name,
				item_name=name,
				item_group="All Item Groups",
				stock_uom="Nos",
				is_purchase_item=1,
				is_stock_item=1,
				valuation_rate=981,
			)
			record(
				"UOM Conversion Detail",
				name + "U",
				parenttype="Item",
				parent=name,
				parentfield="uoms",
				uom="Nos",
				conversion_factor=1,
			)
			record("Supplier", name, supplier_name=name)
		record(
			"Allowed To Transact With",
			p + "X",
			parenttype="Supplier",
			parent=p + "2",
			parentfield="companies",
			company=cls.other,
		)

	def setUp(self):
		frappe.db.savepoint("purchase_test")
		self.addCleanup(self.restore)
		frappe.set_user(self.buyer)
		self.price = dict(
			company=self.company, currency="CNY", rule_type="Fixed Rate", parameters={"rate": 19}
		)

	def restore(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="purchase_test")
		for key in ("aki_protected_save", "aki_amount_route", "aki_price_method", "aki_amount_notice"):
			frappe.flags.pop(key, None)
		amounts.invalidate()
		frappe.clear_messages()
		frappe.clear_cache(doctype="Pricing Rule")

	def activate(self):
		frappe.set_user("Administrator")
		settings = frappe.get_single(amounts.SETTINGS)
		self.assertFalse(settings.enabled or settings.grants)
		settings.enabled = 1
		settings.save()
		frappe.set_user(self.buyer)

	def order(self, dt="Purchase Order", manual=True, qty=2):
		doc = frappe.new_doc(dt)
		doc.company = self.company
		doc.supplier = self.prefix
		doc.transaction_date = today()
		doc.schedule_date = add_days(today(), 10)
		doc.currency = "CNY"
		doc.conversion_rate = 1
		row = doc.append(
			"items",
			dict(
				item_code=self.prefix,
				warehouse=self.warehouse,
				uom="Nos",
				stock_uom="Nos",
				conversion_factor=1,
				qty=qty,
				stock_qty=qty,
				schedule_date=doc.schedule_date,
				rate=13.76,
			),
		)
		if manual and dt == "Purchase Order":
			row.custom_aki_manual_price = 1
			row.custom_aki_agreed_rate = 13.76
		if amounts.enabled():
			frappe.flags.aki_protected_save = dt
		return doc

	def save_rule(self, **kwargs):
		return pricing.save_price(self.prefix, supplier=self.prefix, values={**self.price, **kwargs})

	def test_first_link_is_atomic_and_does_not_edit_item(self):
		p = self.prefix
		self.assertFalse(frappe.has_permission("Item", "write", doc=p))
		self.assertFalse(access_policy.can_view_costs())
		self.assertTrue(purchase_items.get_purchase_item_context(p)["can_write"])
		self.assertFalse(purchase_items.get_purchase_item_context(p)["can_edit_item"])
		self.assertIsNone(pricing.dialog_context(p, p)["active_rule"])
		with self.assertRaises(frappe.ValidationError):
			self.save_rule(uom="Non-item Unit")
		with self.assertRaises(ValueError):
			self.save_rule(parameters={"rate": -2})
		self.assertFalse(frappe.db.exists("Item Supplier", {"parent": p}))
		first = self.save_rule(supplier_part_no="UNTRUSTED", valuation_rate=77)
		second = purchase_items.save_purchase_item_supplier_pricing(
			p, p, dict(self.price, parameters={"rate": 22})
		)
		self.assertEqual(frappe.db.count("Item Supplier", {"parent": p, "supplier": p}), 1)
		self.assertEqual(frappe.db.get_value("Item", p, "valuation_rate"), 981)
		self.assertFalse(frappe.db.get_value("Item Supplier", {"parent": p}, "supplier_part_no"))
		self.assertTrue(frappe.db.get_value(entry.RULE, first["name"], "disabled"))
		self.assertEqual(pricing.dialog_context(p, p)["active_rule"]["name"], second["name"])
		with self.assertRaises(frappe.PermissionError):
			purchase_items.save_purchase_item_settings(p, {"min_order_qty": 12})

	def test_role_supplier_and_company_boundaries(self):
		p = self.prefix
		self.assertEqual(entry.companies(entry.RULE), (self.company,))
		with self.assertRaises(frappe.PermissionError):
			self.save_rule(company=self.other)
		with self.assertRaises(frappe.PermissionError):
			pricing.save_price(p, supplier=p + "2", values=self.price)
		with self.assertRaises(frappe.PermissionError):
			orders.preview_aggregate_item_pricing(dict(self.order().as_dict(), company=self.other))
		with self.assertRaises(frappe.PermissionError):
			orders.preview_aggregate_item_pricing({"doctype": "Item"})
		with self.assertRaises(frappe.ValidationError):
			pricing.save_price(p, p + "unknown", p, self.price)
		frappe.set_user(self.reader)
		self.assertEqual(entry.access(), {})
		with self.assertRaises(frappe.PermissionError):
			self.save_rule()

	def test_manual_only_on_selected_row_and_restore_effective_tier(self):
		# Use the native multi-line buying mode for merged purchase requests.
		frappe.set_user("Administrator")
		frappe.db.set_single_value("Buying Settings", "allow_multiple_items", 1)
		frappe.set_user(self.buyer)
		self.save_rule(
			rule_type="Tier Table", tiers=[dict(min_qty=1, max_qty=4, rate=19), dict(min_qty=5, rate=16)]
		)
		doc = self.order()
		doc.append("items", dict(self.order(manual=False, qty=3).items[0].as_dict(), name=None, idx=2))
		updates = orders.preview_aggregate_item_pricing(doc.as_dict())["row_updates"]
		self.assertEqual([(x["rate"], x["total_stock_qty"]) for x in updates], [(16, 5)])
		doc.insert()
		doc.reload()
		self.assertEqual([r.rate for r in doc.items], [13.76, 16])
		self.assertAlmostEqual(doc.grand_total, 75.52)
		doc.items[0].qty = 4
		doc.save()
		doc.reload()
		self.assertEqual(doc.items[0].rate, 13.76)
		self.assertAlmostEqual(doc.grand_total, 103.04)
		doc.items[0].custom_aki_manual_price = 0
		doc.items[0].custom_aki_agreed_rate = 0
		doc.save()
		self.assertEqual([r.rate for r in doc.items], [16, 16])
		self.assertAlmostEqual(doc.grand_total, 112)

	def test_protected_prices_are_not_review_cost_or_output_grants(self):
		self.activate()
		self.save_rule()
		doc = self.order().insert()
		self.assertTrue(amount_review.pending(doc))
		self.assertFalse(amount_review.can_review(doc))
		self.assertEqual(doc.items[0].rate, 13.76)
		self.assertAlmostEqual(doc.grand_total, 27.52)
		self.assertFalse(amounts.allowed(self.company, "purchase"))
		self.assertFalse(amounts.allowed(self.company, "cost"))
		self.assertEqual(amounts.context()["purchase_entry"][doc.doctype], [self.company])
		with self.assertRaises(frappe.PermissionError):
			amount_output.sheet(doc.doctype, doc.name, priced=True)
		doc.reload()
		doc.items[0].qty = 5
		doc.save()
		self.assertAlmostEqual(doc.grand_total, 68.8)
		with self.assertRaises(frappe.PermissionError):
			doc.submit()

	def test_protected_quote_submits_and_prices_next_order(self):
		self.activate()
		self.save_rule()
		quote = self.order("Supplier Quotation").insert()
		quote.submit()
		quote.reload()
		self.assertEqual(quote.docstatus, 1)
		self.assertEqual(quote.custom_tier_sync_status, "Synced")
		self.assertAlmostEqual(quote.grand_total, 27.52)
		self.assertEqual(amount_fields.sanitize_document(quote.as_dict())["items"][0]["rate"], 13.76)
		next_order = self.order(manual=False)
		self.assertEqual(
			orders.preview_aggregate_item_pricing(next_order.as_dict())["row_updates"][0]["rate"], 13.76
		)
		self.assertFalse(frappe.db.exists("Item Price", {"supplier": self.prefix}))

	def test_authorized_reviewer_submits_order_with_negotiated_rate(self):
		self.activate()
		self.save_rule()
		doc = self.order().insert()
		frappe.set_user("Administrator")
		settings = frappe.get_single(amounts.SETTINGS)
		settings.append(
			"grants", dict(company=self.company, user="Administrator", purchase=1, review_purchase=1)
		)
		settings.save()
		doc = frappe.get_doc(doc.doctype, doc.name)
		self.assertTrue(amount_review.can_review(doc))
		doc.submit()
		frappe.set_user(self.buyer)
		doc.reload()
		self.assertEqual(doc.docstatus, 1)
		self.assertAlmostEqual(doc.items[0].rate, 13.76)
		self.assertAlmostEqual(doc.grand_total, 27.52)
		self.assertEqual(amount_fields.sanitize_document(doc.as_dict())["items"][0]["rate"], 13.76)
		self.assertFalse(amount_review.can_review(doc))

	def test_single_company_automatic_price_reflects_submitted_quote(self):
		with (
			patch("custom_filters.quote_pricing.company_specific_prices", return_value=False),
			patch("custom_filters.item_supplier_pricing.company_specific_prices", return_value=False),
		):
			self.activate()
			self.save_rule()
			order = self.order(manual=False)
			first = orders.preview_aggregate_item_pricing(order.as_dict())["row_updates"]
			self.assertEqual(first[0]["rate"], 19)
			quote = self.order("Supplier Quotation").insert()
			quote.submit()
			self.assertEqual(quote.custom_tier_sync_status, "Synced")
			new_price = orders.preview_aggregate_item_pricing(order.as_dict())["row_updates"]
			self.assertEqual(new_price[0]["rate"], 13.76)

	def single_company(self):
		for module in ("quote_pricing", "item_supplier_pricing"):
			self.enterContext(patch(f"custom_filters.{module}.company_specific_prices", return_value=False))

	def box_unit(self):
		frappe.set_user("Administrator")
		box = "Box-" + self.prefix
		record("UOM", box, uom_name=box, must_be_whole_number=1, enabled=1)
		record(
			"UOM Conversion Detail", self.prefix + "Box", parenttype="Item", parent=self.prefix,
			parentfield="uoms", uom=box, conversion_factor=10,
		)
		frappe.clear_document_cache("Item", self.prefix)
		frappe.set_user(self.buyer)
		return box

	def priced_order(self, rate, *, unit="Nos", qty=2):
		doc = self.order(manual=False, qty=qty)
		row = doc.items[0]
		row.uom = unit
		row.conversion_factor = 1 if unit == "Nos" else 10
		row.stock_qty = qty * row.conversion_factor
		row.rate = row.price_list_rate = 0
		response = orders.preview_aggregate_item_pricing(doc.as_dict())
		self.assertEqual([u["rate"] for u in response["row_updates"]], [rate])
		# Save without applying the preview, as when the user saves before it returns.
		doc.insert()
		doc.reload()
		self.assertAlmostEqual(doc.items[0].rate, rate)
		self.assertAlmostEqual(doc.grand_total, rate * qty)
		return doc

	def test_quotation_units_store_independent_rates_and_pick_exact_unit_first(self):
		self.activate()
		box = self.box_unit()
		quote = self.order("Supplier Quotation").insert()
		quote.submit()
		self.priced_order(137.6, unit=box)
		box_quote = self.order("Supplier Quotation")
		row = box_quote.items[0]
		row.uom, row.conversion_factor, row.stock_qty = box, 10, 20
		row.rate = row.price_list_rate = 120
		box_quote.insert()
		box_quote.submit()
		self.assertEqual(box_quote.custom_tier_sync_status, "Synced")
		self.priced_order(13.76)
		self.priced_order(120, unit=box)

	def test_item_tiers_and_versions_are_specific_to_unit(self):
		box = self.box_unit()
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=1, rate=14)])
		self.save_rule(uom=box, rule_type="Tier Table", tiers=[
			dict(min_qty=1, max_qty=4, rate=120), dict(min_qty=5, rate=105)
		])
		self.assertEqual(frappe.db.count(entry.RULE, {"item_code": self.prefix, "disabled": 0}), 2)
		self.priced_order(14)
		self.priced_order(120, unit=box)
		self.priced_order(105, unit=box, qty=5)

	def test_mixed_unit_quotation_breaks_are_independent(self):
		from custom_filters import quote_pricing

		box = self.box_unit()
		quote = self.order("Supplier Quotation")
		for qty, rate, unit in [(5, 11, "Nos"), (1, 120, box), (3, 100, box)]:
			quote.append("items", dict(item_code=self.prefix, qty=qty, rate=rate, uom=unit))
		tiers = quote_pricing._build_tiers(quote.items)
		self.assertEqual([r["min_qty"] for r in tiers[self.prefix, "Nos"]], [2, 5])
		self.assertEqual([r["min_qty"] for r in tiers[self.prefix, box]], [1, 3])
		self.assertEqual(quote_pricing._flat_price_rows(quote.items), [])
		quote.items.pop()
		self.assertEqual([r.rate for r in quote_pricing._flat_price_rows(quote.items)], [120])

	def test_foreign_amount_never_becomes_a_local_list_price(self):
		self.single_company()
		self.activate()
		self.save_rule(currency="USD", parameters={"rate": 2})
		self.assertFalse(frappe.db.exists("Item Price", {"supplier": self.prefix, "currency": "CNY"}))
		doc = self.order(manual=False)
		doc.items[0].rate = doc.items[0].price_list_rate = 0
		self.assertEqual(orders.preview_aggregate_item_pricing(doc.as_dict())["row_updates"], [])
		foreign = dict(doc.as_dict(), currency="USD")
		self.assertEqual(orders.preview_aggregate_item_pricing(foreign)["row_updates"][0]["rate"], 2)
		self.save_rule(parameters={"rate": 14})
		self.save_rule(currency="USD", parameters={"rate": 3})
		self.assertEqual(frappe.db.get_value("Item Price", {"supplier": self.prefix, "currency": "CNY"}, "price_list_rate"), 14)
		self.priced_order(14)
		self.assertEqual(orders.preview_aggregate_item_pricing(foreign)["row_updates"][0]["rate"], 3)

	def test_single_company_priority_switches_in_both_directions(self):
		self.single_company()
		self.activate()
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=1, max_qty=4, rate=19), dict(min_qty=5, rate=16)])
		quote = self.order("Supplier Quotation").insert()
		quote.submit()
		self.assertEqual(quote.custom_tier_sync_status, "Synced")
		self.priced_order(13.76)
		self.priced_order(13.76, qty=5)
		self.assertEqual(frappe.db.get_value("Item Price", {"supplier": self.prefix}, "reference"), quote.name)
		latest = self.save_rule(parameters={"rate": 2})
		self.priced_order(2)
		price = frappe.db.get_value("Item Price", {"supplier": self.prefix},
			["custom_item_supplier_pricing_rule", "price_list_rate"], as_dict=True)
		self.assertEqual((price.custom_item_supplier_pricing_rule, price.price_list_rate), (latest["name"], 2))

	def test_manual_price_survives_explicit_same_price_after_item_change(self):
		self.activate()
		doc = self.order().insert()
		row = doc.items[0]
		row.item_code = row.item_name = self.prefix + "2"
		row.set("__aki_price_context", [doc.company, doc.supplier, doc.currency, row.item_code, row.uom])
		doc.save()
		doc.reload()
		self.assertEqual((doc.items[0].custom_aki_manual_price, doc.items[0].rate, doc.grand_total), (1, 13.76, 27.52))
		doc.items[0].item_code = self.prefix
		with self.assertRaises(frappe.ValidationError):
			doc.save()
		doc.reload()
		self.assertEqual(doc.items[0].item_code, self.prefix + "2")

	def test_automatic_price_clears_in_gap_and_negotiated_price_survives(self):
		self.activate()
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=5, rate=16)])
		doc = self.priced_order(16, qty=5)
		row = doc.items[0]
		row.qty = row.stock_qty = 2
		missing = orders.preview_aggregate_item_pricing(doc.as_dict())
		self.assertEqual(missing["unmatched_rows"], [row.name])
		self.assertEqual(missing["row_updates"][0]["rate"], 0)
		self.assertTrue(missing["warnings"])
		doc.save()
		doc.reload()
		self.assertEqual((doc.items[0].rate, doc.items[0].amount, doc.grand_total), (0, 0, 0))
		self.assertFalse(doc.items[0].pricing_rules or doc.pricing_rules)
		doc.items[0].qty = 5
		doc.save()
		self.assertEqual(doc.grand_total, 80)
		manual = self.order().insert()
		self.assertEqual(manual.grand_total, 27.52)

	def test_cancelling_quotation_restores_item_tier_without_a_stale_price(self):
		self.single_company()
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=1, rate=19)])
		quote = self.order("Supplier Quotation").insert().submit()
		frappe.set_user("Administrator")
		quote.reload().cancel()
		frappe.set_user(self.buyer)
		self.assertFalse(frappe.db.exists("Item Price", {"supplier": self.prefix}))
		self.priced_order(19)

	def test_cancelling_a_superseded_quotation_keeps_the_latest_entry(self):
		self.single_company()
		self.order("Supplier Quotation").insert().submit()
		second = self.order("Supplier Quotation")
		second.items[0].rate = second.items[0].price_list_rate = 18
		second.insert().submit()
		self.save_rule(parameters={"rate": 22})
		frappe.set_user("Administrator")
		second.reload().cancel()
		frappe.set_user(self.buyer)
		self.priced_order(22)

	def test_cancelling_quote_restores_the_intervening_item_price(self):
		self.single_company()
		self.order("Supplier Quotation").insert().submit()
		rule = self.save_rule(parameters={"rate": 22})
		latest = self.order("Supplier Quotation")
		latest.items[0].rate = latest.items[0].price_list_rate = 18
		latest.insert().submit()
		self.priced_order(18)
		frappe.set_user("Administrator")
		latest.reload().cancel()
		frappe.set_user(self.buyer)
		self.priced_order(22)
		price = frappe.db.get_value("Item Price", {"supplier": self.prefix},
			["custom_item_supplier_pricing_rule", "price_list_rate"], as_dict=True)
		self.assertEqual((price.custom_item_supplier_pricing_rule, price.price_list_rate), (rule["name"], 22))

	def test_cancelling_the_latest_quotation_republishes_the_previous_one(self):
		self.single_company()
		self.save_rule(parameters={"rate": 22})
		first = self.order("Supplier Quotation").insert().submit()
		second = self.order("Supplier Quotation")
		second.items[0].rate = second.items[0].price_list_rate = 18
		second.insert().submit()
		frappe.set_user("Administrator")
		second.reload().cancel()
		self.assertEqual(frappe.db.get_value("Item Price", {"supplier": self.prefix}, "reference"), first.name)
		frappe.set_user(self.buyer)
		self.priced_order(13.76)

	def test_manual_item_price_is_preserved_during_automatic_publication(self):
		self.single_company()
		frappe.set_user("Administrator")
		price = frappe.get_doc(dict(doctype="Item Price", supplier=self.prefix, item_code=self.prefix,
			price_list=frappe.db.get_single_value("Buying Settings", "buying_price_list"),
			buying=1, uom="Nos", price_list_rate=54, valid_from=today())).insert()
		frappe.set_user(self.buyer)
		self.save_rule()
		quote = self.order("Supplier Quotation").insert().submit()
		self.assertEqual(quote.custom_tier_sync_status, "Synced")
		self.priced_order(13.76)
		frappe.set_user("Administrator")
		self.assertEqual(price.reload().price_list_rate, 54)
		self.assertEqual(price.reference, self.prefix)

	def test_comparison_and_recommendation_follow_unit_currency_and_latest_source(self):
		from frappe.utils import getdate

		from client_akivision.client_akivision.report.purchase_recommendation import purchase_recommendation as engine
		from client_akivision.utils.purchase_comparison import run_comparison

		box = self.box_unit()
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=1, rate=19)])
		quote = self.order("Supplier Quotation").insert().submit()
		self.save_rule(uom=box, parameters={"rate": 120})
		self.save_rule(currency="USD", parameters={"rate": 2})
		frappe.set_user("Administrator")
		rows = engine.get_recommendation_rows(frappe._dict(
			item_code=self.prefix, supplier=self.prefix, company=self.company, qty=2,
		))
		self.assertEqual(rows[0]["recommended_rate"], 13.76)
		for uom, rate in (("Nos", 13.76), (box, 120)):
			for automatic in (False, True):
				doc = frappe.get_doc(dict(
					doctype="Purchase Comparison", company=self.company, date=getdate(), status="Draft",
					items=[dict(item_code=self.prefix, item_name=self.prefix, qty=2, uom=uom)],
				))
				run_comparison(doc, for_supply_plan=automatic)
				self.assertEqual(len(doc.rows), 1)
				self.assertEqual((doc.rows[0].recommended_rate, doc.rows[0].recommended_qty), (rate, 2))
				if uom == "Nos":
					self.assertEqual(doc.rows[0].supplier_quotation, quote.name)

	def test_unsaved_tier_is_cleared_even_if_native_code_dropped_its_reference(self):
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=5, rate=16)])
		doc = self.order(manual=False, qty=5)
		preview = orders.preview_aggregate_item_pricing(doc.as_dict())
		row = doc.items[0]
		row.set("__aki_previous_rules", preview["row_updates"][0]["pricing_rules"])
		row.pricing_rules = ""
		row.rate = row.price_list_rate = 16
		row.qty = row.stock_qty = 2
		doc.insert()
		self.assertEqual(doc.reload().grand_total, 0)

	def test_direct_submission_rechecks_quantity_break_and_preserves_the_draft(self):
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=5, rate=16)])
		doc = self.priced_order(16, qty=5)
		frappe.set_user("Administrator")
		doc.reload()
		doc.items[0].qty = 2
		with self.assertRaisesRegex(frappe.ValidationError, "No matching supplier price|未匹配到有效的供应商报价"):
			doc.submit()
		doc.reload()
		self.assertEqual((doc.docstatus, doc.items[0].qty, doc.grand_total), (0, 5, 80))

	def test_manual_order_never_publishes_a_shared_item_price(self):
		from erpnext.stock.get_item_details import insert_item_price

		ctx = frappe._dict(
			parenttype="Purchase Order",
			doctype="Purchase Order Item",
			rate=13.76,
			price_list="Buying",
			supplier=self.prefix,
		)
		with patch.object(frappe, "get_cached_doc") as settings:
			insert_item_price(ctx)
			settings.assert_not_called()

	def test_failed_quote_publication_preserves_existing_prices(self):
		from custom_filters import quote_pricing

		self.save_rule()
		quote = self.order("Supplier Quotation").insert()
		original = quote_pricing._upsert_tier_rule

		def fail_after_upsert(*args):
			original(*args)
			raise frappe.ValidationError

		with patch.object(quote_pricing, "_upsert_tier_rule", side_effect=fail_after_upsert):
			with self.assertRaises(frappe.ValidationError):
				quote_pricing.sync_quotation_tiers(quote)
		rules = frappe.get_all("Pricing Rule", filters={"supplier": self.prefix}, fields=["rate", "priority"])
		self.assertEqual([(row.rate, str(row.priority)) for row in rules], [(19, "1")])

	def test_typed_price_fields_only(self):
		self.activate()
		for dt in (*entry.ORDERS, "Material Request", "Purchase Receipt"):
			for company in (self.company, self.other):
				data = amount_fields.sanitize_document(
					dict(
						doctype=dt,
						company=company,
						grand_total=32,
						custom_payment_status="private",
						items=[dict(rate=16, amount=32, last_purchase_rate=76, valuation_rate=128, qty=2)],
					)
				)
				expected = dt in entry.ORDERS and company == self.company
				self.assertEqual("grand_total" in data, expected)
				self.assertEqual("rate" in data["items"][0], expected)
				self.assertNotIn("last_purchase_rate", data["items"][0])
				self.assertNotIn("valuation_rate", data["items"][0])
				self.assertEqual(data["items"][0]["qty"], 2)
		self.assertEqual(amount_fields.scrub({"rate": 13}, "Purchase Order", self.company), {})
		self.assertNotIn(
			"rate",
			amount_fields.sanitize_document(self.order().as_dict() | {"company": self.other})["items"][0],
		)
		frappe.set_user(self.reader)
		self.assertNotIn(
			"grand_total",
			amount_fields.sanitize_document(
				dict(doctype="Purchase Order", company=self.company, grand_total=185)
			),
		)

	def test_price_fields_respect_native_write_access(self):
		from frappe.model import get_permitted_fields

		for dt in (*entry.ORDERS, "Material Request"):
			fields = get_permitted_fields(dt + " Item", parenttype=dt, permission_type="write")
			self.assertEqual("rate" in fields, dt in entry.ORDERS)
		for dt in ("Item", "Bin"):
			self.assertNotIn("valuation_rate", get_permitted_fields(dt, permission_type="read"))
		with patch.object(orders, "get_permitted_fields", return_value=["qty"]):
			with self.assertRaises(frappe.PermissionError):
				orders.prepare_manual_prices(self.order())
			with self.assertRaises(frappe.PermissionError):
				orders.preview_aggregate_item_pricing(self.order().as_dict())

	def test_rule_change_only_updates_matching_item_and_tiers(self):
		self.activate()
		first = dict(
			rule_type="Tier Table", tiers=[dict(min_qty=1, max_qty=4, rate=15), dict(min_qty=5, rate=11)]
		)
		self.save_rule(**first)
		pricing.save_price(self.prefix + "2", supplier=self.prefix, values={**self.price, **first})
		self.save_rule(rule_type="Tier Table", tiers=[dict(min_qty=1, rate=21)])
		doc = self.order(manual=False, qty=6)
		other = doc.append("items", dict(doc.items[0].as_dict(), name=None, item_code=self.prefix + "2"))
		self.assertEqual(other.qty, 6)
		prices = orders.preview_aggregate_item_pricing(doc.as_dict())["row_updates"]
		self.assertEqual(
			{r["item_code"]: r["rate"] for r in prices}, {self.prefix: 21, self.prefix + "2": 11}
		)

	def test_guard_checks_exact_rpc_and_strips_other_payloads(self):
		self.activate()
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		for cmd in sorted(guard.PRICE_METHODS):
			frappe.local.request = Request(
				EnvironBuilder(path="/api/method/" + cmd, method="POST").get_environ()
			)
			frappe.local.form_dict = frappe._dict(
				company=self.company,
				supplier=self.prefix,
				purchase_order=frappe.as_json(self.order().as_dict()),
			)
			guard.authorize()
			self.assertEqual(
				guard.filter_payload({"message": {"rate": 19}, "docs": [{"rate": 900}]}, cmd),
				{"message": {"rate": 19}},
			)
		frappe.local.form_dict.cmd = guard.PRICE_DIALOG
		with self.assertRaises(frappe.PermissionError):
			guard.authorize()
		frappe.set_user(self.reader)
		frappe.local.request = Request(EnvironBuilder(path="/api/method/" + guard.PRICE_DIALOG).get_environ())
		with self.assertRaises(frappe.PermissionError):
			guard.authorize()
