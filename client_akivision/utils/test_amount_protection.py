"""Rollback-only verification on AKI local fixtures. No actual delivery or mail."""

from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.email.doctype.email_queue.email_queue import EmailQueue, QueueBuilder, SendMailContext
from frappe.utils import CallbackManager, add_days, get_datetime, today
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request, Response

from client_akivision.client_akivision.api import operations_kpi_protected as dashboard
from client_akivision.client_akivision.api import unified_sales_orders
from client_akivision.utils import amount_fields as fields
from client_akivision.utils import amount_guard as guard
from client_akivision.utils import amount_output as output
from client_akivision.utils import amount_protection as policy
from client_akivision.utils import amount_review as review
from client_akivision.utils import inventory_navigation, job_home, kpi_page_permissions


class TestAmountProtection(TestCase):
	def setUp(self):
		if frappe.local.site not in {"aki.localhost", "aki-access-qa.localhost"}:
			self.skipTest("Requires AKI's local test fixtures")
		self.actor = frappe.session.user
		frappe.set_user("Administrator")
		self.addCleanup(self.restore)
		policy.invalidate()
		self.settings = frappe.get_single(policy.SETTINGS)
		if self.settings.enabled or self.settings.grants:
			self.skipTest("Requires a clean inactive local policy")
		self.company = frappe.db.get_value("Sales Order", {"docstatus": 1}, "company")
		if not self.company:
			self.skipTest("Requires a submitted sample order")

	def restore(self):
		frappe.db.rollback()
		for k in (
			"aki_protected_save",
			"aki_amount_dt",
			"aki_amount_route",
			"aki_amount_notice",
			"aki_kpi_company",
		):
			frappe.flags.pop(k, None)
		frappe.set_user(self.actor)
		policy.invalidate()
		frappe.clear_messages()

	def activate(self, **rights):
		if rights:
			self.settings.append("grants", dict(company=self.company, user="Administrator", **rights))
		self.settings.enabled = 1
		self.settings.save()

	def close(self):
		self.settings.set("__confirm_amount_exit", 1)
		self.settings.enabled = 0
		self.settings.save()

	def copy_order(self, dt):
		source = frappe.db.get_value(dt, {"docstatus": 1, "company": self.company}, "name")
		doc = frappe.copy_doc(frappe.get_doc(dt, source))
		doc.po_no = "AKI-TEST-MONEY-ROLLBACK"
		doc.transaction_date = today()
		# Let ERPNext generate and validate terms for the new date, not the fixture's original due dates.
		doc.set("payment_schedule", [])
		doc.schedule_date = doc.delivery_date = add_days(today(), 10)
		for row in doc.items:
			row.sales_order = row.material_request = row.material_request_item = None
			row.schedule_date = row.delivery_date = doc.delivery_date
		return doc.insert()

	def test_default_company_and_expiry(self):
		self.assertTrue(policy.allowed(None, "finance"))
		self.activate(sales=1, review_sales=1)
		self.assertTrue(policy.allowed(self.company, "sales"))
		self.assertFalse(policy.allowed(self.company, "sales", output=True))
		self.assertFalse(policy.allowed(None, "sales"))
		self.assertFalse(policy.allowed("other", "sales"))
		self.assertFalse(policy.allowed(self.company, "purchase"))
		self.settings.grants[0].expires_on = add_days(today(), -1)
		self.settings.save()
		self.assertFalse(policy.reviewer("Sales Order", self.company))
		self.assertFalse(policy.allowed(self.company, "sales"))

	def test_wrong_grants_and_scope(self):
		self.activate()
		with self.assertRaises(frappe.ValidationError):
			self.settings.enabled = 0
			self.settings.save()
		r = self.settings.append("grants", dict(company=self.company, user="Administrator", review_sales=1))
		with self.assertRaises(frappe.ValidationError):
			policy.validate_grants([r])
		r.sales = 1
		with self.assertRaises(frappe.ValidationError):
			policy.validate_grants([r, r])
		with self.assertRaises(frappe.PermissionError):
			frappe.set_user("Guest")
			policy.inspect_access()

	def test_old_and_generated_drafts_after_deactivation(self):
		old = self.copy_order("Sales Order")
		self.activate()
		auto = self.copy_order("Purchase Order")
		review.register_new(auto)
		self.assertTrue(review.pending(old))
		self.assertTrue(review.pending(auto))
		self.assertEqual(get_datetime(old.modified), frappe.db.get_value(old.doctype, old.name, "modified"))
		self.close()
		self.assertEqual(
			1, frappe.db.count(policy.REVIEW, {"voucher_type": auto.doctype, "voucher_no": auto.name})
		)
		self.assertIn(auto.name, review.pending_purchase_orders()["names"])
		self.assertIn(old.name, [r["number"] for r in unified_sales_orders.get_orders(review_only=1)["rows"]])
		for doc in [old, auto]:
			with self.assertRaises(frappe.PermissionError):
				review.before_submit(doc)
		self.assertFalse(review.pending(self.copy_order("Sales Order")))
		self.settings.append(
			"grants",
			dict(
				user="Administrator",
				company=self.company,
				sales=1,
				purchase=1,
				review_sales=1,
				review_purchase=1,
			),
		)
		self.settings.save()
		for doc in [old, auto]:
			for item in doc.items:
				item.rate = item.rate or 1
			doc.submit()
			self.assertFalse(review.open_review(doc.doctype, doc.name))
			self.assertEqual(
				"Administrator",
				frappe.db.get_value(policy.REVIEW, review.key(doc.doctype, doc.name), "reviewed_by"),
			)

	def test_original_prices_and_native_totals_survive(self):
		self.activate()
		for dt in policy.ORDERS:
			doc = self.copy_order(dt)
			original = doc.items[0].rate
			frappe.flags.aki_protected_save = dt
			doc.items[0].rate = 879654
			doc.items[0].is_free_item = 1
			doc.save()
			doc.reload()
			self.assertEqual(original, doc.items[0].rate)
			self.assertFalse(doc.items[0].is_free_item)
			self.assertNotIn("grand_total", fields.sanitize_document(doc.as_dict()))
			with self.assertRaises(frappe.PermissionError):
				review.before_submit(doc)
			frappe.flags.pop("aki_protected_save", None)

	def test_price_reader_cannot_review_and_zero_needs_confirmation(self):
		self.activate(sales=1)
		doc = self.copy_order("Sales Order")
		self.assertFalse(review.can_review(doc))
		self.settings.grants[0].review_sales = 1
		self.settings.save()
		self.assertTrue(review.can_review(doc))
		doc.items[0].rate = 0
		with self.assertRaises(frappe.ValidationError):
			review.before_submit(doc)
		self.assertTrue(review.pending(doc))

	def test_direct_submission_registers_review_before_locking_it(self):
		self.activate(sales=1, review_sales=1)
		doc = frappe.copy_doc(self.copy_order("Sales Order"))
		doc.po_no = "AKI-TEST-MONEY-DIRECT"
		for row in doc.items:
			row.rate = row.rate or 1
		read_review = review.open_review

		def check_registration(doctype, name, *, lock=False):
			if lock:
				self.assertTrue(frappe.db.exists(policy.REVIEW, review.key(doctype, name)))
			return read_review(doctype, name, lock=lock)

		with patch.object(review, "open_review", side_effect=check_registration) as read:
			doc.submit()
		read.assert_any_call(doc.doctype, doc.name, lock=True)
		self.assertEqual(
			frappe.db.get_value(policy.REVIEW, review.key(doc.doctype, doc.name), "reviewed_by"), policy.ADMIN
		)

	def test_generated_descriptions_and_serialized_amounts(self):
		self.activate(sales=1)
		for dt, key in (
			("Company", "sales_monthly_history"),
			("Stock Ledger Entry", "stock_queue"),
			("Payment Entry", "remarks"),
			("Journal Entry", "remark"),
			("GL Entry", "remarks"),
		):
			with self.subTest(doctype=dt):
				data = {"doctype": dt, "company": self.company, key: "sensitive", "name": "TEST"}
				doc = guard.filter_payload({"docs": [data]}, guard.LOAD)["docs"][0]
				self.assertNotIn(key, doc)
				self.assertNotIn(key, guard._rows([data], dt)[0])
				self.assertNotIn(key, fields.scrub(data))
				listdata = {"keys": list(data), "values": [list(data.values())]}
				self.assertEqual(guard._rows(listdata, dt)["values"][0], [dt, self.company, None, "TEST"])
				with self.assertRaises(frappe.PermissionError):
					guard.guard_query(frappe._dict(doctype=dt, filters={key: "x"}), "frappe.client.get_list")
		self.assertEqual(fields.scrub({"remarks": "safe"}, "Sales Order")["remarks"], "safe")
		self.settings.grants[0].cost = self.settings.grants[0].finance = 1
		self.settings.save()
		for dt, field in (("Payment Entry", "remarks"), ("Stock Ledger Entry", "stock_queue")):
			data = {"doctype": dt, "company": self.company, field: "visible"}
			self.assertIn(field, fields.sanitize_document(data))
			data["company"] = "other"
			self.assertNotIn(field, fields.sanitize_document(data))

	def test_non_price_master_fields_survive_blind_save(self):
		self.activate()
		for dt, payload in (
			("Price List", dict(price_list_name="Demo", currency="CNY")),
			(
				"Item Attribute",
				dict(
					attribute_name="Colour", item_attribute_values=[dict(attribute_value="Blue", abbr="BL")]
				),
			),
		):
			doc = frappe.get_doc(dict(doctype=dt, name="TEST", **payload))
			frappe.flags.aki_protected_save = dt
			fields.protect_inputs(doc)
			doc._validate_mandatory()
			read = fields.sanitize_document(doc.as_dict())
			if dt == "Price List":
				self.assertEqual(read["price_list_name"], "Demo")
			else:
				self.assertEqual(read["item_attribute_values"][0]["attribute_value"], "Blue")
		for dt, field in (
			("Customer", "payment_terms"),
			("Supplier", "custom_review_total_orders"),
			("User Permission", "for_value"),
			("Quality Inspection", "reading_value"),
		):
			self.assertFalse(fields.classify(dt, field))
			self.assertTrue(fields.classify(dt, field, "Currency"))

	def test_submitted_orders_recover_header_and_child_amounts(self):
		doc = self.copy_order("Sales Order")
		doc.submit()
		doc.reload()
		self.activate()
		frappe.flags.aki_protected_save = doc.doctype
		edited = frappe.get_doc(fields.sanitize_document(doc.as_dict()))
		edited.po_no = "TEST-UPDATED"
		edited.items[0].rate = 87654
		edited.save()
		edited.reload()
		self.assertEqual(edited.po_no, "TEST-UPDATED")
		self.assertEqual(edited.grand_total, doc.grand_total)
		self.assertEqual(edited.items[0].rate, doc.items[0].rate)

	def test_submitted_work_order_and_receipt_preserve_hidden_costs(self):
		self.activate()
		for dt, field in (("Work Order", "custom_actual_labor_cost"), ("Purchase Receipt", "valuation_rate")):
			with self.subTest(doctype=dt):
				name = frappe.db.get_value(dt, {"company": self.company, "docstatus": 1}, "name")
				if not name:
					self.skipTest("Requires submitted production and receiving fixtures")
				doc = frappe.get_doc(dt, name)
				row = doc if dt == "Work Order" else doc.items[0]
				frappe.db.set_value(row.doctype, row.name, field, 72, update_modified=False)
				doc.reload()
				frappe.flags.aki_protected_save = dt
				edited = frappe.get_doc(fields.sanitize_document(doc.as_dict()))
				if dt == "Work Order":
					edited.custom_actual_labor_hours = 8
				else:
					edited.items[0].valuation_rate = 999
				edited.save()
				self.assertEqual(frappe.db.get_value(row.doctype, row.name, field), 72)

	def test_mixed_list_and_history(self):
		self.activate(sales=1)
		dt = "Sales Order"
		data = {
			"keys": ["company", "grand_total", "custom_gross_profit"],
			"values": [[self.company, 9, 7], ["other", 9, 7]],
		}
		self.assertEqual(guard._rows(data, dt)["values"], [[self.company, 9, None], ["other", None, None]])
		data = {
			"docs": [
				{"doctype": dt, "company": "other", "items": [{"rate": 78, "item_code": "ABC", "qty": 2}]}
			],
			"docinfo": {"versions": [{"data": "private"}], "comments": ["private"]},
		}
		response = guard.filter_payload(data, guard.LOAD)
		self.assertEqual(response["docs"][0]["items"], [{"item_code": "ABC", "qty": 2}])
		self.assertNotIn("private", str(response))
		self.assertFalse(unified_sales_orders.get_orders()["read_amounts"])
		self.assertTrue(unified_sales_orders.get_orders(company=self.company)["read_amounts"])

	def test_restricted_filters_and_unexpected_output(self):
		self.activate()
		for params in [
			{"fields": ["grand_total as total"]},
			{"filters": {"grand_total": [">", 42]}},
			{"order_by": "grand_total desc"},
			{"pluck": "rate"},
		]:
			with self.assertRaises(frappe.PermissionError):
				guard.guard_query(frappe._dict(doctype="Sales Order", **params), "frappe.client.get_list")
		frappe.flags.aki_amount_route = guard.LOAD
		for mime, body in [("application/pdf", "private"), ("application/json", "broken private")]:
			result = Response(body, content_type=mime)
			guard.after_request(result)
			self.assertEqual(result.status_code, 403)
			self.assertNotIn(b"private", result.data)

	def test_output_is_separate_and_rechecked(self):
		self.activate(sales=1)
		doc = self.copy_order("Sales Order")
		with self.assertRaises(frappe.PermissionError):
			output.sheet(doc.doctype, doc.name, priced=True)
		plain = output.sheet(doc.doctype, doc.name)
		self.assertTrue(plain[-1])
		self.assertNotIn(frappe._("Rate"), plain[1])
		self.settings.grants[0].allow_output = 1
		self.settings.save()
		rows = output.sheet(doc.doctype, doc.name, priced=True, action="export")
		self.assertTrue(output._excel(rows).startswith(b"PK"))
		self.assertGreater(len(rows[-1]), len(plain[-1]))
		with patch.object(frappe, "enqueue") as enqueue:
			output.email(doc.doctype, doc.name, "receiver@example.invalid")
			self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])
		self.settings.grants[0].allow_output = 0
		self.settings.save()
		with patch.object(frappe, "sendmail") as send:
			with self.assertRaises(frappe.PermissionError):
				output.send_sheet(doc.doctype, doc.name, "receiver@example.invalid", "Administrator")
			send.assert_not_called()

	def test_role_grants_do_not_create_document_permissions(self):
		operator = next(
			(
				r["user"]
				for r in policy.inspect_access()["rows"]
				if r["user"] != "Administrator" and "AKI Warehouse Operator" in r["roles"]
			),
			None,
		)
		if not operator:
			self.skipTest("No warehouse role fixture")
		self.settings.append(
			"grants", dict(user=operator, company=self.company, purchase=1, review_purchase=1)
		)
		self.activate()
		doc = self.copy_order("Purchase Order")
		frappe.set_user(operator)
		self.assertTrue(policy.reviewer(doc.doctype, self.company))
		doc.flags.ignore_permissions = True
		self.assertFalse(review.can_review(doc))
		self.assertFalse(frappe.has_permission(policy.SETTINGS, "write"))
		with self.assertRaises(frappe.PermissionError):
			policy.inspect_access()

	def test_search_link_has_no_price_descriptions(self):
		from frappe.desk.search import search_link

		self.activate()
		form = frappe._dict(doctype="Purchase Order")
		cmd = "frappe.desk.search.search_link"
		guard.guard_query(form, cmd)
		self.assertEqual(form.query, "client_akivision.utils.amount_guard.search_document_names")
		results = search_link(form.doctype, "", query=form.query)
		self.assertTrue(results)
		self.assertNotIn("description", guard.filter_payload({"message": results}, cmd)["message"][0])

	def test_no_amount_in_dashboard_or_untyped_item_response(self):
		self.activate()
		result = fields.scrub(
			{
				"dashboard_info": [{"billing_this_year": 800}],
				"qty": 3,
				"price_list_rate": 34,
				"in_words": "secret",
				"credits": [{"outstanding_amount": 93}],
			}
		)
		self.assertEqual(result, {"qty": 3, "credits": [{}]})

	def mail(self, reference=None):
		msg = frappe.new_doc("Email Queue")
		msg.sender = "test@example.invalid"
		msg.message = "synthetic"
		msg.set_recipients(["receiver@example.invalid"])
		if reference:
			msg.reference_doctype, msg.reference_name = reference
		return msg.insert()

	@staticmethod
	def synthetic_queue(builder, include_recipients=True):
		# Exercise native queue creation and callbacks without an email account.
		return {
			"sender": "test@example.invalid",
			"message": "synthetic",
			"reference_doctype": builder.reference_doctype,
			"reference_name": builder.reference_name,
			"unsubscribe_params": {},
		}

	def test_mail_queue_holds_unverified_business_output(self):
		existing = self.mail()
		partial = self.mail()
		partial.db_set("status", "Partially Sent")
		self.activate()
		self.assertEqual(partial.reload().status, "Error")
		with patch.object(EmailQueue, "send") as send:
			for msg in (existing, self.mail(), self.mail(("Sales Order", "test"))):
				msg.send(force_send=True)
				send.assert_not_called()
				msg.reload()
				self.assertEqual(msg.status, "Error")
				self.assertFalse(msg.is_to_be_sent())
			self.close()
			self.assertFalse(existing.reload().is_to_be_sent())
			self.assertFalse(partial.reload().is_to_be_sent())
			self.assertTrue(self.mail().is_to_be_sent())

	def test_controlled_mail_sends_once_in_worker_and_logs_only_success(self):
		self.activate(sales=1, allow_output=1)
		doc = self.copy_order("Sales Order")
		callbacks = CallbackManager()

		def offline(ctx):
			ctx.email_account_doc = frappe._dict(append_emails_to_sent_folder=False)

		# Keep the native Sending/Sent/Error transition and isolate both the
		# transport and the native sender's intermediate database commits.
		with (
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "after_commit", callbacks),
			patch.object(QueueBuilder, "as_dict", self.synthetic_queue),
			patch.object(EmailQueue, "can_send_now", return_value=True) as can_send,
			patch.object(SendMailContext, "fetch_outgoing_server", offline),
			patch.object(SendMailContext, "build_message", return_value=b"synthetic"),
			patch.object(SendMailContext, "notify_failed_email"),
			patch("frappe.email.doctype.email_queue.email_queue.get_hook_method") as hook,
			patch.object(output, "make_access_log") as log,
		):
			send = hook.return_value
			args = (doc.doctype, doc.name, "receiver@example.invalid", "Administrator")
			output.send_sheet(*args)
			callbacks.run()
			send.assert_called_once()
			self.assertEqual(send.call_args.args[0].reload().status, "Sent")
			log.assert_called_once()
			can_send.return_value = False
			with self.assertRaises(frappe.ValidationError):
				output.send_sheet(*args)
			log.assert_called_once()
			send.assert_called_once()
			can_send.return_value = True
			send.side_effect = RuntimeError("Offline delivery failed")
			with self.assertRaisesRegex(RuntimeError, "Offline delivery failed"):
				output.send_sheet(*args)
			self.assertEqual(send.call_args.args[0].reload().status, "Error")
			log.assert_called_once()

	def test_system_mail_permit_is_bound_to_exact_queue_and_recipient(self):
		self.activate()
		callbacks = CallbackManager()
		user = frappe.new_doc("User")
		user.email = "receiver@example.invalid"
		with (
			patch.object(frappe.db, "after_commit", callbacks),
			patch("frappe.utils.jinja.get_email_from_template", return_value=("Dummy", "Dummy")),
			patch.object(QueueBuilder, "as_dict", self.synthetic_queue),
			patch.object(EmailQueue, "can_send_now", return_value=True),
			patch.object(EmailQueue, "send") as send,
		):
			msg = user.send_login_mail("Test", "password_reset", {}, now=True)
			self.mail().send()
			send.assert_not_called()
			callbacks.run()
			msg.send()
			send.assert_called_once()
			wrong = user.send_login_mail("Test", "new_user", {})
			wrong.recipients[0].recipient = "other@example.invalid"
			callbacks.run()
			send.assert_called_once()

	def test_verification_mail_only_during_login_for_the_verified_account(self):
		self.activate()
		callbacks = CallbackManager()
		for key in ("request", "response", "login_manager"):
			self.addCleanup(setattr, frappe.local, key, getattr(frappe.local, key, None))
		frappe.local.request = Request(EnvironBuilder(path="/api/method/login").get_environ())
		frappe.local.response = frappe._dict()
		frappe.local.login_manager = None
		recipient = "receiver@example.invalid"
		with (
			patch.object(frappe.db, "after_commit", callbacks),
			patch.object(QueueBuilder, "as_dict", self.synthetic_queue),
			patch.object(EmailQueue, "can_send_now", return_value=True),
			patch.object(EmailQueue, "send") as send,
		):
			for address in (recipient, "other@example.invalid"):
				frappe.sendmail(recipients=address, subject="Test", message="Test", delayed=False)
			frappe.local.login_manager = frappe._dict(user="test-login")
			frappe.local.response.verification = {"method": "Email", "token_delivery": True}
			frappe.sendmail(recipients=recipient, subject="Unrelated", message="Test", now=True)
			send.assert_not_called()
			with patch.object(frappe.db, "get_value", return_value=recipient) as lookup:
				callbacks.run()
				lookup.assert_any_call("User", "test-login", "email")
			send.assert_called_once()

	def test_inventory_is_quantity_only_even_for_an_admin(self):
		self.activate()
		payload = {
			"message": {
				"columns": [
					{"fieldname": "actual_qty"},
					{"fieldname": "valuation_rate", "fieldtype": "Currency"},
				],
				"result": [{"actual_qty": 22, "valuation_rate": 97, "hidden_amount": 910}],
				"chart": {"value": 90},
			}
		}
		result = guard.filter_payload(payload, guard.STOCK_REPORT)["message"]
		self.assertEqual(result["result"], [{"actual_qty": 22}])
		self.assertNotIn("chart", result)
		self.assertEqual(len(result["columns"]), 1)

	def test_role_entry_then_reviewer_on_original_draft(self):
		from client_akivision.utils import access_policy, job_profiles
		from client_akivision.utils import order_record_permissions as scope

		users = policy.inspect_access()["rows"]
		self.activate()
		for role, dt in (("Sales User", "Sales Order"), ("Purchase User", "Purchase Order")):
			template = frappe.get_doc(dt, frappe.db.get_value(dt, {"docstatus": 1, "company": self.company}))
			# A multi-company fixture may start with administrators and unrelated
			# employees. Exercise the original blind workflow with an ordinary role.
			user = next((r["user"] for r in users if role in r["roles"]
				and not access_policy.is_admin(r["user"])
				and job_profiles.BUY not in job_profiles.assigned(r["user"])
				and frappe.has_permission(dt, "read", doc=template, user=r["user"])
				and frappe.has_permission("Company", "read", doc=self.company, user=r["user"])), None)
			if not user:
				self.skipTest("Requires ordinary sales and purchasing users assigned to this company")
			frappe.set_user(user)
			party = "customer" if dt == "Sales Order" else "supplier"
			future = add_days(today(), 30)
			doc = frappe.new_doc(dt)
			doc.company = self.company
			doc.set(party, frappe.get_list(party.title(), pluck="name", page_length=1)[0])
			doc.transaction_date = today()
			doc.delivery_date = doc.schedule_date = future
			if dt == "Sales Order":
				doc.order_type = "Sales"
				doc.po_no = "AKI-TEST-ROLLBACK"
				doc.custom_sales_person = scope.get_current_sales_person()
			else:
				doc.custom_procurement_specialist = scope.get_current_employee()
			row = template.items[0]
			doc.currency = template.currency
			doc.append(
				"items",
				dict(
					qty=2,
					item_code=row.item_code,
					warehouse=row.warehouse,
					rate=9123748,
					delivery_date=future,
					schedule_date=future,
				),
			)
			frappe.flags.aki_protected_save = dt
			doc.insert()
			self.assertNotEqual(doc.items[0].rate, 9123748)
			self.assertTrue(review.pending(doc))
			self.assertFalse(review.can_review(doc))
			self.assertTrue(output.sheet(dt, doc.name))
			frappe.flags.pop("aki_protected_save")
			frappe.set_user("Administrator")
			category = policy.ORDERS[dt]
			self.settings.append(
				"grants", dict(user=user, company=self.company, **{category: 1, "review_" + category: 1})
			)
			self.settings.save()
			frappe.set_user(user)
			saved = frappe.get_doc(dt, doc.name)
			self.assertTrue(review.can_review(saved))
			saved.items[0].rate = 19
			saved.save()
			saved.submit()
			self.assertEqual(saved.docstatus, 1)
			self.assertEqual(
				frappe.db.get_value(policy.REVIEW, review.key(dt, doc.name), "reviewed_by"), user
			)
			frappe.set_user("Administrator")

	def authorize(self, cmd, **args):
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		self.addCleanup(setattr, frappe.local, "form_dict", frappe.local.form_dict)
		frappe.local.request = Request(EnvironBuilder(path="/api/method/" + cmd).get_environ())
		frappe.local.form_dict = frappe._dict(args)
		guard.authorize()

	def test_dashboard_landing_follows_saved_grants_on_cached_boot(self):
		from copy import deepcopy

		from frappe.boot import get_bootinfo

		page = kpi_page_permissions.DASHBOARD_PAGE
		boot = get_bootinfo()

		def landing():
			current = deepcopy(boot)
			inventory_navigation.configure(current)
			job_home.extend_bootinfo(current)
			target = current.aki_job_home.get("target") or {}
			return page in current.page_info, target.get("entity") == page

		self.assertEqual(landing(), (True, True))
		self.activate()
		self.assertEqual(landing(), (False, False))
		self.authorize(guard.LOAD, doctype=policy.SETTINGS)
		with self.assertRaises(frappe.PermissionError):
			self.authorize("frappe.desk.desk_page.getpage", name=page)
		self.settings.append("grants", dict(company=self.company, user="Administrator", sales=1))
		self.settings.save()
		self.assertEqual(landing(), (True, True))
		self.assertEqual(policy.context()["dashboard_companies"], [self.company])
		self.settings.grants[0].expires_on = add_days(today(), -1)
		self.settings.save()
		self.assertEqual(landing(), (False, False))
		with self.assertRaises(frappe.PermissionError):
			dashboard.get_dashboard_data({"company": self.company})
		self.close()
		self.assertEqual(landing(), (True, True))
		with self.assertRaises(frappe.PermissionError):
			dashboard.get_dashboard_data({"company": self.company})

	def test_protected_dashboard_only_serves_authorized_company_and_rpc(self):
		self.activate(sales=1, review_sales=1, allow_output=1)
		self.authorize("frappe.desk.desk_page.getpage", name=kpi_page_permissions.DASHBOARD_PAGE)
		for method in (
			"operations_kpi.get_kpi_dashboard_data",
			"operations_kpi_cost.get_cost_dashboard_data",
			"operations_kpi_export.export_kpi_dashboard",
			"operations_kpi_cost_export.export_cost_dashboard",
		):
			with self.subTest(method=method), self.assertRaises(frappe.PermissionError):
				self.authorize("client_akivision.client_akivision.api." + method)
		with self.assertRaises(frappe.PermissionError):
			self.authorize("frappe.desk.desk_page.getpage", name="business-form-overview")
		with self.assertRaises(frappe.PermissionError):
			dashboard.kpi.get_kpi_dashboard_data({"company": self.company})
		for company in ("other", "", None, [self.company]):
			with self.subTest(company=company), self.assertRaises(frappe.PermissionError):
				dashboard.get_dashboard_data({"company": company})
		self.authorize(guard.PROTECTED_KPI)
		data = dashboard.get_dashboard_data(frappe.as_json({"company": self.company, "finance": True}))
		self.assertEqual(set(data), {"filters", "sales", "delivery", "show_cost"})
		self.assertFalse(data["show_cost"])
		response = Response(
			frappe.as_json({"message": data, "docs": [{"amount": 123}]}), mimetype="application/json"
		)
		guard.after_request(response)
		self.assertEqual(response.status_code, 200)
		self.assertEqual(set(response.get_json()), {"message"})
		self.assertIn("total_sales_amount", response.get_json()["message"]["sales"])
		with self.assertRaises(frappe.PermissionError):
			guard.filter_payload({"message": {"filters": {"company": "other"}}}, guard.PROTECTED_KPI)

	def test_dashboard_grants_cannot_replace_role_source_or_company_access(self):
		self.activate(sales=1)
		params = {"company": self.company}
		for check in (
			patch.object(kpi_page_permissions, "has_dashboard_roles", return_value=False),
			patch.object(frappe, "has_permission", side_effect=lambda dt, *a, **kw: dt != "Sales Order"),
			patch.object(frappe, "get_list", return_value=[]),
		):
			with check:
				self.assertFalse(kpi_page_permissions.can_open_dashboard())
				with self.assertRaises(frappe.PermissionError):
					dashboard.get_dashboard_data(params)
		with patch.object(
			frappe.get_cached_doc("Page", kpi_page_permissions.DASHBOARD_PAGE),
			"is_permitted",
			return_value=False,
		):
			with self.assertRaises(frappe.PermissionError):
				dashboard.get_dashboard_data(params)

	def test_dashboard_mixed_panels_never_combine_grants_from_different_companies(self):
		self.activate(purchase=1)
		params = {"company": self.company, "from_date": today(), "to_date": today()}
		data = dashboard.get_dashboard_data(params)
		self.assertIn("purchase_in_transit_amount", data["operations"])
		self.assertNotIn("realtime_inventory_amount", data["operations"])
		self.assertFalse({"receivable", "high_tech", "sales"} & data.keys())
		grant = self.settings.grants[0]
		grant.purchase, grant.cost, grant.finance = 0, 1, 1
		self.settings.save()
		with patch.object(policy, "grants", return_value={**policy.grants(), "other": frozenset({"profit"})}):
			data = dashboard.get_dashboard_data(params)
			self.assertIn("realtime_inventory_amount", data["operations"])
			self.assertIn("receivable", data)
			self.assertNotIn("purchase_in_transit_amount", data["operations"])
			self.assertFalse({"delayed_suppliers", "salesperson", "sales", "year_over_year"} & data.keys())
			self.assertFalse(data["show_cost"])
			with self.assertRaises(frappe.PermissionError):
				dashboard.get_dashboard_data(params, section="cost")
		grant.profit, grant.sales = 1, 1
		self.settings.save()
		data = dashboard.get_dashboard_data(params)
		self.assertTrue(data["show_cost"])
		self.assertIn("salesperson", data)
		self.assertEqual(dashboard.get_dashboard_data(params, section="cost")["schema_version"], "cost-v1")
		with self.assertRaises(frappe.PermissionError):
			dashboard.get_dashboard_data(params, section="export")

	def test_admin_management_and_queue_metadata_are_scoped(self):
		self.activate()
		for dt in guard.ADMIN_FORMS:
			self.authorize(guard.LOAD, doctype=dt)
			self.authorize(guard.SAVE, doc=frappe.as_json({"doctype": dt}), action="Save")
		self.authorize("run_doc_method", method="populate_role_profile_roles", docs='{"doctype":"User"}')
		self.authorize(guard.LOAD, doctype="Email Queue")
		data = {"doctype": "Email Queue", "status": "Error", "message": "private", "error": "private"}
		self.assertNotIn("private", str(guard.filter_payload({"docs": [data]}, guard.LOAD)))
		form = {"keys": ["status", "message"], "values": [["Error", "private"]]}
		self.assertEqual(guard._rows(form, "Email Queue")["values"], [["Error", None]])
		with self.assertRaises(frappe.PermissionError):
			self.authorize(guard.SAVE, doc='{"doctype":"Email Queue"}', action="Save")
		with self.assertRaises(frappe.PermissionError):
			self.authorize("frappe.client.delete", doctype="Purchase Order")
		frappe.set_user("Guest")
		for dt in guard.ADMIN_FORMS | guard.ADMIN_READ:
			with self.assertRaises(frappe.PermissionError):
				self.authorize(guard.LOAD, doctype=dt)
		for cmd in guard.ADMIN_METHODS:
			with self.assertRaises(frappe.PermissionError):
				self.authorize(cmd)

	def test_purchase_takeover_uses_native_action_and_filtered_result(self):
		self.activate()
		cmd = "client_akivision.utils.supply_buying.claim_purchase_draft"
		self.authorize(cmd, material_request="MR-TEST")
		self.assertEqual(frappe.flags.aki_amount_route, cmd)
		self.assertEqual(
			guard.filter_payload({"message": "PO-TEST", "_server_messages": "private"}, cmd),
			{"message": "PO-TEST"},
		)
		with self.assertRaises(frappe.PermissionError):
			self.authorize("client_akivision.utils.supply_buying.other_action")

	def test_management_queries_are_limited_to_the_expected_fields(self):
		self.activate()
		view = "frappe.desk.reportview.get"
		self.authorize(
			view, doctype="User Permission", fields=["for_value", "user.full_name as user_full_name"]
		)
		with self.assertRaises(frappe.PermissionError):
			self.authorize(view, doctype="User Permission", fields=["user.email as user_full_name"])
		retention = dict(doctype="Logs To Clear", fieldname="days", parent="Log Settings")
		self.authorize("frappe.client.get_value", **retention, filters={"ref_doctype": "Email Queue"})
		with self.assertRaises(frappe.PermissionError):
			self.authorize("frappe.client.get_value", **retention, filters={"ref_doctype": "Error Log"})
		self.authorize("frappe.client.get", doctype="Payment Entry", filters={"name": "test"})
		for key in ("filters", "name"):
			with self.assertRaises(frappe.PermissionError):
				self.authorize("frappe.client.get", doctype="Payment Entry", **{key: {"remarks": "private"}})
		frappe.set_user("Guest")
		with self.assertRaises(frappe.PermissionError):
			self.authorize("frappe.client.get_value", **retention, filters={"ref_doctype": "Email Queue"})

	def test_transport_denies_unscoped_endpoints(self):
		self.activate()
		previous = getattr(frappe.local, "request", None)
		self.addCleanup(setattr, frappe.local, "request", previous)
		for path in (
			"/printview",
			"/private/files/demo.pdf",
			"/api/resource/Sales Order",
			"/api/v2/document/Purchase Order",
			"/api/method/frappe.desk.reportview.export_query",
			"/api/method/frappe.desk.query_report.run",
			"/api/method/frappe.client.set_value",
		):
			frappe.local.request = Request(EnvironBuilder(path=path).get_environ())
			frappe.local.form_dict = frappe._dict(report_name="Other")
			with self.subTest(path=path), self.assertRaises(frappe.PermissionError):
				guard.authorize()

	def test_sales_price_does_not_disclose_manufacturing_or_finance(self):
		self.activate(sales=1)
		data = {
			"doctype": "Sales Order",
			"company": self.company,
			"grand_total": 858,
			"custom_manufacturing_overhead": 70,
			"custom_scrap_recovery": 5,
			"custom_recognized_revenue": 580,
			"custom_gross_margin": 7,
			"items": [{"rate": 100, "amount": 858, "valuation_rate": 7}],
		}
		safe = fields.sanitize_document(data)
		self.assertEqual(safe["grand_total"], 858)
		self.assertEqual(safe["items"], [{"rate": 100, "amount": 858}])
		self.assertFalse(any(k.startswith("custom_") for k in safe))
