from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import today

from client_akivision.utils import customer_order_reference as ref


class TestCustomerOrderReference(IntegrationTestCase):
	def setUp(self):
		self.key = "AKI-REF-" + frappe.generate_hash(length=10)
		self.company = frappe.db.get_value("Company", {}, "name")
		self.number = "0008-" + self.key
		self.item = self.key + "-FG"

	def order(self, suffix, *, number=None, company=None, status="To Deliver", item=None, docstatus=1):
		doc = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": self.key + "-" + suffix,
				"company": company or self.company,
				"customer_name": "Reference QA",
				"po_no": self.number if number is None else number,
				"transaction_date": today(),
				"docstatus": docstatus,
				"status": status,
				"items": [{"item_code": item or self.item, "qty": 1}],
			}
		)
		doc.db_insert()
		for row in doc.items:
			row.db_insert()
		return doc

	def work(self, order=None, **fields):
		return frappe.get_doc(
			{
				"doctype": "Work Order",
				"name": self.key,
				"company": self.company,
				"production_item": self.item,
				"sales_order": order,
				**fields,
			}
		)

	def test_exact_number_split_order_paging_and_company(self):
		first = self.order("A")
		second = self.order("B")
		self.order("foreign", company=self.key)
		self.order("draft", docstatus=0)
		self.order("extra", number=self.number + "0")
		with patch.object(ref, "PAGE_SIZE", 1):
			page = ref.find_orders("Purchase Order", self.company, self.number)
			self.assertTrue(page["has_more"])
			self.assertEqual(page["orders"][0].name, first.name)
			self.assertEqual(set(page["orders"][0]), {"name", "po_no", "customer_name", "transaction_date"})
			page = ref.find_orders("Purchase Order", self.company, self.number, start=1)
			self.assertEqual([r.name for r in page["orders"]], [second.name])
			self.assertFalse(page["has_more"])

	def test_work_item_bundle_packed_and_status(self):
		direct = self.order("direct")
		packed = self.order("packed", item=self.key + "-bundle1")
		frappe.get_doc(
			{
				"doctype": "Packed Item",
				"parenttype": "Sales Order",
				"parentfield": "packed_items",
				"parent": packed.name,
				"parent_item": packed.items[0].item_code,
				"parent_detail_docname": packed.items[0].name,
				"item_code": self.item,
				"qty": 1,
			}
		).db_insert()
		bundle = self.order("bundle", item=self.key + "-bundle2")
		frappe.get_doc(
			{
				"doctype": "Product Bundle Item",
				"parenttype": "Product Bundle",
				"parentfield": "items",
				"parent": bundle.items[0].item_code,
				"item_code": self.item,
				"qty": 1,
			}
		).db_insert()
		wrong = self.order("other", item=self.key + "-other")
		self.order("hold", status="On Hold")
		self.order("closed", status="Closed")
		self.order("cancelled", docstatus=2)
		result = ref.find_orders("Work Order", self.company, self.number, production_item=self.item)
		self.assertEqual({r.name for r in result["orders"]}, {direct.name, bundle.name, packed.name})
		result = ref.find_orders("Purchase Order", self.company, self.number)
		self.assertIn(wrong.name, [r.name for r in result["orders"]])

	def test_operator_must_supply_complete_number_and_recheck_at_save(self):
		order = self.order("one")

		def permission(doctype, *args, **kwargs):
			return doctype != "Sales Order"

		with (
			patch.object(frappe, "get_roles", return_value=["AKI Production Operator"]),
			patch.object(frappe, "has_permission", side_effect=permission),
		):

			def match(number):
				return ref.find_orders("Work Order", self.company, number, production_item=self.item)[
					"orders"
				]

			self.assertEqual([r.name for r in match(self.number)], [order.name])
			for invalid in (self.number[:-1], "%", order.name):
				self.assertEqual(match(invalid), [])
			work = self.work(order.name)
			with self.assertRaises(frappe.PermissionError):
				ref.validate_selection(work)
			work.set(ref.REF_INPUT, self.number)
			ref.validate_selection(work)
			frappe.db.set_value("Sales Order", order.name, "po_no", self.number + "2")
			with self.assertRaises(frappe.ValidationError):
				ref.validate_selection(work)

	def test_foreign_context_rejected_before_lookup(self):
		with patch.object(ref, "get_user_permissions", return_value={"Company": [{"doc": self.key}]}):
			with self.assertRaises(frappe.PermissionError):
				ref.find_orders("Work Order", self.company, self.number, production_item=self.item)
		with self.assertRaises(frappe.PermissionError):
			ref.find_orders("Sales Invoice", self.company, self.number)

	def test_source_item_and_header_cannot_get_out_of_sync(self):
		first = self.order("first")
		second = self.order("second")
		work = self.work(first.name, sales_order_item=first.items[0].name)
		ref.validate_selection(work)
		work._doc_before_save = self.work(first.name, sales_order_item=first.items[0].name)
		work.sales_order = second.name
		with self.assertRaises(frappe.ValidationError):
			ref.validate_selection(work)
		del work._doc_before_save
		with self.assertRaises(frappe.ValidationError):
			ref.validate_selection(work)

	def test_persisted_labels_and_legacy_number(self):
		order = self.order("legacy", number="")
		other = self.order("other")
		work = self.work(order.name)
		work.db_insert()
		work = frappe.get_doc("Work Order", work.name)
		work.sales_order = other.name
		ref.load_numbers(work)
		self.assertEqual(work.get_onload("aki_customer_order_numbers"), {order.name: ""})
		self.assertEqual(
			ref.find_orders("Work Order", self.company, order.name, production_item=self.item)["orders"][
				0
			].name,
			order.name,
		)

	def test_unrelated_mapped_preview_cannot_disclose_a_label(self):
		order = self.order("private")
		with patch.object(
			frappe, "has_permission", side_effect=lambda dt, *args, **kwargs: dt != "Sales Order"
		):
			self.assertEqual(
				ref.mapped_numbers("Purchase Order", self.company, [{"sales_order": order.name}]),
				{"numbers": {}, "readable": []},
			)

	def test_desk_mapped_rows_accept_json_and_reject_malformed_input(self):
		order = self.order("desk")
		result = ref.mapped_numbers(
			"Purchase Order", self.company, frappe.as_json([{"sales_order": order.name}])
		)
		self.assertEqual(result["numbers"], {order.name: self.number})
		for value in ("not json", "{}", "[null]", frappe.as_json([{}] * 101)):
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				ref.mapped_numbers("Purchase Order", self.company, value)

	def test_mapped_request_keeps_the_sales_order_without_a_sales_reader_role(self):
		order = self.order("source")
		other = self.order("unrelated")
		request = frappe.get_doc(
			{
				"doctype": "Material Request",
				"name": self.key,
				"company": self.company,
				"docstatus": 1,
				"items": [
					{
						"item_code": self.item,
						"qty": 1,
						"sales_order": order.name,
						"sales_order_item": order.items[0].name,
					}
				],
			}
		)
		request.db_insert()
		request.items[0].db_insert()
		source = {
			"material_request": request.name,
			"material_request_item": request.items[0].name,
			"sales_order": order.name,
			"sales_order_item": order.items[0].name,
		}
		with patch.object(
			frappe, "has_permission", side_effect=lambda dt, *args, **kwargs: dt != "Sales Order"
		):
			preview = ref.mapped_numbers(
				"Purchase Order", self.company, [source, {**source, "sales_order": other.name}]
			)
			self.assertEqual(preview, {"numbers": {order.name: self.number}, "readable": []})
			po = frappe.get_doc({"doctype": "Purchase Order", "company": self.company, "items": [source]})
			ref.validate_selection(po)
			self.assertEqual(po.items[0].sales_order_item, order.items[0].name)
			po.items[0].sales_order = other.name
			with self.assertRaises(frappe.ValidationError):
				ref.validate_selection(po)

	def test_manual_work_selects_line_and_repeated_product_quantities_write_back_separately(self):
		order = self.order("repeated")
		first = order.items[0]
		second = order.append("items", {"item_code": self.item, "qty": 4, "delivery_date": today()})
		second.db_insert()
		wrong = order.append("items", {"item_code": self.item + "-OTHER", "qty": 2})
		wrong.db_insert()
		work = self.work(order.name)
		work.set(ref.REF_INPUT, self.number)
		with patch.object(ref, "PAGE_SIZE", 1):
			page = ref.work_order_lines(self.company, self.number, order.name, self.item)
			self.assertEqual([r.name for r in page["lines"]], [first.name])
			self.assertTrue(page["has_more"])
			next_page = ref.work_order_lines(self.company, self.number, order.name, self.item, start=1)
			self.assertEqual(next_page["lines"][0].name, second.name)
			self.assertFalse(next_page["has_more"])
			self.assertEqual(set(next_page["lines"][0]), {"name", "idx", "item_code", "delivery_date"})
		for line in (None, wrong.name, self.order("other").items[0].name):
			work.set(ref.LINE_INPUT, line)
			with self.assertRaises(frappe.ValidationError):
				ref.validate_selection(work)
		work.set(ref.LINE_INPUT, second.name)
		ref.validate_selection(work)
		self.assertEqual((work.sales_order_item, work.get(ref.MANUAL)), (second.name, 1))
		work.update({"qty": 3, "docstatus": 1, "status": "Not Started"})
		work.db_insert()
		earlier = self.work(
			order.name,
			name=self.key + "-WO2",
			sales_order_item=first.name,
			qty=1,
			docstatus=1,
			status="Not Started",
		)
		earlier.db_insert()
		earlier.update_work_order_qty_in_so()
		work.update_work_order_qty_in_so()
		self.assertEqual(frappe.db.get_value("Sales Order Item", first.name, "work_order_qty"), 1)
		self.assertEqual(frappe.db.get_value("Sales Order Item", second.name, "work_order_qty"), 3)
		frappe.db.set_value("Work Order", work.name, "docstatus", 2)
		work.update_work_order_qty_in_so()
		self.assertEqual(frappe.db.get_value("Sales Order Item", first.name, "work_order_qty"), 1)
		self.assertEqual(frappe.db.get_value("Sales Order Item", second.name, "work_order_qty"), 0)

	def test_manual_reselection_clears_old_project_and_milestone_and_can_remove_link(self):
		first, next_order = self.order("project"), self.order("no-project")
		frappe.db.set_value("Sales Order", first.name, "project", self.key + "-PROJECT")
		work = self.work(first.name)
		work.set(ref.REF_INPUT, self.number)
		ref.validate_selection(work)
		self.assertEqual(
			(work.project, work.sales_order_item, work.get(ref.MANUAL)),
			(self.key + "-PROJECT", first.items[0].name, 1),
		)
		work.update(
			{
				"custom_progress_milestone_code": "M1",
				"custom_progress_step_name": "Step",
				"custom_progress_actual_completed_on": today(),
			}
		)
		work.db_insert()
		old = frappe.get_doc("Work Order", work.name)
		work._doc_before_save = old
		work.sales_order = next_order.name
		with (
			patch.object(frappe, "get_roles", return_value=["AKI Production Operator"]),
			patch.object(frappe, "has_permission", side_effect=lambda dt, *a, **k: dt != "Sales Order"),
		):
			ref.validate_selection(work)
		self.assertEqual(work.sales_order_item, next_order.items[0].name)
		self.assertFalse(
			any(
				work.get(k)
				for k in (
					"project",
					"custom_progress_milestone_code",
					"custom_progress_step_name",
					"custom_progress_actual_completed_on",
				)
			)
		)
		work.sales_order = ""
		work.set(ref.REF_INPUT, None)
		ref.validate_selection(work)
		self.assertFalse(work.sales_order_item)
		self.assertFalse(work.get(ref.MANUAL))

	def test_native_combined_plan_and_subassembly_keep_source_line(self):
		first, second = self.order("plan-a"), self.order("plan-b")
		plan = frappe.get_doc(
			{
				"doctype": "Production Plan",
				"name": self.key,
				"company": self.company,
				"docstatus": 1,
				"combine_items": 1,
				"po_items": [
					{"item_code": self.item, "planned_qty": 3, "sales_order_item": first.items[0].name}
				],
				"sub_assembly_items": [
					{
						"production_item": self.item + "-SUB",
						"qty": 2,
						"sales_order_item": first.items[0].name,
					},
					{
						"production_item": self.item + "-SUB",
						"qty": 1,
						"sales_order": second.name,
						"sales_order_item": second.items[0].name,
					},
				],
				"prod_plan_references": [
					{
						"item_reference": first.items[0].name,
						"sales_order": o.name,
						"sales_order_item": o.items[0].name,
						"qty": i,
					}
					for i, o in enumerate((first, second), 1)
				],
			}
		)
		plan.db_insert()
		for row in plan.get_all_children():
			row.db_insert()
		data = next(iter(plan.get_production_items().values()))
		work = self.work(**data)
		ref.validate_selection(work)
		self.assertFalse(work.sales_order)
		self.assertEqual(work.sales_order_item, first.items[0].name)
		self.assertFalse(work.get(ref.MANUAL))
		with (
			patch.object(ref._Sources, "can_read", return_value=False),
			self.assertRaises(frappe.PermissionError),
		):
			ref.validate_selection(work)
		work.docstatus = 1
		work.update_work_order_qty_in_combined_so()
		self.assertEqual(
			[
				frappe.db.get_value("Sales Order Item", o.items[0].name, "work_order_qty")
				for o in (first, second)
			],
			[1, 2],
		)
		for sub in plan.sub_assembly_items:
			data = {}
			plan.prepare_data_for_sub_assembly_items(sub, data)
			work = self.work(**data)
			with patch.object(frappe, "has_permission", side_effect=lambda dt, *a, **k: dt != "Sales Order"):
				ref.validate_selection(work)
			self.assertEqual(
				(work.sales_order, work.sales_order_item), (sub.sales_order, sub.sales_order_item)
			)
			self.assertFalse(work.production_plan_item)
			work.sales_order_item = "unrelated"
			with self.assertRaises(frappe.ValidationError):
				ref.validate_selection(work)
		dangling = self.work(sales_order_item=first.items[0].name)
		with self.assertRaises(frappe.ValidationError):
			ref.validate_selection(dangling)

	def test_request_header_only_is_locked_while_request_without_order_allows_manual_choice(self):
		a, b = self.order("mr-a"), self.order("mr-b")
		mr = frappe.get_doc(
			{
				"doctype": "Material Request",
				"name": self.key,
				"company": self.company,
				"docstatus": 1,
				"items": [{"item_code": self.item, "sales_order": a.name}, {"item_code": self.item}],
			}
		)
		mr.db_insert()
		for r in mr.items:
			r.db_insert()
		source = {
			"material_request": mr.name,
			"material_request_item": mr.items[0].name,
			"item_code": self.item,
			"sales_order": a.name,
		}
		po = frappe.get_doc(
			{"doctype": "Purchase Order", "name": self.key, "company": self.company, "items": [source]}
		)
		row = po.items[0]
		ref.validate_selection(po)
		po.db_insert()
		row.db_insert()
		po._doc_before_save = frappe.get_doc("Purchase Order", po.name)
		ref.load_numbers(po._doc_before_save)
		self.assertTrue(po._doc_before_save.get_onload("aki_order_source_locks")[row.name])
		for number, order in ((self.number, b.name), (None, None)):
			row.sales_order = order
			row.set(ref.REF_INPUT, number)
			with self.assertRaises(frappe.ValidationError):
				ref.validate_selection(po)
		row.material_request_item = mr.items[1].name
		row.sales_order = b.name
		po.company = self.key + "-other-company"
		with self.assertRaisesRegex(frappe.ValidationError, "source item|来源"):
			ref.validate_selection(po)
		po.company = self.company
		with self.assertRaises(frappe.ValidationError):
			ref.validate_selection(po)
		del po._doc_before_save
		row.set(ref.REF_INPUT, self.number)
		ref.validate_selection(po)
		self.assertEqual(row.sales_order, b.name)

	def test_restricted_copy_and_amend_require_matching_readable_original(self):
		a, b = self.order("orig-a"), self.order("orig-b")
		source = self.work(a.name, sales_order_item=a.items[0].name, docstatus=1)
		source.db_insert()
		copy = self.work(a.name, name=self.key + "-new", sales_order_item=a.items[0].name)
		copy.set("__aki_copy_source", source.name)
		old = frappe.get_doc(
			{
				"doctype": "Purchase Order",
				"name": self.key,
				"company": self.company,
				"docstatus": 2,
				"items": [
					{"item_code": self.item, "sales_order": b.name, "sales_order_item": b.items[0].name}
				],
			}
		)
		old.db_insert()
		old.items[0].db_insert()
		line = dict(
			item_code=self.item,
			sales_order=b.name,
			sales_order_item=b.items[0].name,
			_amended_from=old.items[0].name,
		)
		amend = frappe.get_doc(
			{"doctype": "Purchase Order", "company": self.company, "amended_from": old.name, "items": [line]}
		)
		with patch.object(frappe, "has_permission", side_effect=lambda dt, *a, **k: dt != "Sales Order"):
			ref.validate_selection(copy)
			ref.validate_selection(amend)
			self.assertEqual(
				ref.mapped_numbers("Purchase Order", self.company, [line], amended_from=old.name),
				{"numbers": {b.name: self.number}, "readable": []},
			)
			with (
				patch.object(ref._Sources, "can_read", return_value=False),
				self.assertRaises(frappe.PermissionError),
			):
				ref.validate_selection(copy)
			copy.sales_order = b.name
			copy.sales_order_item = b.items[0].name
			with self.assertRaises(frappe.PermissionError):
				ref.validate_selection(copy)
			amend.items[0].item_code = self.item + "-OTHER"
			with self.assertRaises(frappe.PermissionError):
				ref.validate_selection(amend)
			frappe.db.set_value("Purchase Order", old.name, "docstatus", 0)
			self.assertEqual(
				ref.mapped_numbers("Purchase Order", self.company, [line], amended_from=old.name)["numbers"],
				{},
			)

	def test_copy_of_header_only_work_acquires_a_real_line_without_sales_access(self):
		order = self.order("historical")
		original = self.work(order.name)
		original.db_insert()
		copy = self.work(order.name, name=self.key + "-COPY")
		copy.set("__aki_copy_source", original.name)
		with patch.object(frappe, "has_permission", side_effect=lambda dt, *a, **k: dt != "Sales Order"):
			ref.validate_selection(copy)
		self.assertEqual((copy.sales_order_item, copy.get(ref.MANUAL)), (order.items[0].name, 1))

	def test_writable_draft_can_change_to_an_allowed_company_in_one_save(self):
		# An additional Company row is enough for the native select check, even on a new test site.
		company = frappe.get_doc(
			{
				"doctype": "Company",
				"name": self.key + "-newco",
				"company_name": self.key + "-newco",
				"abbr": self.key[-5:],
			}
		)
		company.db_insert()
		order = self.order("destination", company=company.name)
		work = self.work()
		work.db_insert()
		work._doc_before_save = frappe.get_doc("Work Order", work.name)
		work.company = company.name
		work.sales_order = order.name
		work.set(ref.REF_INPUT, self.number)

		def grants(companies):
			return {"Company": [{"doc": name} for name in companies]}

		with patch.object(ref, "get_user_permissions", return_value=grants([self.company, company.name])):
			self.assertEqual(
				ref.find_orders(
					"Work Order", company.name, self.number, docname=work.name, production_item=self.item
				)["orders"][0].name,
				order.name,
			)
			ref.validate_selection(work)
		self.assertEqual(work.sales_order_item, order.items[0].name)
		with (
			patch.object(ref, "get_user_permissions", return_value=grants([self.company])),
			self.assertRaises(frappe.PermissionError),
		):
			ref.validate_selection(work)

	def test_native_packed_work_keeps_its_key_while_manual_selection_matches_the_bundle_line(self):
		order = self.order("packed-native", item=self.key + "-bundle")
		packed = order.append(
			"packed_items",
			{
				"item_code": self.item,
				"qty": 1,
				"parent_item": order.items[0].item_code,
				"parent_detail_docname": order.items[0].name,
			},
		)
		packed.db_insert()
		native = self.work(order.name, sales_order_item=packed.name)
		ref.validate_selection(native)
		self.assertEqual(native.sales_order_item, packed.name)
		native.production_item = self.key + "-different"
		with self.assertRaises(frappe.ValidationError):
			ref.validate_selection(native)
		work = self.work(order.name)
		work.set(ref.REF_INPUT, self.number)
		ref.validate_selection(work)
		self.assertEqual(
			(work.sales_order_item, work.product_bundle_item), (order.items[0].name, order.items[0].item_code)
		)

	def test_plan_built_from_material_request_preserves_its_native_blank_sales_fields(self):
		order = self.order("sales-mr")
		request = frappe.get_doc(
			{
				"doctype": "Material Request",
				"name": self.key,
				"company": self.company,
				"docstatus": 1,
				"items": [
					{
						"item_code": self.item,
						"sales_order": order.name,
						"sales_order_item": order.items[0].name,
					}
				],
			}
		)
		request.db_insert()
		request.items[0].db_insert()
		plan = frappe.get_doc(
			{
				"doctype": "Production Plan",
				"name": self.key,
				"company": self.company,
				"docstatus": 1,
				"po_items": [
					{
						"item_code": self.item,
						"planned_qty": 1,
						"material_request": request.name,
						"material_request_item": request.items[0].name,
					}
				],
			}
		)
		plan.db_insert()
		plan.po_items[0].db_insert()
		data = next(iter(plan.get_production_items().values()))
		work = self.work(**data)
		ref.validate_selection(work)
		self.assertFalse(work.sales_order or work.sales_order_item)
		work.sales_order = order.name
		work.set(ref.REF_INPUT, self.number)
		with self.assertRaises(frappe.ValidationError):
			ref.validate_selection(work)
