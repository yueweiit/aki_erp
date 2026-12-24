from unittest import TestCase
from unittest.mock import patch

import frappe

from client_akivision.utils import material_request_sources as sources
from client_akivision.utils.material_request_workflow import validate_item_details


def request(**values):
	doc = frappe.get_doc(
		{
			"doctype": "Material Request",
			"name": "MR-1",
			"company": "AKI",
			"material_request_type": "Purchase",
			"custom_production_shortage_request": 1,
			"items": [{"name": "line", "item_code": "part", "qty": 7, "uom": "Box", "stock_uom": "Nos"}],
			**values,
		}
	)
	return doc


def allocate(doc, dt="Work Order", name="WO", **values):
	return doc.append(
		"custom_shortage_source_allocations",
		{
			"name": f"source-{len(doc.custom_shortage_source_allocations) + 1}",
			"source_doctype": dt,
			"source_name": name,
			"item_code": "part",
			"qty": 3,
			**values,
		},
	)


class TestMaterialRequestSources(TestCase):
	@classmethod
	def setUpClass(cls):
		# Load the real field permissions before isolating business queries in get_list.
		for dt in (
			"Sales Order",
			"Sales Order Item",
			"BOM",
			"BOM Item",
			"BOM Explosion Item",
			"Work Order",
			"Stock Entry",
			"Stock Entry Detail",
			"Item",
		):
			frappe.get_meta(dt)

	def test_unrelated_requests_and_unlinked_rows_do_not_query(self):
		with patch.object(sources, "_read") as read:
			for doc in (
				request(custom_production_shortage_request=0, custom_shortage_source_work_order="WO"),
				request(material_request_type="Material Issue", custom_shortage_source_work_order="WO"),
				request(__islocal=1, custom_shortage_source_work_order="WO"),
				request(),
			):
				sources.onload(doc)
				self.assertFalse(doc.get_onload().get("aki_material_sources"))
			read.assert_not_called()

	def test_aggregate_bom_usage_and_keep_order_work_and_shortage_units_separate(self):
		doc = request(custom_item_details=[{"item_code": "part", "issue_qty": 42}])
		allocate(doc, qty=3)
		allocate(doc, qty=4)
		before = doc.as_dict()
		records = {
			"Work Order": [
				frappe._dict(
					name="WO",
					production_item="product",
					qty=10,
					stock_uom="Nos",
					bom_no="BOM",
					sales_order="SO",
					sales_order_item="so-2",
				)
			],
			"Sales Order": [
				frappe._dict(
					name="SO",
					po_no="customer-1",
					line=f"so-{idx}",
					product="product",
					line_qty=idx,
					line_uom="Pair",
					model="MOD",
				)
				for idx in (1, 2)
			],
			"BOM": [
				frappe._dict(
					name="BOM",
					item="product",
					component="part",
					quantity=2,
					uom="Nos",
					usage_qty=qty,
					usage_uom="kg",
				)
				for qty in (1.25, 2.25)
			],
		}

		def get_list(doctype, *, filters, **kwargs):
			self.assertEqual(filters["company"], "AKI")
			self.assertEqual(len(filters["name"][1]), 1)
			if doctype == "BOM" and "track_semi_finished_goods" not in kwargs["fields"]:
				self.assertEqual(filters["items.item_code"], ["in", ["part"]])
			return records[doctype]

		with patch("frappe.get_list", side_effect=get_list) as read:
			sources.onload(doc)
			self.assertEqual(read.call_count, 4)
			sources.onload(doc)
		rows = doc.get_onload("aki_material_sources")["line"]
		self.assertEqual([s.qty for s in rows], [3, 4])
		s = rows[0]
		self.assertEqual(
			(s.uom, s.work_qty, s.work_uom, s.order_qty, s.order_uom), ("Nos", 10, "Nos", 2, "Pair")
		)
		self.assertEqual(
			(s.customer_order, s.model, s.bom_qty, s.bom_uom, s.output_qty),
			("customer-1", "MOD", 3.5, "kg", 2),
		)
		for key in ("items", "custom_item_details", "custom_shortage_source_allocations"):
			self.assertEqual(doc.as_dict()[key], before[key])

	def test_direct_sales_order_matches_the_referenced_line_only(self):
		doc = request()
		allocate(doc, "Sales Order", "SO", source_row="so-row")
		allocate(doc, "Sales Order", "SO", source_row="other-row")
		records = [
			frappe._dict(name="SO", line="so-row", product="part", line_qty=5, model="MOD", po_no="P"),
			frappe._dict(name="SO", line="other-row", product="other", line_qty=8, model="OTHER", po_no="P"),
		]
		with patch("frappe.get_list", return_value=records):
			sources.onload(doc)
		rows = doc.get_onload("aki_material_sources")["line"]
		self.assertEqual(rows[0].order_qty, 5)
		self.assertIsNone(rows[1].order_qty)
		self.assertIsNone(rows[1].model)

	def test_shortage_unit_survives_purchasing_uom_conversion_and_resave(self):
		doc = request(custom_aki_supply_demand="demand")
		doc.items[0].update({"uom": "Nos", "qty": 10, "stock_qty": 10, "conversion_factor": 1})
		src = allocate(doc, qty=10)
		sources.capture_source_units(doc)
		self.assertEqual(src.source_uom, "Nos")
		doc._doc_before_save = frappe.get_doc(doc.as_dict())
		doc.items[0].update({"uom": "Box", "qty": 1, "conversion_factor": 10})
		src.source_uom = "Box"
		sources.capture_source_units(doc)
		row = next(sources._sources(doc))
		self.assertEqual((row.qty, row.uom), (10, "Nos"))
		self.assertEqual((doc.items[0].qty, doc.items[0].uom, doc.items[0].stock_qty), (1, "Box", 10))
		# A historical source without a snapshot must not acquire the current purchase unit.
		doc._doc_before_save.custom_shortage_source_allocations[0].source_uom = None
		sources.capture_source_units(doc)
		self.assertIsNone(src.source_uom)
		self.assertEqual(next(sources._sources(doc)).uom, "Nos")

	def test_stock_entry_source_uses_recorded_or_exact_line_unit(self):
		doc = request()
		src = allocate(doc, "Stock Entry", "SE", source_row="original")
		sources.capture_source_units(doc)
		doc.items[0].uom = "Nos"
		self.assertEqual(next(sources._sources(doc)).uom, "Box")
		src.source_uom = None
		allocate(doc, "Stock Entry", "SE", source_row="missing")

		def get_list(dt, *, fields, filters, **kwargs):
			self.assertEqual(dt, "Stock Entry")
			if "items.uom as line_uom" in fields:
				return [
					frappe._dict(name="SE", line="original", component="part", line_uom="Carton"),
					frappe._dict(name="SE", line="other", component="part", line_uom="Nos"),
				]
			return [frappe._dict(name="SE")]

		with patch("frappe.get_list", side_effect=get_list):
			sources.onload(doc)
		self.assertEqual([s.uom for s in doc.get_onload("aki_material_sources")["line"]], ["Carton", None])

	def test_same_bom_supports_direct_exploded_and_tracked_semi_finished_goods(self):
		rows = [
			frappe._dict(bom_no=bom, item_code="part", product="FG", exploded=mode, model="M")
			for bom, mode in (("B", 0), ("B", 1), ("Tracked", 1))
		]

		def get_list(dt, *, fields, filters, **kwargs):
			self.assertEqual((dt, filters["company"]), ("BOM", "AKI"))
			names = filters["name"][1]
			if "track_semi_finished_goods" in fields:
				return [
					frappe._dict(
						name=n,
						item="FG",
						quantity=2,
						uom="Nos",
						track_semi_finished_goods=int(n == "Tracked"),
					)
					for n in names
				]
			exploded = "exploded_items.item_code" in filters
			self.assertEqual(names, ["B"] if exploded else ["B", "Tracked"])
			self.assertIn(("exploded_items" if exploded else "items") + ".stock_qty as usage_qty", fields)
			return [
				frappe._dict(name=n, component="part", usage_qty=8 if exploded else 3, usage_uom="kg")
				for n in names
			]

		with patch("frappe.get_list", side_effect=get_list) as read:
			sources._bom(rows, "AKI")
			self.assertEqual(read.call_count, 3)
		self.assertEqual([(s.bom_qty, s.output_qty) for s in rows], [(3, 2), (8, 2), (3, 2)])

	def test_exploded_work_order_uses_leaf_and_keeps_visible_header_without_component(self):
		doc = request()
		allocate(doc)

		def get_list(dt, *, fields, filters, **kwargs):
			if dt == "Work Order":
				self.assertIn("use_multi_level_bom", fields)
				return [frappe._dict(name="WO", production_item="FG", bom_no="B", use_multi_level_bom=1)]
			if dt == "Item":
				return []
			if "track_semi_finished_goods" in fields:
				return [frappe._dict(name="B", item="FG", quantity=1, uom="Nos")]
			self.assertIn("exploded_items.item_code", filters)
			raise frappe.PermissionError

		with patch("frappe.get_list", side_effect=get_list):
			sources.onload(doc)
		row = doc.get_onload("aki_material_sources")["line"][0]
		self.assertEqual(row.bom_no, "B")
		self.assertIsNone(row.bom_qty)

	def test_manual_purchase_details_follow_identity_and_refuse_deleted_rows(self):
		for old_id in ("line", "new-material-request-item-expired", None):
			with self.subTest(old_id=old_id):
				doc = request(
					custom_item_details=[
						{
							"name": "detail",
							"item_code": "part",
							"material_request_item": old_id,
							"material_request_item_idx": 1,
						}
					]
				)
				doc.append("items", {"name": "second", "item_code": "part", "warehouse": "W"})
				doc._doc_before_save = frappe.get_doc(doc.as_dict())
				doc.items.reverse()
				for i, row in enumerate(doc.items, 1):
					row.idx = i
				validate_item_details(doc)
				d = doc.custom_item_details[0]
				self.assertEqual((d.material_request_item, d.material_request_item_idx), ("line", 2))
				doc._doc_before_save = frappe.get_doc(doc.as_dict())
				doc.items.pop()
				d.material_request_item_idx = 1
				with self.assertRaises(frappe.ValidationError):
					validate_item_details(doc)
				d.material_request_item = "second"
				validate_item_details(doc)
				self.assertEqual(d.material_request_item_idx, 1)

	def test_first_save_maps_temporary_id_to_the_named_row(self):
		doc = request(
			custom_item_details=[
				{"item_code": "part", "material_request_item": "temp", "material_request_item_idx": 1}
			]
		)
		doc.append("items", {"name": "second", "localname": "temp", "item_code": "part"})
		validate_item_details(doc)
		d = doc.custom_item_details[0]
		self.assertEqual((d.material_request_item, d.material_request_item_idx), ("second", 2))

	def test_ambiguous_source_is_not_repeated_across_same_code_rows(self):
		doc = request()
		doc.append(
			"items", {"name": "line-2", "item_code": "part", "warehouse": "W", "sales_order_item": "so-row"}
		)
		allocate(doc)
		allocate(doc, warehouse="W")
		allocate(doc, "Sales Order", "SO", source_row="so-row")
		self.assertEqual(
			[(row.name, src.name) for row, src in sources._match_rows(doc)],
			[("line-2", "source-2"), ("line-2", "source-3")],
		)
		with patch("frappe.get_list", return_value=[]):
			sources.onload(doc)
		self.assertEqual(set(doc.get_onload("aki_material_sources")), {"line-2"})
		self.assertEqual(
			[s.allocation for s in doc.get_onload("aki_unmatched_material_sources")], ["source-1"]
		)

	def test_legacy_stock_entry_follows_work_and_root_order(self):
		doc = request(custom_shortage_source_stock_entry="SE")
		records = {
			"Stock Entry": [frappe._dict(name="SE", work_order="WO")],
			"Work Order": [
				frappe._dict(name="WO", custom_root_work_order="Root", production_item="child"),
				frappe._dict(name="Root", sales_order="SO", sales_order_item="so-row"),
			],
			"Sales Order": [
				frappe._dict(name="SO", line="so-row", product="parent", line_qty=20, model="Parent")
			],
			"Item": [frappe._dict(name="child", custom_external_model="Child")],
		}

		def get_list(doctype, *, filters, **kwargs):
			return [row for row in records[doctype] if row.name in filters["name"][1]]

		with patch("frappe.get_list", side_effect=get_list):
			sources.onload(doc)
		row = doc.get_onload("aki_material_sources")["line"][0]
		self.assertEqual(
			(row.qty, row.work_order, row.sales_order, row.order_qty, row.model), (7, "WO", "SO", 20, "Child")
		)

	def test_inaccessible_sources_are_omitted(self):
		doc = request(custom_shortage_source_sales_order="SO")
		allocate(doc, "Stock Entry", "SE", work_order="WO")
		with (
			patch("frappe.has_permission", side_effect=lambda dt, *args: dt != "Sales Order"),
			patch("frappe.get_list", side_effect=frappe.PermissionError) as read,
		):
			sources.onload(doc)
		self.assertEqual([c.args[0] for c in read.call_args_list], ["Stock Entry", "Work Order"])
		row = doc.get_onload("aki_material_sources")["line"][0]
		self.assertEqual(row.qty, 3)
		self.assertFalse(
			any((row.stock_entry, row.work_order, row.sales_order, row.product, row.model, row.bom_no))
		)
