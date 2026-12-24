from unittest import TestCase
from unittest.mock import Mock, patch

import frappe

from client_akivision.utils import (
	amount_protection,
	project_permissions,
	purchase_comparison,
	supplier_purchase_consolidation,
)
from client_akivision.utils import source_line_display as display


def make_doc(doctype, **fields):
	return frappe.get_doc({"doctype": doctype, "name": "Displayed", "company": "AKI", **fields})


def summaries(doc, key):
	return doc.get_onload(display.ONLOAD_KEY)["groups"][key]["rows"]


class TestSourceLineDisplay(TestCase):
	def setUp(self):
		# Load any site-specific DocPerm records before mocking the source queries.
		for doctype, (_, child) in display.ITEM_TABLES.items():
			frappe.get_meta(doctype)
			frappe.get_meta(child)
		for doctype in ("Quality Inspection", "Material Request Source Detail", "Item"):
			frappe.get_meta(doctype)

	def test_stock_entry_uses_exact_line_and_customer_reference(self):
		doc = make_doc("Stock Entry", custom_sales_order="SO-1", custom_sales_order_item="line-a")
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="SO-1", po_no="Customer-PO")]) as parents,
			patch.object(frappe, "get_all", return_value=[
				frappe._dict(name="line-a", parent="SO-1", idx=2, item_code="LENS-A", item_name="Lens"),
			]) as items,
		):
			display.onload(doc)
		line = summaries(doc, "custom_sales_order_item")[doc.name]
		self.assertEqual((line["label"], line["idx"], line["item_code"], line["item_name"]),
			("Customer-PO", 2, "LENS-A", "Lens"))
		self.assertEqual((doc.custom_sales_order, doc.custom_sales_order_item), ("SO-1", "line-a"))
		self.assertEqual(parents.call_args.kwargs["filters"], {"name": ["in", ["SO-1"]], "company": "AKI"})
		self.assertEqual(items.call_args.kwargs["filters"], {
			"name": ["in", ["line-a"]], "parent": ["in", ["SO-1"]],
			"parenttype": "Sales Order", "parentfield": "items",
		})

	def test_unreadable_parent_has_no_label_or_child_query(self):
		doc = make_doc("Stock Entry", custom_sales_order="SO-1", custom_sales_order_item="line-a")
		with patch.object(frappe, "get_list", return_value=[]), patch.object(frappe, "get_all") as items:
			display.onload(doc)
		items.assert_not_called()
		self.assertEqual(summaries(doc, "custom_sales_order_item")[doc.name],
			{"line": "line-a", "status": "unavailable"})

	def test_document_read_denial_overrides_list_visibility(self):
		doc = make_doc("Stock Entry", custom_sales_order="SO-1", custom_sales_order_item="line-a")
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="SO-1", po_no="Private")]),
			patch.object(frappe, "has_permission", side_effect=lambda dt, _ptype, doc=None: dt != "Sales Order" or not doc),
			patch.object(frappe, "get_all") as items,
		):
			display.onload(doc)
		items.assert_not_called()
		self.assertEqual(summaries(doc, "custom_sales_order_item")[doc.name],
			{"line": "line-a", "status": "unavailable"})

	def test_field_permissions_apply_before_desk_serialization(self):
		doc = make_doc("Stock Entry", custom_sales_order="SO-1", custom_sales_order_item="line-a")
		field = doc.meta.get_field("custom_sales_order_item")
		with (
			patch.object(field, "permlevel", 9),
			patch.object(doc, "get_permlevel_access", return_value=[0]),
			patch.object(frappe, "get_list") as parents,
		):
			display.onload(doc)
		parents.assert_not_called()
		self.assertNotIn(display.ONLOAD_KEY, doc.get_onload())

	def test_source_field_permissions_and_wrong_parent_do_not_expose_data(self):
		doc = make_doc("Stock Entry", custom_sales_order="SO-1", custom_sales_order_item="line-a")
		original = display.get_permitted_fields

		def permitted(doctype, **kwargs):
			return set(original(doctype, **kwargs)) - {"po_no", "item_name"}

		with (
			patch.object(display, "get_permitted_fields", side_effect=permitted),
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="SO-1")]) as parents,
			patch.object(frappe, "get_all", return_value=[
				frappe._dict(name="line-a", parent="SO-2", idx=2, item_code="OTHER"),
			]) as items,
		):
			display.onload(doc)
		line = summaries(doc, "custom_sales_order_item")[doc.name]
		self.assertEqual(line["label"], "SO-1")
		self.assertEqual(line["status"], "unverified")
		self.assertNotIn("idx", line)
		self.assertNotIn("po_no", parents.call_args.kwargs["fields"])
		self.assertNotIn("item_name", items.call_args.kwargs["fields"])

	def test_release_checks_exact_receipt_reference_for_each_row(self):
		doc = make_doc("Stock Entry", custom_quality_inspection="QI-1", items=[
			{"name": "release-a", "item_code": "A", "custom_aki_source_row": "receipt-a"},
			{"name": "release-b", "item_code": "B", "custom_aki_source_row": "stale-line"},
		])
		records = {
			"Quality Inspection": [frappe._dict(name="QI-1", reference_type="Purchase Receipt",
				reference_name="PR-1", custom_aki_source_row="receipt-a")],
			"Purchase Receipt": [frappe._dict(name="PR-1")],
		}
		with (
			patch.object(frappe, "get_list", side_effect=lambda doctype, **_: records[doctype]),
			patch.object(frappe, "get_all", return_value=[
				frappe._dict(name="receipt-a", parent="PR-1", idx=3, item_code="A", item_name="Part A"),
			]) as items,
		):
			display.onload(doc)
		lines = summaries(doc, "items")
		self.assertEqual((lines["release-a"]["document"], lines["release-a"]["idx"]), ("PR-1", 3))
		self.assertEqual(lines["release-b"]["status"], "unavailable")
		self.assertEqual(items.call_args.kwargs["filters"]["name"], ["in", ["receipt-a"]])

	def test_duplicate_and_unmatched_comparison_rows_are_flagged(self):
		doc = make_doc("Purchase Comparison", material_request="MR-1", items=[
			{"item_code": "DUP", "material_request_item": "mr-a"},
			{"item_code": "DUP", "material_request_item": "mr-b"},
			{"item_code": "SINGLE", "material_request_item": "mr-c"},
		], rows=[
			{"name": "duplicate", "item_code": "DUP", "material_request_item": "mr-a"},
			{"name": "verified", "item_code": "DUP", "material_request_item": "mr-b", "material_request_item_verified": 1},
			{"name": "valid", "item_code": "SINGLE", "material_request_item": "mr-c"},
			{"name": "stale", "item_code": "SINGLE", "material_request_item": "mr-z"},
		])
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="MR-1")]),
			patch.object(frappe, "get_all", return_value=[
				frappe._dict(name="mr-b", parent="MR-1", idx=2, item_code="DUP"),
				frappe._dict(name="mr-c", parent="MR-1", idx=3, item_code="SINGLE"),
			]) as items,
		):
			display.onload(doc)
		lines = summaries(doc, "rows")
		self.assertEqual(lines["duplicate"]["status"], "unverified")
		self.assertEqual(lines["stale"]["status"], "unverified")
		self.assertEqual(lines["verified"]["idx"], 2)
		self.assertEqual(lines["valid"]["idx"], 3)
		items.assert_called_once()
		self.assertEqual(items.call_args.kwargs["filters"]["name"], ["in", ["mr-b", "mr-c"]])

	def test_project_association_requires_finance_and_amount_scope(self):
		doc = make_doc("Project", custom_purchase_links=[
			{"name": "purchase-link", "purchase_order": "PO-1", "purchase_order_item": "po-a"},
		])
		with (
			patch.object(doc, "get_permlevel_access", return_value=[0, 9]),
			patch.object(project_permissions, "is_project_finance_user", return_value=True),
			patch.object(amount_protection, "allowed", return_value=False),
			patch.object(frappe, "get_list") as parents,
		):
			display.onload(doc)
		parents.assert_not_called()
		self.assertNotIn(display.ONLOAD_KEY, doc.get_onload())

	def test_material_request_comparison_rows_use_the_current_request(self):
		doc = make_doc("Material Request", items=[
			{"name": "mr-a", "item_code": "A"},
		], custom_supplier_comparison_results=[
			{"name": "mirror", "item_code": "A", "material_request_item": "mr-a"},
		])
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name=doc.name)]) as parents,
			patch.object(frappe, "get_all", return_value=[
				frappe._dict(name="mr-a", parent=doc.name, idx=1, item_code="A"),
			]),
		):
			display.onload(doc)
		self.assertEqual(summaries(doc, "custom_supplier_comparison_results")["mirror"]["idx"], 1)
		self.assertEqual(parents.call_args.kwargs["filters"]["name"], ["in", [doc.name]])

	def test_purchase_allocations_resolve_each_source_and_own_order_line(self):
		doc = make_doc("Purchase Order", items=[
			{"name": "po-a", "item_code": "DUP"}, {"name": "po-b", "item_code": "DUP"},
		], custom_source_allocations=[
			{"name": "first", "material_request": "MR-1", "material_request_item": "mr-a", "purchase_order_item": "po-a"},
			{"name": "second", "material_request": "MR-2", "material_request_item": "mr-b", "purchase_order_item": "po-b"},
			{"name": "stale", "material_request": "MR-2", "material_request_item": "mr-a", "purchase_order_item": "foreign"},
		])
		headers = {"Material Request": [frappe._dict(name="MR-1"), frappe._dict(name="MR-2")],
			"Purchase Order": [frappe._dict(name=doc.name)]}
		items = {
			"Material Request Item": [
				frappe._dict(name="mr-a", parent="MR-1", idx=1, item_code="DUP"),
				frappe._dict(name="mr-b", parent="MR-2", idx=3, item_code="DUP"),
			],
			"Purchase Order Item": [
				frappe._dict(name="po-a", parent=doc.name, idx=1, item_code="DUP"),
				frappe._dict(name="po-b", parent=doc.name, idx=2, item_code="DUP"),
			],
		}
		with (
			patch.object(frappe, "get_list", side_effect=lambda doctype, **_: headers[doctype]) as parents,
			patch.object(frappe, "get_all", side_effect=lambda doctype, **_: items[doctype]) as children,
		):
			display.onload(doc)
		requests = summaries(doc, "custom_source_allocations.material_request_item")
		order = summaries(doc, "custom_source_allocations.purchase_order_item")
		self.assertEqual([(requests[name]["idx"], order[name]["idx"]) for name in ("first", "second")], [(1, 1), (3, 2)])
		self.assertEqual(requests["first"]["context"], {"material_request": "MR-1", "purchase_order_item": "po-a"})
		self.assertEqual((requests["stale"]["status"], order["stale"]["status"]), ("unverified", "unverified"))
		self.assertEqual([call.kwargs["filters"]["company"] for call in parents.call_args_list], ["AKI", "AKI"])
		self.assertEqual(children.call_count, 2)

	def test_request_sources_use_the_dynamic_parent_and_correct_child_table(self):
		doc = make_doc("Material Request", custom_shortage_source_stock_entry="STE-1",
			custom_shortage_source_item_row="ste-a", custom_shortage_source_allocations=[
				{"name": "stock", "source_doctype": "Stock Entry", "source_name": "STE-1", "source_row": "ste-a", "item_code": "A"},
				{"name": "work", "source_doctype": "Work Order", "source_name": "WO-1", "source_row": "wo-a", "item_code": "B"},
				{"name": "wrong-item", "source_doctype": "Work Order", "source_name": "WO-1", "source_row": "wo-a", "item_code": "A"},
				{"name": "hidden", "source_doctype": "Sales Order", "source_name": "SO-private", "source_row": "so-a", "item_code": "C"},
			])
		headers = {
			"Stock Entry": [frappe._dict(name="STE-1")],
			"Work Order": [frappe._dict(name="WO-1")],
			"Sales Order": [],
		}
		items = {
			"Stock Entry Detail": [frappe._dict(name="ste-a", parent="STE-1", idx=5, item_code="A")],
			"Work Order Item": [frappe._dict(name="wo-a", parent="WO-1", idx=3, item_code="B")],
		}
		with (
			patch.object(frappe, "get_list", side_effect=lambda doctype, **_: headers[doctype]),
			patch.object(frappe, "get_all", side_effect=lambda doctype, **_: items[doctype]) as children,
		):
			display.onload(doc)
		self.assertEqual(summaries(doc, "custom_shortage_source_item_row")[doc.name]["idx"], 5)
		sources = summaries(doc, "custom_shortage_source_allocations.source_row")
		self.assertEqual(sources["work"]["idx"], 3)
		self.assertEqual(sources["wrong-item"]["status"], "unverified")
		self.assertEqual(sources["hidden"], {"line": "so-a", "status": "unavailable",
			"context": {"source_doctype": "Sales Order", "source_name": "SO-private", "item_code": "C"}})
		self.assertEqual([call.kwargs["filters"]["parentfield"] for call in children.call_args_list],
			["items", "items", "required_items"])

	def test_stock_entry_transfer_line_belongs_to_its_against_stock_entry(self):
		doc = make_doc("Stock Entry", items=[
			{"name": "transfer", "item_code": "A", "against_stock_entry": "STE-1", "ste_detail": "ste-a"},
			{"name": "wrong", "item_code": "A", "against_stock_entry": "STE-2", "ste_detail": "ste-a"},
		])
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="STE-1"), frappe._dict(name="STE-2")]),
			patch.object(frappe, "get_all", return_value=[frappe._dict(name="ste-a", parent="STE-1", idx=2, item_code="A")]),
		):
			display.onload(doc)
		lines = summaries(doc, "items.ste_detail")
		self.assertEqual(lines["transfer"]["idx"], 2)
		self.assertEqual(lines["wrong"]["status"], "unverified")

	def test_work_order_uses_production_plan_assembly_items(self):
		doc = make_doc("Work Order", production_plan="PLAN-1", production_plan_item="plan-a", production_item="A")
		headers = {"Production Plan": [frappe._dict(name="PLAN-1")], "Item": [frappe._dict(name="A", item_name="Part A")]}
		with (
			patch.object(frappe, "get_list", side_effect=lambda doctype, **_: headers[doctype]),
			patch.object(frappe, "get_all", return_value=[frappe._dict(name="plan-a", parent="PLAN-1", idx=2, item_code="A")]) as children,
		):
			display.onload(doc)
		line = summaries(doc, "production_plan_item")[doc.name]
		self.assertEqual((line["label"], line["idx"], line["item_code"], line["item_name"]), ("PLAN-1", 2, "A", "Part A"))
		self.assertEqual(children.call_args.args, ("Production Plan Item",))
		self.assertEqual(children.call_args.kwargs["filters"]["parentfield"], "po_items")

	def test_native_sales_transfer_references_use_each_rows_own_source(self):
		for doctype in ("Sales Order", "Delivery Note"):
			with self.subTest(doctype=doctype):
				doc = make_doc(doctype, items=[{"name": "item", "item_code": "A", "purchase_order": "PO-1",
					"purchase_order_item": "po-a", "material_request": "MR-1", "material_request_item": "mr-b"}])
				headers = {"Purchase Order": [frappe._dict(name="PO-1")], "Material Request": [frappe._dict(name="MR-1")]}
				items = {"Purchase Order Item": [frappe._dict(name="po-a", parent="PO-1", idx=4, item_code="A")],
					"Material Request Item": [frappe._dict(name="mr-b", parent="MR-2", idx=1, item_code="A")]}
				with (
					patch.object(frappe, "get_list", side_effect=lambda dt, **_: headers[dt]),
					patch.object(frappe, "get_all", side_effect=lambda dt, **_: items[dt]),
				):
					display.onload(doc)
				self.assertEqual(summaries(doc, "items.purchase_order_item")["item"]["idx"], 4)
				self.assertEqual(summaries(doc, "items.material_request_item")["item"]["status"], "unverified")

	def test_receipt_delivery_line_requires_the_document_named_by_its_reference(self):
		doc = make_doc("Purchase Receipt", inter_company_reference="DN-expected", items=[
			{"name": "receipt-a", "delivery_note_item": "dn-a", "item_code": "A"},
		])
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="DN-expected")]),
			patch.object(frappe, "get_all", return_value=[frappe._dict(name="dn-a", parent="DN-other", idx=1, item_code="A")]),
		):
			display.onload(doc)
		line = summaries(doc, "items.delivery_note_item")["receipt-a"]
		self.assertEqual((line["document"], line["status"]), ("DN-expected", "unverified"))

	def test_internal_receipt_can_read_exact_delivery_line_from_its_suppliers_company(self):
		doc = make_doc("Purchase Receipt", supplier="Internal Supplier", is_internal_supplier=1,
			inter_company_reference="DN-seller", items=[
				{"name": "receipt-a", "delivery_note_item": "dn-a", "item_code": "A"},
			])
		delivery = frappe._dict(name="DN-seller", company="Seller Company")
		def matching_company(_doctype, *, filters, **_):
			company = filters["company"]
			companies = company[1] if isinstance(company, list) else [company]
			return [delivery] if delivery.company in companies else []
		with (
			patch.object(frappe.db, "get_value", return_value="Seller Company") as partner,
			patch.object(frappe, "get_list", side_effect=matching_company) as parents,
			patch.object(frappe, "get_all", return_value=[frappe._dict(name="dn-a", parent="DN-seller", idx=2, item_code="A")]),
		):
			display.onload(doc)
		partner.assert_called_once_with("Supplier", {"name": "Internal Supplier", "is_internal_supplier": 1}, "represents_company")
		self.assertEqual(parents.call_args.kwargs["filters"], {
			"name": ["in", ["DN-seller"]], "company": ["in", ["AKI", "Seller Company"]],
		})
		self.assertEqual(summaries(doc, "items.delivery_note_item")["receipt-a"]["idx"], 2)
		for allowed, seller in ((True, "Unrelated"), (False, "Seller Company")):
			with (
				patch.object(frappe.db, "get_value", return_value=seller),
				patch.object(frappe, "get_list", side_effect=matching_company),
				patch.object(frappe, "has_permission", side_effect=lambda dt, _ptype, doc=None: dt != "Delivery Note" or not doc or allowed),
				patch.object(frappe, "get_all") as children,
			):
				display.onload(doc)
			children.assert_not_called()
			self.assertEqual(summaries(doc, "items.delivery_note_item")["receipt-a"]["status"], "unavailable")

	def test_picker_pages_exact_parent_and_searches_only_readable_fields(self):
		rows = [frappe._dict(name=f"line-{idx}", idx=idx, item_code="A") for idx in range(1, 22)]
		original = display.get_permitted_fields
		with (
			patch.object(display, "get_permitted_fields", side_effect=lambda doctype, **kwargs:
				set(original(doctype, **kwargs)) - {"item_name"}),
			patch.object(frappe, "get_list", return_value=[frappe._dict(name="WO-1")]),
			patch.object(frappe, "get_all", return_value=rows) as children,
		):
			result = display.get_source_rows("Material Request", "AKI", "Work Order", "WO-1", text=" 2 ", start=20, item_code="A")
		self.assertEqual(result, {"rows": rows[:20], "has_more": True})
		children.assert_called_once_with("Work Order Item", filters={"parent": "WO-1", "parenttype": "Work Order",
			"parentfield": "required_items", "item_code": "A"}, or_filters=[["item_code", "like", "%2%"], ["idx", "=", 2]],
			fields=["name", "idx", "item_code"], order_by="idx, name", start=20, page_length=21)

	def test_picker_does_not_query_children_outside_the_readable_company_source(self):
		with patch.object(frappe, "get_list", return_value=[]) as parents, patch.object(frappe, "get_all") as children:
			with self.assertRaises(frappe.PermissionError):
				display.get_source_rows("Material Request", "AKI", "Stock Entry", "STE-private", item_code="A")
			frappe.clear_last_message()
		parents.assert_called_once_with("Stock Entry", filters={"name": ["in", ["STE-private"]], "company": "AKI"},
			fields=["name"], page_length=0)
		children.assert_not_called()

	def test_picker_denies_submitted_requests_and_other_companies(self):
		for doc in (make_doc("Material Request", docstatus=1), make_doc("Material Request", company="Other")):
			with (
				patch.object(frappe, "get_doc", return_value=doc),
				patch.object(doc, "check_permission"),
				patch.object(frappe, "get_list") as parents,
				self.assertRaises(frappe.PermissionError),
			):
				display.get_source_rows("Material Request", "AKI", "Work Order", "WO-1", docname=doc.name, item_code="A")
			frappe.clear_last_message()
			parents.assert_not_called()

	def test_save_rejects_changed_request_source_of_another_item_or_parent(self):
		doc = make_doc("Material Request", custom_shortage_source_allocations=[
			{"name": "allocation", "source_doctype": "Stock Entry", "source_name": "STE-1", "source_row": "ste-a", "item_code": "A"},
		])
		original = frappe.get_doc(doc.as_dict())
		for item in (frappe._dict(parent="STE-1", name="ste-b", item_code="B"),
			frappe._dict(parent="STE-2", name="ste-b", item_code="A")):
			with (
				patch.object(doc, "get_doc_before_save", return_value=original),
				patch.object(frappe, "get_all", side_effect=lambda dt, **_: ["STE-1"] if dt == "Stock Entry" else [item]),
			):
				doc.custom_shortage_source_allocations[0].source_row = "ste-b"
				with self.assertRaises(frappe.ValidationError):
					display.validate_source_lines(doc)
				frappe.clear_last_message()
		with patch.object(doc, "get_doc_before_save", return_value=frappe.get_doc(doc.as_dict())), patch.object(frappe, "get_all") as query:
			display.validate_source_lines(doc)
		query.assert_not_called()

	def test_save_validates_sales_request_line_and_accepts_exact_same_item(self):
		for doctype in ("Sales Order", "Delivery Note"):
			doc = make_doc(doctype, items=[{"item_code": "A", "material_request": "MR-1", "material_request_item": "mr-a"}])
			item = frappe._dict(parent="MR-1", name="mr-a", item_code="A")
			with patch.object(frappe, "get_all", side_effect=lambda dt, **_: ["MR-1"] if dt == "Material Request" else [item]):
				display.validate_source_lines(doc)
				doc.items[0].item_code = "B"
				with self.assertRaises(frappe.ValidationError):
					display.validate_source_lines(doc)
				frappe.clear_last_message()

	def test_legacy_header_follows_a_changed_allocation_and_keeps_header_only_history(self):
		doc = make_doc("Material Request", custom_production_shortage_request=1, custom_shortage_source_stock_entry="STE-1",
			custom_shortage_source_item_row="ste-a", custom_shortage_source_work_order="Old WO",
			custom_shortage_source_allocations=[
				{"name": "row", "source_doctype": "Stock Entry", "source_name": "STE-1", "source_row": "ste-a"},
			])
		previous = frappe.get_doc(doc.as_dict())
		row = doc.custom_shortage_source_allocations[0]
		row.source_name, row.source_row = "STE-2", "ste-b"
		with (
			patch.object(doc, "get_doc_before_save", return_value=previous),
			patch.object(frappe.db, "get_value", side_effect=["New WO", "New SO"]),
		):
			supplier_purchase_consolidation.sync_legacy_shortage_header(doc)
		self.assertEqual((doc.custom_shortage_source_stock_entry, doc.custom_shortage_source_item_row), ("STE-2", "ste-b"))
		self.assertEqual((row.work_order, doc.custom_shortage_source_work_order, doc.custom_shortage_source_sales_order),
			("New WO", "New WO", "New SO"))
		doc.set("custom_shortage_source_allocations", [])
		with patch.object(doc, "get_doc_before_save", return_value=frappe.get_doc(doc.as_dict())):
			supplier_purchase_consolidation.sync_legacy_shortage_header(doc)
		self.assertEqual(doc.custom_shortage_source_stock_entry, "STE-2")
		with patch.object(doc, "get_doc_before_save", return_value=previous):
			supplier_purchase_consolidation.sync_legacy_shortage_header(doc)
		self.assertIsNone(doc.custom_shortage_source_stock_entry)
		self.assertIsNone(doc.custom_shortage_source_item_row)


class TestShortageSourceDeduplication(TestCase):
	def test_exact_allocation_takes_precedence_over_the_header_in_database(self):
		prefix = "AKI-SOURCE-QA-" + frappe.generate_hash(length=10)
		company = prefix + "-company"
		warehouse = prefix + "-warehouse"
		item_code = prefix + "-item"
		frappe.db.savepoint("test_shortage_source_dedup")
		def request(suffix, header, detail=None, work_order=None):
			allocations = [dict(name=prefix + "-" + suffix + "-source", item_code=item_code,
				warehouse=warehouse, qty=1, **detail)] if detail else []
			doc = make_doc("Material Request", name=prefix + "-" + suffix, company=company,
				custom_production_shortage_request=1, docstatus=0, custom_shortage_source_stock_entry=header,
				custom_shortage_source_item_row="original" if header else None, custom_shortage_source_work_order=work_order,
				items=[dict(name=prefix + "-" + suffix + "-item", item_code=item_code, warehouse=warehouse if not detail else None, stock_qty=1)],
				custom_shortage_source_allocations=allocations)
			doc.db_insert()
			for row in doc.get_all_children():
				row.db_insert()
			return doc.name
		try:
			edited = request("edited", "STALE", dict(source_doctype="Stock Entry", source_name="STE-new", source_row="updated"))
			history = request("header-only", "STE-history")
			work = request("work", None, dict(source_doctype="Work Order", source_name="WO-1", source_row="component"), "WO-1")
			find = supplier_purchase_consolidation._find_open_shortage_request
			self.assertEqual(find(company, "Stock Entry", "STE-new", item_code, warehouse, "updated"), edited)
			self.assertIsNone(find(company, "Stock Entry", "STALE", item_code, warehouse, "original"))
			self.assertIsNone(find(company, "Stock Entry", "STE-new", item_code, "Unrelated Warehouse", "updated"))
			self.assertIsNone(find("Unrelated Company", "Stock Entry", "STE-new", item_code, warehouse, "updated"))
			self.assertEqual(find(company, "Stock Entry", "STE-history", item_code, warehouse, "original"), history)
			self.assertEqual(find(company, "Work Order", "WO-1", item_code, warehouse, ""), work)
		finally:
			frappe.db.rollback(save_point="test_shortage_source_dedup")


class TestPurchaseComparisonSources(TestCase):
	def setUp(self):
		self.request = make_doc("Material Request", name="MR-1", items=[
			{"name": "mr-a", "item_code": "A", "qty": 2, "uom": "Nos", "warehouse": "WH-A"},
			{"name": "mr-b", "item_code": "A", "qty": 5, "uom": "Nos", "warehouse": "WH-B"},
		])
		self.comparison = make_doc("Purchase Comparison", name="COMPARE", material_request=self.request.name, items=[
			{"item_code": row.item_code, "material_request_item": row.name, "qty": row.qty,
				"uom": row.uom, "warehouse": row.warehouse}
			for row in self.request.items
		])

	def test_comparison_and_draft_keep_each_duplicate_demand(self):
		comparison = self.comparison
		supplier = frappe._dict(name="SUP", supplier_name="Supplier")

		def quote(_name, _supplier, _code, qty, *_args):
			return frappe._dict(supplier="SUP", supplier_name="Supplier", price_source="Item Price",
				recommended_rate=10, recommended_qty=qty, recommended_total=qty * 10,
				direct_total=None, savings=0, min_order_qty=0, quote_valid_till=None, payment_terms=None, note=None)

		with (
			patch.object(frappe, "get_cached_value", side_effect=lambda doctype, *_: "Nos" if doctype == "Item" else "CNY"),
			patch.object(frappe, "get_doc", return_value=self.request),
			patch.object(frappe, "get_all", return_value=[]),
			patch.object(purchase_comparison, "_get_formula_supplier_names", return_value=set()),
			patch.object(purchase_comparison, "comparison_formula", return_value=None),
			patch.multiple(purchase_comparison.engine,
				_get_tier_rules_by_item=Mock(return_value={}), _get_quotation_rows_by_item=Mock(return_value={}),
				_get_item_prices_by_item=Mock(return_value={}), _get_po_rates_by_item=Mock(return_value={}),
				_get_suppliers_universe=Mock(return_value={supplier.name: supplier}), _build_supplier_row=Mock(side_effect=quote)),
		):
			purchase_comparison.run_comparison(comparison)
		comparison.validate()
		self.assertEqual([(r.material_request_item, r.material_request_item_verified) for r in comparison.rows],
			[("mr-a", 1), ("mr-b", 1)])

		with (
			patch.object(frappe, "get_doc", side_effect=lambda doctype, *_, **kw:
				self.request if doctype == "Material Request" else comparison),
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe, "get_cached_value", return_value="Nos"),
			patch.object(supplier_purchase_consolidation, "shortage_order_quantities", return_value=([], {}, {})),
			patch.object(comparison, "db_set"),
			patch.object(purchase_comparison, "_add_item_to_supplier_po_draft", return_value={"purchase_order": "PO"}) as add,
		):
			self.assertEqual(purchase_comparison._create_po_drafts(comparison.name), ["PO"])
			self.assertEqual([(c.kwargs["qty"], c.kwargs["material_request_item"], c.kwargs["warehouse"])
				for c in add.call_args_list], [(2, "mr-a", "WH-A"), (5, "mr-b", "WH-B")])
			comparison.rows[0].material_request_item_verified = 0
			add.reset_mock()
			with self.assertRaises(frappe.ValidationError):
				purchase_comparison._create_po_drafts(comparison.name)
			add.assert_not_called()

	def test_editing_a_saved_comparison_cannot_mark_a_different_source_verified(self):
		fields = {"name": "comparison-row", "item_code": "A", "material_request_item_verified": 1}
		old = frappe._dict(material_request="MR-1", status="Compared", rows=[
			frappe._dict(fields, material_request_item="mr-a"),
		])
		row = self.comparison.append("rows", dict(fields, material_request_item="mr-a"))
		with patch.object(self.comparison, "get_doc_before_save", return_value=old):
			self.comparison.validate()
			self.assertEqual(row.get("material_request_item_verified"), 1)
			row.material_request_item = "mr-b"
			self.comparison.validate()
			self.assertEqual(row.get("material_request_item_verified"), 0)

	def test_refreshing_material_request_preserves_verified_sources_for_display(self):
		comparison = self.comparison
		comparison.append("rows", {"item_code": "A", "material_request_item": "mr-b",
			"material_request_item_verified": 1})
		comparison.append("rows", {"item_code": "A", "material_request_item": "another-request"})
		with (
			patch.object(purchase_comparison, "create_from_material_request", return_value=comparison.name),
			patch.object(frappe, "get_doc", side_effect=[self.request, comparison]),
		):
			result = purchase_comparison.get_material_request_comparison(self.request.name)
		self.assertEqual(result["rows"][0]["material_request_item"], "mr-b")
		self.assertEqual(result["rows"][0]["material_request_item_verified"], 1)
		self.assertNotIn("material_request_item", result["rows"][1])
		mirror = self.request.append("custom_supplier_comparison_results", {**result["rows"][0], "name": "mirror"})
		with (
			patch.object(frappe, "get_list", return_value=[frappe._dict(name=self.request.name)]),
			patch.object(frappe, "get_all", return_value=[
				frappe._dict(name="mr-b", parent=self.request.name, idx=2, item_code="A", item_name="Part A"),
			]),
		):
			display.onload(self.request)
		line = summaries(self.request, "custom_supplier_comparison_results")[mirror.name]
		self.assertEqual((line["status"], line["idx"]), ("resolved", 2))

	def test_refresh_does_not_copy_a_source_field_the_viewer_cannot_read(self):
		self.comparison.append("rows", {"item_code": "A", "material_request_item": "mr-b"})
		field = frappe.get_meta("Purchase Comparison Row").get_field("material_request_item")
		with (
			patch.object(purchase_comparison, "create_from_material_request", return_value=self.comparison.name),
			patch.object(frappe, "get_doc", side_effect=[self.request, self.comparison]),
			patch.object(field, "permlevel", 9),
			patch.object(self.comparison, "get_permlevel_access", return_value=[0]),
		):
			result = purchase_comparison.get_material_request_comparison(self.request.name)
		self.assertNotIn("material_request_item", result["rows"][0])
		self.assertNotIn("material_request_item_verified", result["rows"][0])
