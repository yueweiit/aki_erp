"""Acceptance regressions for purchase output, FIFO costs and production recovery."""

from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from client_akivision.utils import (
	automatic_delivery, bom_fifo_costs, bom_purchase_fifo, purchase_order_print,
	quality_release, supply_backfill, supply_buying, supply_events, supply_setup, supply_view, supply_work_orders,
	test_sales_supply_plan as fixtures,
)


class TestFifoLayers(TestCase):
	def movement(self, name, warehouse, qty, **values):
		row = frappe._dict(name=name, item_code="M", warehouse=warehouse, actual_qty=qty, posting_datetime=name,
			creation=name, voucher_type="Purchase Receipt", voucher_no=name, voucher_detail_no=name + "row")
		row.update(values)
		return row

	def test_ordered_release_cross_warehouse_with_wip_return_and_price_confirmation(self):
		rows = [
			self.movement("01", "Hold", 6, purchase_line="P1"),
			self.movement("02", "Second", 10, purchase_line="P2"),
		]
		transfer = dict(voucher_type="Stock Entry", voucher_no="ST1", voucher_detail_no="ST1D", source="Hold",
			target="First", source_state="Quarantine", release_kind="Accepted", release_source="01row")
		rows.extend([
			self.movement("03", "Hold", -6, **transfer),
			self.movement("03", "First", 6, **transfer),
		])
		with patch.object(bom_purchase_fifo, "_identities", return_value={}):
			layers = bom_purchase_fifo._replay(rows, {"First", "Second"})
		prices = {"P1": ("M", "PO1", 10), "P2": ("M", "PO2", 14)}
		price, missing, unpriced, detail = bom_purchase_fifo.consume_for_cost(
			"M", bom_purchase_fifo.decimal(10), layers, prices,
		)
		# Order by release, not the day the older shipment arrived in quarantine.
		self.assertEqual((price, missing, unpriced, detail[0]["purchase_order"]), (140, 0, 0, "PO2"))
		issue = dict(voucher_type="Stock Entry", voucher_no="ST2", voucher_detail_no="ST2D", source="First", target="WIP")
		return_issue = dict(voucher_type="Stock Entry", voucher_no="ST3", voucher_detail_no="ST3D", source="WIP", target="First")
		rows += [self.movement("04", "First", -6, **issue), self.movement("04", "WIP", 6, **issue)]
		rows += [self.movement("05", "WIP", -2, **return_issue), self.movement("05", "First", 2, **return_issue)]
		rows += [self.movement("06", "Second", -10, voucher_type="Purchase Receipt", return_row="02row")]
		with patch.object(bom_purchase_fifo, "_identities", return_value={}):
			layers = bom_purchase_fifo._replay(rows, {"First", "Second"})
		amount, qty, unknown, info = bom_purchase_fifo.consume_for_cost("M", 5, layers, prices)
		self.assertEqual((amount, qty, unknown, info[0]["receipt"]), (20, 3, 0, "01"))

	def test_one_fifo_plan_covers_repeated_material_in_child_and_parent(self):
		calc = bom_fifo_costs.Calculation("AKI")
		calculation_row = bom_fifo_costs.Component
		qty = bom_purchase_fifo.decimal
		components = [
			calculation_row("M", qty(6)),
			calculation_row("PROD", qty(1), children=[calculation_row("M", qty(4))]),
		]
		lots = [
			("A", bom_purchase_fifo.Layer(qty(6), ("01",), "PO1", "PR1", "PR1A")),
			("B", bom_purchase_fifo.Layer(qty(10), ("02",), "PO2", "PR2", "PR2A")),
		]
		with patch.object(calc, "components", return_value=components), patch.object(
			bom_purchase_fifo, "cost_inputs", return_value=({"M": lots},
				{"PO1": ("M", "PO1", qty(10)), "PO2": ("M", "PO2", qty(14))}),
		):
			cost = calc.calculate(frappe._dict())
		self.assertEqual(cost.rates["M"], qty("11.60"))
		self.assertEqual(sum(cost.amounts), 116)
		self.assertEqual([row["qty"] for row in cost["items"][0]["batches"]], ["6", "4"])

		# When the parent buys the subassembly, the expanded view still models
		# all raw materials needed to make it.
		components[1] = calculation_row("PROD", qty(1))
		with (
			patch.object(calc, "components", return_value=components),
			patch.object(bom_purchase_fifo, "cost_inputs", return_value=({}, {})),
		):
			purchased = calc.calculate(frappe._dict())
		doc = frappe._dict(
			flags=frappe._dict(aki_fifo_pricing=purchased, aki_fifo_calculation=calc),
			exploded_items=[frappe._dict(item_code="M", stock_qty=10, precision=lambda field: 2)],
		)
		with patch.object(frappe, "get_cached_value", return_value=False):
			bom_fifo_costs.exploded_amounts(doc)
		self.assertEqual(sum(purchased.amounts), 60)
		self.assertEqual((doc.exploded_items[0].rate, doc.exploded_items[0].amount), (11.6, 116))


	def test_production_movements_exclude_only_the_work_orders_stock_from_a_shared_warehouse(self):
		rows = [
			self.movement("01", "A", 6, purchase_line="P1"),
			self.movement("02", "B", 10, purchase_line="P2"),
		]
		issue = dict(voucher_type="Stock Entry", voucher_no="I", voucher_detail_no="I-row",
			purpose="Material Transfer for Manufacture", work_order="W", source="A", target="B")
		rows.extend([self.movement("03", "A", -4, **issue), self.movement("03", "B", 4, **issue)])
		prices = {"P1": ("M", "PO1", 10), "P2": ("M", "PO2", 14)}
		with patch.object(bom_purchase_fifo, "_identities", return_value={}):
			layers = bom_purchase_fifo._replay(rows, {"A", "B"})
			amount, missing, _, _ = bom_purchase_fifo.consume_for_cost("M", 16, layers, prices)
			self.assertEqual((amount, missing), (160, 4))

			rows.append(self.movement("04", "B", -3, voucher_type="Stock Entry", purpose="Manufacture", work_order="W"))
			return_issue = dict(issue, voucher_no="R", voucher_detail_no="R-row", source="B", target="A", is_return=1)
			rows.extend([self.movement("05", "B", -1, **return_issue), self.movement("05", "A", 1, **return_issue)])
			layers = bom_purchase_fifo._replay(rows, {"A", "B"})
			amount, missing, _, _ = bom_purchase_fifo.consume_for_cost("M", 13, layers, prices)
			self.assertEqual((amount, missing), (170, 0))


class TestPurchasePrintLayout(TestCase):
	def test_deduplicate_saved_address_without_dropping_street_or_foreign_country(self):
		for raw, expected in (
			("广东省东莞市南城街道18号<br>东莞市<br>广东省<br>China<br><br>", "广东省东莞市南城街道18号"),
			("广东省<br>广东省东莞市南城街道18号<br>东莞市<br>广东省<br>China", "广东省东莞市南城街道18号"),
			("南城街道18号<br>东莞市<br>广东省<br>China", "南城街道18号\n东莞市\n广东省"),
			("天山路88号<br>上海<br>China", "天山路88号\n上海"),
			("21 Market Street, Suite 4<br/>San Francisco<br>CA 94103<br>United States",
				"21 Market Street, Suite 4\nSan Francisco\nCA 94103\nUnited States"),
			("China", "China"),
		):
			with self.subTest(expected=expected):
				self.assertEqual(purchase_order_print._print_address(raw), expected)

	def test_company_print_names_and_currency_follow_the_order(self):
		from frappe.translate import print_language

		company = frappe._dict(
			company_name="test", custom_aki_po_legal_name="样张公司", custom_aki_po_english_name="Sample Ltd",
		)
		doc = frappe._dict(
			company="test", currency="USD", docstatus=1, grand_total=123, precision=lambda _field: 2,
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=company),
			patch.object(purchase_order_print, "_money_rows", return_value=[]),
			print_language("en"),
		):
			data = purchase_order_print._data(doc)
			self.assertEqual((data.company, data.english_name), ("样张公司", "Sample Ltd"))
			self.assertEqual(data.columns[6], "金额（USD）")
			self.assertEqual(data.rows, [])
			company.custom_aki_po_legal_name = "  "
			company.custom_aki_po_english_name = ""
			data = purchase_order_print._data(doc)
			self.assertEqual(data.company, "阿基视觉科技（东莞）有限公司")
			self.assertEqual(data.english_name, "AKI VISION TECHNOLOGY (Dongguan) co., ltd")

	def test_excel_header_height_keeps_all_lines_of_a_hyphenated_email(self):
		from openpyxl import load_workbook

		email = "supplier-coordination-and-shipping@example-industrial-distribution.test"
		doc = frappe._dict(
			name="PO-PRINT-QA", company="test", currency="CNY", docstatus=1, transaction_date="2026-12-30",
			contact_email=email, grand_total=0, precision=lambda _field: 2,
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=frappe._dict()),
			patch.object(purchase_order_print, "_money_rows", return_value=[]),
		):
			data = purchase_order_print._data(doc)
		book = load_workbook(BytesIO(purchase_order_print._excel(data)))
		sheet = book.active
		self.assertEqual(sheet["I7"].value, email)
		self.assertEqual(sheet.row_dimensions[5].height, 18)
		self.assertGreaterEqual(sheet.row_dimensions[7].height, 48)
		book.close()

	def test_long_delivery_plan_continues_in_excel_and_keeps_pdf_closing_on_one_page(self):
		from unicodedata import normalize

		from openpyxl import load_workbook
		from pypdf import PdfReader

		items = [
			dict(name=f"ITEM-{i}", item_code=f"REVITEM{i:02d}", item_name="镜片", uom="Pcs",
				qty=1, net_amount=25)
			for i in range(1, 9)
		]
		items[-1].update(qty=55, net_amount=1375)
		plans = [
			dict(idx=i+1, sequence=i+1, purchase_order_item=items[-1]["name"],
				planned_date=add_days("2026-01-02", i), planned_qty=1)
			for i in range(55)
		]
		doc = frappe.get_doc(dict(
			doctype="Purchase Order", company="test", name="LONG-PO-OUTPUT", currency="CNY",
			conversion_rate=1, docstatus=1, grand_total=1550, items=items, custom_delivery_plans=plans,
		))
		with patch.object(frappe, "get_cached_doc", return_value=frappe._dict()):
			data = purchase_order_print._data(doc)
		workbook = load_workbook(BytesIO(purchase_order_print._excel(data)))
		sheet = workbook.active
		detail_rows = list(sheet.iter_rows(min_row=11, max_row=10+len(data.rows), values_only=True))
		dates = [purchase_order_print._date(plan["planned_date"]) for plan in plans]
		remarks = "\n".join(row[9] for row in detail_rows if row[9])
		self.assertEqual(remarks.splitlines(), ["交付计划", *(f"{day} · 1" for day in dates)])
		self.assertEqual([row[0] for row in detail_rows if row[0]], list(range(1, 9)))
		self.assertEqual(sum(row[4] or 0 for row in detail_rows), 62)
		self.assertEqual(sum(row[6] or 0 for row in detail_rows), 1550)
		self.assertGreater(sum(bool(row[9]) for row in detail_rows), 1)
		self.assertLess(max(sheet.row_dimensions[i].height for i in range(11, 11+len(data.rows))), 409)
		workbook.close()

		pages = ["".join(normalize("NFKC", page.extract_text()).split())
			for page in PdfReader(BytesIO(purchase_order_print._pdf(data))).pages]
		self.assertGreater(len(pages), 1)
		all_text = "".join(pages)
		self.assertTrue(all(all_text.count(f"{day}·1") == 1 for day in dates))
		self.assertEqual(all_text.count("REVITEM08"), 1)
		for label in ("合计", "采购条约", "月结60天", "AKI-CG-001"):
			self.assertIn(label, pages[-1])
			self.assertEqual(all_text.count(label), 1)

	def test_unbroken_remark_is_preserved_in_continuation_rows(self):
		remark = "镜头装配编号AKI-REFERENCE" * 40
		parts = list(purchase_order_print._remark_parts(remark))
		self.assertGreater(len(parts), 1)
		self.assertEqual("".join(parts), remark)


class TestPurchaseBomSupply(TestCase):
	@classmethod
	def setUpClass(cls):
		fixtures.TestSalesSupplyPlan.setUpClass()
		cls.case = fixtures.TestSalesSupplyPlan()

	@classmethod
	def tearDownClass(cls):
		fixtures.TestSalesSupplyPlan.tearDownClass()

	def setUp(self):
		self.case.setUp()
		self.company = self.case.company.name
		self.wh = self.case.wh

	def tearDown(self):
		self.case.tearDown()

	def po(self, item, qty, rate, taxes=None, **values):
		data = dict(doctype="Purchase Order", company=self.company, supplier=self.case.supplier,
			transaction_date=today(), schedule_date=add_days(today(), 2),
			items=[dict(item_code=item, qty=qty, rate=rate, warehouse=self.wh, schedule_date=add_days(today(), 2))])
		if taxes:
			data["taxes"] = taxes
		data.update(values)
		return frappe.get_doc(data).insert().submit()

	def release_po(self, po, qty, second):
		receipt = frappe.get_doc(quality_release.make_quarantine_receipt(purchase_order=po.name))
		receipt.items[0].qty = receipt.items[0].received_qty = qty
		minute = 1 if second < 3 else 4
		receipt.update(dict(set_posting_time=1, posting_time=f"00:{minute:02d}:{second:02d}"))
		receipt.insert().submit()
		stock_qty = receipt.items[0].stock_qty
		inspection = frappe.get_doc(quality_release.make_inspection("Purchase Receipt", receipt.name, receipt.items[0].name))
		inspection.custom_accepted_qty = stock_qty
		inspection.insert().submit()
		release = frappe.get_doc(quality_release.make_release(inspection.name, stock_qty, accepted_warehouse=self.wh))
		release.update(dict(set_posting_time=1, posting_time=f"00:{minute + 1:02d}:{second:02d}"))
		release.insert().submit()
		return receipt

	def work(self, bom, qty=1, days=3):
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

		work = make_work_order(bom.name, bom.item, qty=qty, company=self.company, use_multi_level_bom=0)
		work.update(dict(source_warehouse=self.wh, fg_warehouse=self.wh,
			wip_warehouse=frappe.db.get_value("Company", self.company, "default_wip_warehouse") or self.wh,
			planned_start_date=add_days(today(), days)))
		return work.insert().submit()

	def test_fifo_revalues_native_costs_from_accepted_purchase_rows_and_restores(self):
		raw = self.case.component()
		bom = self.case.make_bom(self.case.item, raw.name, 10)
		previous = bom.raw_material_cost
		self.assertEqual(bom_fifo_costs.preview_switch(self.company)["rows"][0]["new_material"], 0)
		bom_fifo_costs.apply_switch(self.company, 1)
		self.assertEqual((bom.reload().raw_material_cost, bom.get(bom_fifo_costs.STATE)), (0, "Incomplete"))
		po1 = self.po(raw.name, 6, 10)
		po2 = self.po(raw.name, 10, 14)
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual(bom.reload().raw_material_cost, 0)
		self.release_po(po1, 6, 1)
		self.release_po(po2, 10, 2)
		get_value = frappe.db.get_value

		def outdated_snapshot(doctype, *args, **kwargs):
			result = get_value(doctype, *args, **kwargs)
			if doctype == "BOM" and kwargs.get("for_update") and isinstance(result, dict) and bom_fifo_costs.UPDATED in result:
				result[bom_fifo_costs.UPDATED] = "newer version"
			return result

		with (
			patch.object(frappe.db, "get_value", side_effect=outdated_snapshot),
			patch.object(bom_fifo_costs.fulfilment_queue, "enqueue") as enqueue,
		):
			bom_fifo_costs.refresh(self.company, [raw.name])
			enqueue.assert_called_once_with(bom_fifo_costs.refresh, company=self.company, items=[raw.name],
				after="", queue="default", coalesce_company=self.company)
		self.assertEqual(bom.reload().raw_material_cost, 0)
		bom_fifo_costs.refresh(self.company, [raw.name])
		bom.reload()
		self.assertEqual((bom.items[0].rate, bom.raw_material_cost, bom.get(bom_fifo_costs.STATE)), (11.6, 116, "Complete"))
		self.assertEqual(sum(row.amount for row in bom.exploded_items), 116)
		detail = bom_fifo_costs.detail(bom.name)
		self.assertEqual([row["purchase_order"] for row in detail["items"][0]["batches"]], [po1.name, po2.name])
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		issue = make_stock_entry(item_code=raw.name, qty=10, from_warehouse=self.wh, company=self.company,
			do_not_save=True)
		issue.update(dict(set_posting_time=1, posting_time="00:03:00"))
		issue.insert().submit()
		ledger_before = frappe.get_all("Stock Ledger Entry", filters={"company": self.company}, fields=[
			"name", "actual_qty", "stock_value_difference", "valuation_rate", "qty_after_transaction"], order_by="name")
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual((bom.reload().raw_material_cost, bom.get(bom_fifo_costs.STATE)), (84, "Incomplete"))
		po3 = self.po(raw.name, 4, 15)
		self.release_po(po3, 4, 3)
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual(bom.reload().raw_material_cost, 144)
		# Mimic the persisted values from an approved post-submit price amendment.
		frappe.db.set_value("Purchase Order Item", po2.items[0].name, "base_net_amount", 160)
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual(bom.reload().raw_material_cost, 156)
		rows = {row.name: row for row in frappe.get_all("Stock Ledger Entry", filters={"company": self.company}, fields=[
			"name", "actual_qty", "stock_value_difference", "valuation_rate", "qty_after_transaction"])}
		self.assertEqual([rows[row.name] for row in ledger_before], ledger_before)
		bom_fifo_costs.apply_switch(self.company, 0)
		self.assertEqual(bom.reload().raw_material_cost, previous)

	def test_fifo_uses_discounted_posted_value_in_company_currency_per_stock_unit(self):
		raw = self.case.component()
		if not frappe.db.exists("UOM", "Box"):
			frappe.get_doc(dict(doctype="UOM", uom_name="Box", must_be_whole_number=1)).insert()
		raw.append("uoms", dict(uom="Box", conversion_factor=5))
		raw.save()
		frappe.db.set_value("Currency", "USD", "enabled", 1)
		bom = self.case.make_bom(self.case.item, raw.name, 10)
		bom_fifo_costs.apply_switch(self.company, 1)
		po = self.po(raw.name, 2, 50, currency="USD", conversion_rate=7,
			apply_discount_on="Net Total", additional_discount_percentage=10,
			items=[dict(item_code=raw.name, qty=2, uom="Box", conversion_factor=5, rate=50,
				warehouse=self.wh, schedule_date=add_days(today(), 2))],
			taxes=[dict(charge_type="On Net Total", account_head=self.case.company.default_expense_account,
				description="QA tax", rate=13, category="Total", add_deduct_tax="Add")])
		self.assertEqual((po.items[0].stock_qty, po.items[0].base_net_amount, po.total_taxes_and_charges), (10, 630, 11.7))
		self.release_po(po, 2, 1)
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual((bom.reload().items[0].rate, bom.raw_material_cost), (63, 630))

	def test_recover_old_sales_without_a_demand_and_reuse_work_order(self):
		order = self.case.fixture.order(5)
		frappe.db.set_value("Sales Order", order.name, {
			supply_setup.PLAN_SUPPLY_FIELD: 0, supply_setup.INFER_SUPPLY_FIELD: 0,
		})
		self.case.stock(self.case.item, 2)
		raw = self.case.component()
		bom = self.case.make_bom(self.case.item, raw.name, 2)
		self.assertTrue(frappe.db.exists("BOM", bom.name))
		self.assertEqual(supply_backfill.preview(self.company)["rows"][0]["qty"], 5)
		before = frappe.db.count("Stock Ledger Entry", {"company": self.company})
		first = supply_backfill.recover(self.company, order.name, self.case.item)
		(work,) = first["work_orders"]
		self.assertEqual(frappe.db.get_value("Work Order", work, ["qty", "docstatus"]), (3, 0))
		self.assertFalse(supply_backfill.recover(self.company, order.name)["work_orders"])
		self.assertEqual(frappe.db.count("Work Order", {"sales_order": order.name, "docstatus": ["<", 2]}), 1)
		self.assertEqual((order.reload().items[0].delivered_qty, self.case.demand(order).soft_qty), (0, 2))
		self.assertFalse(frappe.db.exists("Delivery Note Item", {"against_sales_order": order.name}))
		self.assertFalse(frappe.db.exists("Stock Reservation Entry", {"voucher_type": "Sales Order", "voucher_no": order.name}))
		self.assertEqual(frappe.db.count("Stock Ledger Entry", {"company": self.company}), before)
		self.assertTrue(automatic_delivery.process(order.name)["delivery_note"])
		self.assertEqual(order.reload().items[0].delivered_qty, 2)

	def test_bom_changes_queue_planning_only_for_existing_sales_demands(self):
		order = self.case.fixture.order(5)
		automatic_delivery.process(order.name)
		self.case.stock(self.case.item, 2)
		raw = self.case.component()
		frappe.enqueue.reset_mock()
		self.case.make_bom(self.case.item, raw.name, 2)
		events = [call.kwargs for call in frappe.enqueue.call_args_list if call.args == (supply_events.replan_affected,)]
		self.assertTrue(events)
		self.assertTrue(all(event.get("supply_only") for event in events))
		supply_events.replan_affected(self.company, [self.case.item], supply_only=True)
		frappe.enqueue.assert_any_call("client_akivision.utils.automatic_delivery.process", sales_order=order.name,
			background_queue="default", supply_only=True, queue="default", enqueue_after_commit=True)
		result = automatic_delivery.process(order.name, supply_only=True)
		(work,) = result["work_orders"]
		self.assertEqual(frappe.db.get_value("Work Order", work, ["qty", "docstatus"]), (3, 0))
		self.assertEqual(order.reload().items[0].delivered_qty, 0)

	def test_draft_work_order_does_not_remove_the_receiving_warehouse_from_fifo(self):
		from erpnext.manufacturing.doctype.work_order.work_order import make_work_order

		raw = self.case.component()
		bom = self.case.make_bom(self.case.item, raw.name, 10)
		bom_fifo_costs.apply_switch(self.company, 1)
		self.release_po(self.po(raw.name, 10, 10), 10, 1)
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual(bom.reload().raw_material_cost, 100)
		work = make_work_order(bom.name, bom.item, qty=1, company=self.company, use_multi_level_bom=0)
		work.update(dict(source_warehouse=self.wh, fg_warehouse=self.wh, wip_warehouse=self.wh,
			planned_start_date=add_days(today(), 2)))
		work.insert()
		bom_fifo_costs.refresh(self.company, [raw.name])
		self.assertEqual(bom.reload().raw_material_cost, 100)

	def test_fifo_restore_includes_inactive_boms_and_restores_children_before_new_parents(self):
		raw, semi, retired_item = (self.case.component() for _ in range(3))
		self.case.stock(raw.name, 2)
		suffix = frappe.generate_hash(length=8)

		def create(product, material, code, qty, child_bom=None):
			return frappe.get_doc(dict(doctype="BOM", item=product, custom_bom_code=code, quantity=1,
				company=self.company, currency="CNY", conversion_rate=1, rm_cost_as_per="Valuation Rate",
				set_rate_of_sub_assembly_item_based_on_bom=1, items=[dict(item_code=material, qty=qty,
					uom="Nos", stock_uom="Nos", source_warehouse=self.wh, bom_no=child_bom)],
			)).insert().submit()

		child = create(semi.name, raw.name, "ZZZ-COST-" + suffix, 2)
		retired = create(retired_item.name, raw.name, "RETIRED-COST-" + suffix, 2)
		legacy = child.raw_material_cost
		self.assertEqual(legacy, 40)
		bom_fifo_costs.apply_switch(self.company, 1)
		self.assertEqual(retired.reload().raw_material_cost, 0)
		retired.update(dict(is_active=0, is_default=0)).save()
		parent = create(self.case.item, semi.name, "AAA-COST-" + suffix, 1, child.name)
		self.assertLess(parent.name, child.name)
		self.assertEqual(parent.raw_material_cost, 0)
		bom_fifo_costs.apply_switch(self.company, 0)
		self.assertEqual((child.reload().raw_material_cost, parent.reload().raw_material_cost), (legacy, legacy))
		self.assertEqual(retired.reload().raw_material_cost, legacy)
		self.assertIsNone(retired.get(bom_fifo_costs.BACKUP))
		retired.update(dict(is_active=1, is_default=1)).save()
		self.assertEqual(retired.reload().raw_material_cost, legacy)

	def test_master_data_can_enter_unpriced_bom_but_cannot_read_amounts(self):
		from client_akivision.utils import bom_cost_permissions, job_profiles

		bom_fifo_costs.apply_switch(self.company, 1)
		items = []
		for _index in range(30):
			raw = self.case.component()
			frappe.db.set_value("Item", raw.name, "valuation_rate", 0)
			items.append(dict(item_code=raw.name, qty=1, uom="Nos"))
		user = frappe.get_doc(dict(doctype="User", email=f"bom-data-{frappe.generate_hash(length=8)}@example.test",
			first_name="BOM Data QA", send_welcome_email=0, role_profiles=[{"role_profile": job_profiles.DATA}])).insert()
		frappe.get_doc(dict(doctype="User Permission", user=user.name, allow="Company", for_value=self.company)).insert()
		frappe.set_user(user.name)
		try:
			bom = frappe.get_doc(dict(doctype="BOM", item=self.case.item, quantity=1, company=self.company,
				currency="CNY", items=items))
			bom.insert().submit()
			self.assertFalse(any("not found for item" in str(message) for message in frappe.message_log))
			self.assertFalse(bom_cost_permissions.can_view_costs())
			with self.assertRaises(frappe.PermissionError):
				bom_fifo_costs.detail(bom.name)
			bom.reload()
			bom.apply_fieldlevel_read_permissions()
			self.assertIsNone(bom.get("raw_material_cost"))
			self.assertIsNone(bom.items[0].get("rate"))
			self.assertIsNone(bom.get(bom_fifo_costs.DETAIL))
		finally:
			frappe.set_user("Administrator")

	def test_independent_work_order_and_sales_share_stock_by_need_date(self):
		raw = self.case.component()
		self.case._item_settings(raw.name, item_group="镜片", is_purchase_item=1)
		bom = self.case.make_bom(self.case.item, raw.name, 4)
		wo = self.work(bom)
		self.case.stock(raw.name, 4)
		order = self.case.fixture.order(1)
		# Process the later sales order first. The earlier standalone order
		# must retain the components and be exempt from redundant procurement.
		result = automatic_delivery.process(order.name)
		(d,) = supply_view.get_plan("Work Order", wo.name)
		self.assertEqual((d.stock_qty, d.arranged_qty), (4, 0))
		self.assertEqual(len(result["material_requests"]), 1)
		request = frappe.get_doc("Material Request", result["material_requests"][0])
		self.assertEqual(request.items[0].qty, 4)
		self.assertEqual(supply_work_orders.process(wo.name)["material_requests"], [])
		wo.update_status("Stopped")
		supply_work_orders.process(wo.name)
		self.assertEqual(supply_view.get_plan("Work Order", wo.name)[0].status, "Released")

	def test_earlier_unplanned_sales_bom_gets_stock_before_later_standalone_work(self):
		raw = self.case.component()
		self.case._item_settings(raw.name, item_group="镜片", is_purchase_item=1)
		bom = self.case.make_bom(self.case.item, raw.name, 4)
		self.case.stock(raw.name, 4)
		date = add_days(today(), 1)
		order = self.case.fixture.order(1, delivery_date=date, items=[dict(item_code=self.case.item, qty=1,
			rate=100, warehouse=self.wh, delivery_date=date)])
		wo = self.work(bom, days=10)
		self.assertFalse(frappe.db.exists("AKI Supply Demand", {"sales_order": order.name}))
		frappe.enqueue.assert_any_call(supply_work_orders.process, work_order=wo.name, company=self.company,
			queue="short", enqueue_after_commit=True)
		result = supply_work_orders.process(wo.name, company=self.company)
		sales = self.case.demand(order, raw.name)
		(standalone,) = supply_view.get_plan("Work Order", wo.name)
		self.assertEqual((sales.stock_qty, sales.arranged_qty, standalone.stock_qty, standalone.arranged_qty), (4, 0, 0, 4))
		self.assertEqual(len(result["material_requests"]), 1)
		self.assertFalse(frappe.db.exists("Delivery Note Item", {"against_sales_order": order.name}))

	def test_legacy_purchase_wait_does_not_switch_to_manufacture_after_a_bom_is_added(self):
		self.case._item_settings(self.case.item, item_group="镜片", is_purchase_item=1, custom_supply_mode=None)
		order = self.case.fixture.order(1)
		frappe.db.set_value("Sales Order", order.name, supply_setup.INFER_SUPPLY_FIELD, 0)
		automatic_delivery.process(order.name)
		self.assertEqual(self.case.demand(order).status, "Choose Source")
		self.case.set_mode(self.case.item, "外购")
		raw = self.case.component()
		self.case.make_bom(self.case.item, raw.name, 1)
		result = automatic_delivery.process(order.name, supply_only=True)
		self.assertFalse(result["work_orders"])
		self.assertEqual((self.case.demand(order).status, self.case.demand(order).route_basis), ("Choose Source", "Legacy"))

	def test_standalone_purchase_request_can_submit_and_map_to_purchase(self):
		raw = self.case.component()
		self.case._item_settings(raw.name, item_group="五金", is_purchase_item=1)
		bom = self.case.make_bom(self.case.item, raw.name, 3)
		self.case.quote(raw.name)
		wo = self.work(bom, qty=2)
		(mr,) = supply_work_orders.process(wo.name)["material_requests"]
		request = frappe.get_doc("Material Request", mr)
		self.assertEqual((request.items[0].qty, request.custom_shortage_source_work_order), (6, wo.name))
		self.assertFalse(request.get("custom_shortage_source_sales_order"))
		request.custom_preferred_supplier = self.case.supplier
		request.save().submit()
		demand = supply_buying.active_request(request)
		self.assertEqual(demand.root_work_order, wo.name)
		(purchase,) = supply_buying.process_request(request.name)
		po = frappe.get_doc("Purchase Order", purchase)
		self.assertEqual(po.items[0].qty, 6)
		po.submit()

	def test_print_pdf_and_excel_use_saved_transaction_tax_and_blank_signatures(self):
		from collections import Counter, defaultdict

		from openpyxl import load_workbook
		from pypdf import PdfReader

		from frappe.translate import print_language
		from frappe.utils.response import build_response

		company = frappe.get_doc("Company", self.company)
		account = company.default_expense_account
		po = self.po(self.case.item, 2, 100, taxes=[dict(charge_type="On Net Total", account_head=account,
			description="税费", rate=13, category="Total", add_deduct_tax="Add")], terms="<p>测试单独付款约定</p>")
		with print_language("en"):
			data = purchase_order_print.get_purchase_order_print_data(po.name)
			page = frappe.get_print(po.doctype, po.name, print_format=purchase_order_print.FORMAT,
				no_letterhead=1, doc=po)
		self.assertEqual((data.rows[0][5:8], data.total), ([113, 226, "13%"], 226))
		self.assertEqual([row[0] for row in data.rows], [1])
		self.assertEqual(page.count('<tr class="item">'), 1)
		fmt = frappe.get_meta("Purchase Order").default_print_format
		self.assertEqual(fmt, purchase_order_print.FORMAT)
		self.assertIn("文件编号：AKI-CG-001", page)
		self.assertIn("供应商编号：", page)
		self.assertIn("产品编号", page)
		self.assertIn("月结60天，转账。", page)
		self.assertIn("买方交期确认签章：", page)
		self.assertNotIn("测试单独付款约定", page)
		self.assertNotIn("Rock Niu", page)
		book = load_workbook(BytesIO(purchase_order_print._excel(data)))
		sheet = book.active
		header_cells = [sheet[cell] for cell in ("A5", "C5", "G5", "I5")]
		self.assertEqual({(cell.alignment.horizontal, cell.alignment.indent) for cell in header_cells}, {("left", 1)})
		self.assertEqual({cell.fill.fgColor.rgb for cell in header_cells[::2]}, {"FFF3F3F3"})
		self.assertEqual((sheet["F11"].value, sheet["G11"].value), (113, 226))
		self.assertEqual((sheet["A11"].value, sheet["A12"].value, sheet["F13"].value, sheet["G13"].value),
			(1, None, "合计", 226))
		self.assertEqual(sheet.print_title_rows, "$10:$10")
		self.assertEqual(tuple(sheet[f"A{index}"].value for index in range(15, 26)), data.terms)
		self.assertEqual([sheet[cell].value for cell in ("A29", "D29", "H29")], ["采购申请：", "审核：", "批准："])
		book.close()
		purchase_order_print.download(po.name, "pdf")
		self.assertTrue(frappe.response.filecontent.startswith(b"%PDF-"))
		reader = PdfReader(BytesIO(frappe.response.filecontent))
		self.assertEqual(len(reader.pages), 1)
		# wkhtmltopdf paints collapsed borders as filled rectangles. Ignore strokes rounded to zero width.
		horizontal_rules = defaultdict(set)
		operations = reader.pages[0].get_contents().operations
		for (args, operator), (_, next_operator) in zip(operations, operations[1:]):
			if operator == b"re" and next_operator in (b"f", b"f*"):
				x, y, width, height = map(float, args)
				if width > 5 and 0 < height <= 2:
					horizontal_rules[y].add((x, width))
		page_rule_width = max((width for rule in horizontal_rules.values() for _, width in rule), default=0)
		table_rules = Counter(len(rule) for rule in horizontal_rules.values()
			if sum(width for _, width in rule) >= page_rule_width * 0.95)
		self.assertGreaterEqual(table_rules[4], 5, "Supplier table borders")
		self.assertGreaterEqual(table_rules[len(data.columns)], 5, "Item and total table borders")
		self.assertGreaterEqual(table_rules[3], 4, "Signature and approval table borders")
		self.assertTrue(build_response().headers["Content-Disposition"].startswith("attachment;"))
		frappe.local.response = frappe._dict()
		purchase_order_print.download(po.name, "pdf", inline=1)
		preview = build_response()
		self.assertTrue(preview.data.startswith(b"%PDF-"))
		self.assertEqual(preview.mimetype, "application/pdf")
		self.assertTrue(preview.headers["Content-Disposition"].startswith("inline;"))
		frappe.local.response = frappe._dict()

	def test_compound_purchase_tax_uses_effective_rate_in_print_and_excel(self):
		from openpyxl import load_workbook

		company = frappe.get_doc("Company", self.company)
		po = self.po(self.case.item, 1, 100, taxes=[
			dict(charge_type="On Net Total", account_head=company.default_expense_account, description="VAT",
				rate=13, category="Total", add_deduct_tax="Add"),
			dict(charge_type="On Previous Row Amount", row_id=1, account_head=company.default_income_account,
				description="Surcharge", rate=10, category="Total", add_deduct_tax="Add"),
		])
		self.assertTrue(po.reload().item_wise_tax_details)
		data = purchase_order_print.get_purchase_order_print_data(po.name)
		self.assertEqual((data.rows[0][5:8], data.total), ([114.3, 114.3, "14.3%"], 114.3))
		page = frappe.render_template(purchase_order_print.TEMPLATE, {"purchase": data})
		self.assertIn("14.3%", page)
		book = load_workbook(BytesIO(purchase_order_print._excel(data)))
		self.assertEqual((book.active["G11"].value, book.active["H11"].value), (114.3, "14.3%"))
		book.close()

		# Historical orders may need their native tax detail reconstructed in memory.
		po.set("item_wise_tax_details", [])
		self.assertEqual(purchase_order_print._money_rows(po), data.rows[:len(po.items)])

	def test_foreign_currency_and_discount_use_saved_order_amounts(self):
		from openpyxl import load_workbook

		account = frappe.get_cached_value("Company", self.company, "default_expense_account")
		po = self.po(self.case.item, 1, 100, taxes=[dict(charge_type="On Net Total", account_head=account,
			description="VAT", rate=13, category="Total", add_deduct_tax="Add")],
			currency="USD", conversion_rate=7, apply_discount_on="Net Total", discount_amount=20)
		data = purchase_order_print.get_purchase_order_print_data(po.name)
		self.assertEqual((po.net_total, data.rows[0][5:8], data.total), (80, [90.4, 90.4, "13%"], 90.4))
		page = frappe.render_template(purchase_order_print.TEMPLATE, {"purchase": data})
		self.assertIn("金额（USD）", page)
		self.assertIn("90.40", page)
		book = load_workbook(BytesIO(purchase_order_print._excel(data)))
		self.assertEqual((book.active["G10"].value, book.active["G11"].value, book.active["G13"].value),
			("金额（USD）", 90.4, 90.4))
		book.close()

	def test_inclusive_tax_rounding_is_visible_in_pdf_and_excel(self):
		from unicodedata import normalize

		from openpyxl import load_workbook
		from pypdf import PdfReader

		account = frappe.get_cached_value("Company", self.company, "default_expense_account")
		other = self.case.component()
		items = [dict(item_code=item, qty=1, rate=113.05, warehouse=self.wh, schedule_date=add_days(today(), 2))
			for item in (self.case.item, other.name)]
		po = self.po(self.case.item, 1, 113.05, items=items, taxes=[dict(
			charge_type="On Net Total", account_head=account, description="VAT", rate=13, category="Total",
			add_deduct_tax="Add", included_in_print_rate=1,
		)])
		data = purchase_order_print.get_purchase_order_print_data(po.name)
		self.assertEqual(([row[6] for row in data.rows[:2]], data.rounding, data.total),
			([113.05, 113.04], 0.01, 226.10))
		book = load_workbook(BytesIO(purchase_order_print._excel(data)))
		sheet = book.active
		self.assertEqual((sheet["F14"].value, sheet["G14"].value, sheet["F15"].value, sheet["G15"].value),
			("舍入调整", 0.01, "合计", 226.10))
		book.close()
		page = PdfReader(BytesIO(purchase_order_print._pdf(data))).pages[-1].extract_text()
		self.assertIn("舍入调整", "".join(normalize("NFKC", page).split()))
		self.assertIn("0.01", page)
		self.assertIn("226.10", page)

	def test_buyer_has_single_order_export_and_temporary_output_requires_grant(self):
		from werkzeug.test import EnvironBuilder

		from frappe.utils.response import build_response

		from client_akivision.utils import amount_guard, amount_protection, job_profiles
		from client_akivision.utils.test_rollout_workflow import setup_company

		po = self.po(self.case.item, 1, 18)
		other_company, warehouses = setup_company()
		other_order = self.po(self.case.item, 1, 18, company=other_company.name, items=[dict(
			item_code=self.case.item, qty=1, rate=18, warehouse=warehouses["Available"], schedule_date=add_days(today(), 2),
		)])
		user = frappe.get_doc(dict(doctype="User", email=f"po-buyer-{frappe.generate_hash(length=8)}@example.test",
			first_name="Purchase Output QA", send_welcome_email=0, role_profiles=[{"role_profile": job_profiles.BUY}])).insert()
		frappe.get_doc(dict(doctype="User Permission", user=user.name, allow="Company", for_value=self.company)).insert()
		frappe.set_user(user.name)
		try:
			self.assertFalse(frappe.permissions.can_export("Purchase Order"))
			self.assertTrue(purchase_order_print._can_export(po))
			purchase_order_print.download(po.name, "xlsx")
			self.assertTrue(frappe.response.filecontent.startswith(b"PK"))
			for kind, inline in (("pdf", 0), ("pdf", 1), ("xlsx", 0)):
				with self.assertRaises(frappe.PermissionError):
					purchase_order_print.download(other_order.name, kind, inline=inline)
			with patch.object(amount_protection, "enabled", return_value=True), patch.object(
				amount_protection, "grants", return_value={self.company: {"purchase"}},
			):
				with self.assertRaises(frappe.PermissionError):
					purchase_order_print.download(po.name, "xlsx")
				with self.assertRaises(frappe.PermissionError):
					purchase_order_print.download(po.name, "pdf", inline=1)
			with patch.object(amount_protection, "enabled", return_value=True), patch.object(
			amount_protection, "grants", return_value={self.company: {"purchase", "allow_output"}},
			):
				purchase_order_print.download(po.name, "xlsx")
				self.assertTrue(frappe.response.filecontent.startswith(b"PK"))
				request = EnvironBuilder(
					path="/api/method/client_akivision.utils.purchase_order_print.download", method="POST",
				).get_request()
				params = frappe._dict(name=po.name, kind="pdf", inline=1)
				with (
					patch.object(frappe.local, "request", request, create=True),
					patch.object(frappe.local, "form_dict", params, create=True),
					patch.dict(frappe.flags, {"aki_authorized_output": False}),
				):
					amount_guard.authorize()
					purchase_order_print.download(**params)
					result = build_response()
					amount_guard.after_request(result)
					self.assertEqual((result.status_code, result.mimetype), (200, "application/pdf"))
					self.assertTrue(result.data.startswith(b"%PDF-"))
					self.assertTrue(result.headers["Content-Disposition"].startswith("inline;"))
					self.assertEqual(result.headers["Cache-Control"], "private, no-store")
		finally:
			frappe.set_user("Administrator")
			frappe.local.response = frappe._dict()
