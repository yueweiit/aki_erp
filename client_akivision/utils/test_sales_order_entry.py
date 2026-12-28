"""Run on an initialized QA site; all business writes are rolled back."""
import unittest
from unittest.mock import patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.desk.search import search_widget
from frappe.handler import check_write_permission, execute_cmd
from frappe.utils import add_days, nowdate
from werkzeug.wrappers import Request, Response

from client_akivision.client_akivision.page.sales_order_entry.sales_order_entry import get_context
from client_akivision.utils import access_policy, amount_guard, item_excel_import, sales_order_fields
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

	def test_default_attribution_and_handoff_through_native_sales_order_save(self):
		source, customer, (user_a, person_a), (user_b, person_b) = self._handoff_fixture()

		with patch.object(access_policy, "enabled", return_value=False), patch("frappe.enqueue"):
			frappe.set_user(user_a)
			self.assertEqual(sales_order_fields.get_customer_default_sales_person(customer.name, 1), person_b)
			automatic = self._save_order(self._handoff_order(source, customer, "CUSTOMER"))
			self.assertEqual(automatic.custom_sales_person, person_b)
			self.assertFalse(frappe.has_permission("Sales Order", "read", doc=automatic.name))
			self.assertEqual(self._protected_rpc(
				"client_akivision.utils.sales_order_fields.get_customer_default_sales_person",
				customer=customer.name, fallback_to_current_user=1,
			), person_b)
			self.assertFalse(self._protected_rpc(
				"frappe.client.has_permission", doctype="Sales Order", docname=automatic.name, perm_type="write",
			)["has_permission"])

			manual = self._save_order(self._handoff_order(source, customer, "MANUAL", person_a))
			self.assertEqual(manual.custom_sales_person, person_a)
			manual.customer = source.customer
			manual.customer_name = source.customer_name
			manual.set("sales_team", [{"sales_person": person_b, "allocated_percentage": 100}])
			manual = self._save_order(manual)
			self.assertEqual([row.sales_person for row in manual.sales_team], [person_a])
			manual.custom_sales_person = person_b
			handoff = self._save_order(manual)
			self.assertEqual(handoff.owner, user_a)
			self.assertEqual([row.sales_person for row in handoff.sales_team], [person_b])
			with self.assertRaises(frappe.PermissionError):
				check_write_permission("Sales Order", handoff.name)

			frappe.set_user(user_b)
			check_write_permission("Sales Order", handoff.name)
			handoff.po_no = customer.customer_name + "-REVIEWED"
			self.assertEqual(self._save_order(handoff, "Submit").docstatus, 1)

			frappe.set_user("Administrator")
			frappe.db.set_value("Customer", customer.name, "custom_responsible_sales_person", None)
			frappe.set_user(user_a)
			self.assertEqual(sales_order_fields.get_customer_default_sales_person(customer.name, 1), person_a)
			fallback = self._save_order(self._handoff_order(source, customer, "ACCOUNT"))
			self.assertEqual(fallback.custom_sales_person, person_a)

			frappe.db.savepoint("recipient_company")
			employee = frappe.db.get_value("Employee", {"user_id": user_b}, "name")
			other_company = frappe.db.get_value("Company", {"name": ["!=", source.company]}, "name")
			frappe.db.set_value("Employee", employee, "company", other_company)
			frappe.flags.get("aki_job_companies", {}).pop(user_b, None)
			fallback.custom_sales_person = person_b
			with self.assertRaises(frappe.PermissionError):
				self._save_order(fallback)
			frappe.db.rollback(save_point="recipient_company")
			frappe.flags.get("aki_job_companies", {}).pop(user_b, None)
			self.assertEqual(fallback.reload().custom_sales_person, person_a)

		frappe.db.set_value("Customer", customer.name, "custom_responsible_sales_person", person_a)
		with patch.object(access_policy, "enabled", return_value=True):
			frappe.db.savepoint("legacy_recipient")
			fallback.custom_sales_person = person_b
			with self.assertRaises(frappe.PermissionError):
				self._save_order(fallback)
			frappe.db.rollback(save_point="legacy_recipient")
			self.assertEqual(fallback.reload().custom_sales_person, person_a)

		frappe.set_user("Administrator")
		frappe.db.set_value("Customer", customer.name, "custom_responsible_sales_person", person_b)
		frappe.db.set_value("Sales Person", person_b, "enabled", 0)
		with patch.object(access_policy, "enabled", return_value=False):
			frappe.set_user(user_a)
			self.assertEqual(sales_order_fields.get_customer_default_sales_person(customer.name, 1), person_a)
			with self.assertRaises(frappe.ValidationError):
				self._save_order(self._handoff_order(source, customer, "DISABLED", person_b))

	def test_project_order_handoff_checks_the_recipient_before_changing_attribution(self):
		source, customer, (user_a, person_a), (user_b, person_b) = self._handoff_fixture()
		project = frappe.get_doc({
			"doctype": "Project", "name": customer.customer_name + "-P",
			"project_name": customer.customer_name + "-P", "company": source.company,
			"customer": customer.name, "owner": user_a, "custom_project_leader": user_a, "status": "Open",
		})
		project.db_insert()

		with patch.object(access_policy, "enabled", return_value=False), patch("frappe.enqueue"):
			frappe.set_user(user_a)
			order = self._handoff_order(source, customer, "PROJECT", person_a)
			order.project = project.name
			draft = self._save_order(order)
			draft.custom_sales_person = person_b
			with self.assertRaisesRegex(
				frappe.PermissionError, frappe._("The selected Business Person cannot access the linked Project.")
			):
				self._save_order(draft)
			self.assertEqual(draft.reload().custom_sales_person, person_a)

			frappe.set_user("Administrator")
			project.append("users", {"user": user_b}).db_insert()
			frappe.set_user(user_a)
			draft.custom_sales_person = person_b
			handoff = self._save_order(draft)
			self.assertEqual(handoff.custom_sales_person, person_b)

			frappe.set_user(user_b)
			handoff.po_no = customer.customer_name + "-PROJECT-REVIEWED"
			self.assertEqual(self._save_order(handoff, "Submit").docstatus, 1)

	def test_saved_automatic_person_follows_customer_switch_and_manual_person_stays(self):
		source, customer, (user_a, person_a), (_, person_b) = self._handoff_fixture()
		first = self._handoff_customer(customer.customer_name + "-FIRST", person_a)

		with patch.object(access_policy, "enabled", return_value=False), patch("frappe.enqueue"):
			frappe.set_user(user_a)
			automatic = self._save_order(self._handoff_order(source, first, "AUTO"))
			self.assertEqual(automatic.custom_sales_person, person_a)
			self.assertEqual(automatic.custom_aki_default_sales_person, person_a)
			automatic.customer = customer.name
			automatic.customer_name = customer.customer_name
			automatic = self._save_order(automatic)
			self.assertEqual(automatic.custom_sales_person, person_b)
			self.assertEqual(automatic.custom_aki_default_sales_person, person_b)

			manual = self._save_order(self._handoff_order(source, first, "MANUAL", person_a))
			self.assertFalse(manual.custom_aki_default_sales_person)
			manual.customer = customer.name
			manual.customer_name = customer.customer_name
			manual = self._save_order(manual)
			self.assertEqual(manual.custom_sales_person, person_a)
			self.assertFalse(manual.custom_aki_default_sales_person)

	def test_changing_customer_keeps_explicit_allocations_for_existing_team(self):
		source, customer, (user_a, person_a), (_, person_b) = self._handoff_fixture()
		second = self._handoff_customer(customer.customer_name + "-SPLIT", person_a)

		with patch.object(access_policy, "enabled", return_value=False), patch("frappe.enqueue"):
			order = self._handoff_order(source, customer, "SPLIT", person_a)
			order.append("sales_team", {"sales_person": person_a, "allocated_percentage": 55})
			order.append("sales_team", {"sales_person": person_b, "allocated_percentage": 45})
			draft = self._save_order(order)

			frappe.set_user(user_a)
			draft.customer = second.name
			draft.customer_name = second.customer_name
			draft.sales_team[0].allocated_percentage = 20
			draft.sales_team[1].allocated_percentage = 80
			saved = self._save_order(draft)
			self.assertEqual(saved.customer, second.name)
			self.assertEqual(
				[(row.sales_person, row.allocated_percentage) for row in saved.sales_team],
				[(person_a, 20), (person_b, 80)],
			)

	def _handoff_fixture(self):
		source = frappe.get_doc("Sales Order", frappe.db.get_value("Sales Order", {}, "name"))
		prefix = "ENTRY-HANDOFF-" + frappe.generate_hash(length=8)
		first = self._linked_sales_user(prefix + "-A", source.company)
		second = self._linked_sales_user(prefix + "-B", source.company)
		return source, self._handoff_customer(prefix, second[1]), first, second

	def _handoff_customer(self, name, sales_person):
		return frappe.get_doc({
			"doctype": "Customer",
			"customer_name": name,
			"customer_type": "Company",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}),
			"custom_responsible_sales_person": sales_person,
		}).insert()

	def _handoff_order(self, source, customer, reference, sales_person=None):
		doc = frappe.copy_doc(source)
		doc.name = "new-sales-order-" + frappe.generate_hash(length=10)
		doc.docstatus = 0
		doc.status = "Draft"
		doc.customer = customer.name
		doc.customer_name = customer.customer_name
		doc.customer_address = doc.shipping_address_name = doc.contact_person = doc.project = None
		doc.po_no = f"{customer.customer_name}-{reference}"
		doc.transaction_date = nowdate()
		doc.delivery_date = add_days(nowdate(), 5)
		doc.payment_terms_template = None
		doc.custom_sales_person = sales_person
		doc.set("payment_schedule", [])
		doc.set("sales_team", [])
		for row in doc.items:
			row.project = row.prevdoc_docname = row.quotation_item = None
			row.delivery_date = doc.delivery_date
		return doc

	def _save_order(self, doc, action="Save"):
		frappe.local.response = frappe._dict(docs=[])
		savedocs(frappe.as_json(doc.as_dict()), action)
		return frappe.get_doc("Sales Order", frappe.local.response.docs[0].name)

	def _protected_rpc(self, method, **args):
		request = Request.from_values(path="/api/method/" + method, method="POST")
		with (
			patch.object(amount_guard.policy, "enabled", return_value=True),
			patch.object(frappe.local, "request", request, create=True),
			patch.object(frappe.local, "form_dict", frappe._dict(args)),
			patch.dict(frappe.flags),
		):
			amount_guard.authorize()
			result = execute_cmd(method)
			response = Response(frappe.as_json({"message": result}), mimetype="application/json")
			amount_guard.after_request(response)
			self.assertEqual(response.status_code, 200)
			return response.get_json()["message"]

	def _linked_sales_user(self, prefix, company):
		user = frappe.get_doc({
			"doctype": "User", "email": prefix.lower() + "@example.test", "first_name": prefix,
			"user_type": "System User", "enabled": 1, "send_welcome_email": 0,
			"role_profiles": [{"role_profile": "AKI Sales"}],
		}).insert()
		employee = frappe.get_doc({
			"doctype": "Employee", "name": prefix + "-EMP", "first_name": prefix,
			"company": company, "user_id": user.name, "status": "Active",
		})
		employee.db_insert()
		person = frappe.get_doc({
			"doctype": "Sales Person", "name": prefix + "-SP", "sales_person_name": prefix,
			"employee": employee.name, "enabled": 1, "is_group": 0,
		})
		person.db_insert()
		return user.name, person.name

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
