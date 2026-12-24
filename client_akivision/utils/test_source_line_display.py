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
