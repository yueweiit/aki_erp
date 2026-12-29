from datetime import date
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from openpyxl import Workbook

from client_akivision.client_akivision.api import sales_delivery_history as history
from client_akivision.client_akivision.api import sales_document_batch
from client_akivision.client_akivision.api import unified_delivery_notes as deliveries
from client_akivision.client_akivision.api import unified_sales_orders as orders


COMPANY = "Delivery Register Test"
DAY = date(2026, 8, 1)
DELIVERY_HEADERS = [
	"公司", "客户代码", "客户订单号", "原送货单号", "送货日期", "产品代码", "数量", "单位",
	"状态", "是否退货", "原销售订单号", "销售订单明细行ID", "货物名称",
]


def snapshot(doctype, headers, rows):
	workbook = Workbook()
	workbook.active.append(headers)
	for row in rows:
		workbook.active.append(row)
	with BytesIO() as stream:
		workbook.save(stream)
		book = history.archive._read_rows(
			stream.getvalue(), archive_doctype=doctype, limit=None, include_numbers=True,
		)
	return frappe._dict(book=book, state={"source_hash": doctype}, task=frappe._dict(name=doctype))


def archived_delivery_rows(rows):
	doc = snapshot("Delivery Note", DELIVERY_HEADERS, rows)
	with patch.object(history.history, "_can_use_archive", return_value=True):
		return list(history.archived_deliveries(doc, [COMPANY]))


def resolve_codes(lookups, *_args):
	return {lookup: (lookup.code, None) for lookup in lookups}


def source_delivery(number, qty, *, po="00010", status="", is_return=0, order_number="", line="", unit="个",
	customer="QA Buyer", company=COMPANY):
	return [company, customer, po, number, "2026-08-04", "PRODUCT-1", qty, unit, status, is_return,
		order_number, line, "Test lens"]


def candidate(number, row, *, ref="", po="00010", uom="个", company=COMPANY, customer="QA Buyer"):
	return frappe._dict(
		key=("archive", row), reference={"source": "archive", "number": number, "row": row},
		company=company, customer=customer, numbers=[number], po_no=po, date=DAY, review=False,
		lines=[frappe._dict(row=row, order_line=ref, item_code="PRODUCT-1", uom=uom, qty=10)],
	)


def order_workbook():
	return snapshot("Sales Order", [
		"公司", "客户代码", "客户订单号", "原订单编号", "订单日期", "产品代码", "数量", "单位", "货物名称",
	], [[COMPANY, "QA Buyer", "00010", "ORDER-001", "2026-08-01", "PRODUCT-1", 10, "个", "Test lens"]])


class TestUnifiedDeliveryNotes(TestCase):
	def test_archived_delivery_search_includes_visible_models_and_permitted_item_codes(self):
		line = frappe._dict(order_number="", po_no="PO-7", item_code="CODE-7", internal_model="LM-22",
			external_model="MODEL-09", goods_name="Optical lens")
		record = frappe._dict(customer="AC1", summary={}, lines=[line])
		for term in ("lm-2", "model-0", "Lens", "CODE-7"):
			self.assertTrue(deliveries._matches_keyword(record, term, item_fields={"item_code"}))
		for term in ("PO-7", "CODE-7"):
			self.assertFalse(deliveries._matches_keyword(record, term, read_po_no=False))

	def test_pending_dispatch_filters_ordinary_and_managed_documents(self):
		condition = deliveries._pending_dispatch(set(deliveries.DELIVERY_FIELDS))
		# Evaluate the actual query criterion on synthetic headers without writing stock documents.
		for state, returned, status, managed, dispatch, expected in (
			(0, 0, "Draft", 0, None, 1),
			(0, 0, None, 1, "Awaiting Stock", 1),
			(0, 0, "Draft", 1, "Blocked", 1),
			(1, 0, "Completed", 1, "Awaiting Dispatch", 1),
			(1, 0, "Completed", 1, "Dispatched", 0),
			(0, 0, "Draft", 1, "Dispatched", 0),
			(1, 0, "To Bill", 0, None, 0),
			(1, 0, "Closed", 1, "Awaiting Dispatch", 0),
			(0, 1, "Draft", 0, None, 0),
			(2, 0, "Cancelled", 1, "Blocked", 0),
		):
			with self.subTest(state=state, status=status, dispatch=dispatch):
				count = frappe.db.sql(
					"select count(*) from (select %s as docstatus, %s as is_return, %s as status, "
					"%s as custom_auto_fulfilment, %s as custom_aki_dispatch_status) records where "
					+ condition.get_sql(quote_char="`" if frappe.db.db_type == "mariadb" else '"'),
					(state, returned, status, managed, dispatch),
				)[0][0]
				self.assertEqual(count, expected)

	def test_dispatch_and_task_scope_are_applied_before_delivery_pagination(self):
		condition = ["name", "=", "DN-1"]
		with (
			patch.object(deliveries, "_check_delivery_read"),
			patch.object(deliveries, "get_permitted_fields", return_value=deliveries.DELIVERY_FIELDS),
			patch.object(orders, "_readable_child_fields", return_value=set()),
			patch.object(deliveries, "_available_archive") as archive,
			patch.object(deliveries.fulfilment_tasks, "sales_step_filter", return_value=("dispatch", COMPANY, condition)),
			patch.object(frappe.permissions, "can_export", return_value=True),
			patch.object(frappe, "get_list", side_effect=[[frappe._dict(total=21)], [frappe._dict(name="DN-1")]]) as query,
		):
			page = deliveries.get_deliveries(source="all", task_view="actionable", dispatch_status="Awaiting Dispatch", start=20)
		archive.assert_not_called()
		self.assertEqual(page["rows"][0]["task_stage"], "dispatch")
		self.assertEqual(page["task_company"], COMPANY)
		delivery_reads = [call for call in query.call_args_list if call.args and call.args[0] == deliveries.DOCTYPE]
		self.assertEqual(len(delivery_reads), 2)
		for call in delivery_reads:
			self.assertIn(condition, call.kwargs["filters"])
			self.assertIn([deliveries.DISPATCH_FIELD, "=", "Awaiting Dispatch"], call.kwargs["filters"])

	def test_restricted_delivery_po_cannot_filter_or_read_linked_order_numbers(self):
		with (
			patch.object(deliveries, "_check_delivery_read"),
			patch.object(deliveries, "get_permitted_fields", return_value={"name"}),
			patch.object(orders, "_readable_child_fields", return_value=set()),
			patch.object(deliveries, "_available_archive") as archive,
			patch.object(frappe, "get_list", return_value=[frappe._dict(total=0)]) as query,
		):
			page = deliveries.get_deliveries(source="all", po_no="HIDDEN-PO")
		self.assertFalse(page["read_po_no"])
		self.assertIn(["name", "=", ""], query.call_args.kwargs["filters"])
		archive.assert_not_called()

	def test_invalid_source_is_rejected_on_both_registers(self):
		with patch.object(frappe, "has_permission", return_value=True):
			for fetch in (deliveries.get_deliveries, orders.get_orders):
				with self.assertRaises(frappe.ValidationError):
					fetch(source="invalid")

	def test_formal_order_progress_requires_access_to_the_specific_order(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(deliveries, "_formal_orders", return_value={}),
		):
			with self.assertRaises(frappe.PermissionError):
				deliveries.get_order_delivery_progress(sales_order="OTHER-COMPANY-SO")

	def test_formal_return_uses_its_own_display_number(self):
		returned = frappe._dict(name="MAT-DN-RET-0001", is_return=1, custom_excel_delivery_no="AKI20261217001")
		result, = deliveries._formal_deliveries([returned], set(), {})
		self.assertEqual(result["display_number"], returned.name)
		self.assertEqual(result["original_number"], returned.custom_excel_delivery_no)

	def test_archive_deliveries_count_split_shipments_and_returns(self):
		records = archived_delivery_rows([
			source_delivery("SHIP-01", 3), source_delivery("SHIP-02", 4),
			source_delivery("RETURN-01", 1, is_return=1), source_delivery("CANCELED", 5, status="已取消"),
			source_delivery("DRAFT", 6, status="草稿"),
		])
		result = history.match_deliveries(records, [candidate("ORDER-001", 2)])
		item = result[("archive", 2, 2)]
		self.assertEqual(item.qty, 6)
		self.assertFalse(item.review)
		self.assertEqual([note["qty"] for note in item.deliveries], [3, 4, -1])
		self.assertEqual(records[1].lines[0].order["number"], "ORDER-001")

	def test_return_agrees_with_original_delivery_and_cannot_deduct_from_another_order(self):
		doc = snapshot("Delivery Note", [*DELIVERY_HEADERS, "退回原送货单号"], [
			source_delivery("SHIP-A", 3, po="00010") + [None],
			source_delivery("SHIP-B", 4, po="00011") + [None],
			source_delivery("RETURN-A", 1, po="", is_return=1) + ["SHIP-A"],
			source_delivery("WRONG-PO", 1, po="00011", is_return=1) + ["SHIP-A"],
			source_delivery("EXCESS-RETURN", 3, po="00010", is_return=1) + ["SHIP-A"],
		])
		with patch.object(history.history, "_can_use_archive", return_value=True):
			records = list(history.archived_deliveries(doc, [COMPANY]))
		progress = history.match_deliveries(records, [candidate("ORDER-A", 2), candidate("ORDER-B", 3, po="00011")])
		self.assertEqual(progress[("archive", 2, 2)].qty, 2)
		self.assertEqual(progress[("archive", 3, 3)].qty, 4)
		self.assertEqual(records[2].lines[0].order["number"], "ORDER-A")
		self.assertTrue(records[3].lines[0].review)
		self.assertTrue(records[4].lines[0].review)
		self.assertNotIn("order", records[3].lines[0])
		self.assertNotIn("order", records[4].lines[0])

	def test_history_resolves_model_aliases_and_rejects_code_model_conflicts(self):
		doc = snapshot("Delivery Note", [*DELIVERY_HEADERS, "内部机种"], [
			source_delivery("ALIAS", 3) + [None],
			source_delivery("CONFLICT", 1) + ["MODEL-B"],
		])
		with patch.object(history.history, "_can_use_archive", return_value=True):
			records = list(history.archived_deliveries(doc, [COMPANY]))
		records[0].lines[0].item_code = "MODEL-A"
		items = {
			code: frappe._dict(name=code, disabled=0, item_group="成品") for code in ("PRODUCT-1", "PRODUCT-2")
		}
		index = {"custom_internal_model": {"MODEL-A": items["PRODUCT-1"], "MODEL-B": items["PRODUCT-2"]}, "name": items}

		def catalog(values, fieldname, **kwargs):
			return {value: [index[fieldname][value]] for value in values if value in index.get(fieldname, {})}

		with (
			patch.object(sales_document_batch.api, "_find_sales_import_items", side_effect=catalog),
			patch.object(frappe, "get_meta", return_value=frappe._dict(has_field=lambda field: field == "custom_internal_model")),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_list", return_value=list(items)),
			patch.object(deliveries.sales_archive_items, "readable_master_fields", return_value={"custom_internal_model"}),
			patch.object(orders, "_readable_child_fields", return_value={"item_code", "custom_internal_model"}),
		):
			deliveries._resolve_delivery_items([record.lines[0] for record in records])
		progress = history.match_deliveries(records, [candidate("ORDER-001", 2)])
		self.assertEqual(records[0].lines[0].item_code, "PRODUCT-1")
		self.assertEqual(progress[("archive", 2, 2)].qty, 3)
		self.assertTrue(records[1].lines[0].review)
		self.assertNotIn("order", records[1].lines[0])

	def test_split_orders_require_unique_line_or_original_reference(self):
		records = archived_delivery_rows([
			source_delivery("AMBIGUOUS", 4), source_delivery("EXPLICIT", 3, order_number="ORDER-002", line="LINE-2"),
			source_delivery("DIFFERENT-PO", 1, po="10"), source_delivery("MISMATCHED-UNIT", 5, unit="箱"),
		])
		result = history.match_deliveries(records, [
			candidate("ORDER-001", 2, ref="LINE-1"),
			candidate("ORDER-002", 3, ref="LINE-2"),
			candidate("OTHER COMPANY", 4, company="Other Company"),
			candidate("OTHER CUSTOMER", 5, customer="Other Customer"),
		])
		self.assertTrue(records[0].lines[0].review)
		self.assertEqual(result[("archive", 3, 3)].qty, 3)
		self.assertTrue(result[("archive", 3, 3)].review)
		self.assertNotIn("order", records[2].lines[0])
		self.assertNotIn("order", records[3].lines[0])
		self.assertNotIn(("archive", 4, 4), result)
		self.assertNotIn(("archive", 5, 5), result)

	def test_distinct_customer_number_symbols_keep_delivery_progress_separate(self):
		records = archived_delivery_rows([
			source_delivery("SHIP-A", 3, po="po-Ⅱ-001"),
			source_delivery("SHIP-B", 4, po="po-II-001"),
		])
		progress = history.match_deliveries(records, [
			candidate("ORDER-A", 2, po="PO-Ⅱ-001"), candidate("ORDER-B", 3, po="PO-II-001"),
		])
		self.assertEqual(progress[("archive", 2, 2)].qty, 3)
		self.assertEqual(progress[("archive", 3, 3)].qty, 4)

	def test_archived_delivery_continuation_keeps_its_document_po(self):
		records = archived_delivery_rows([
			source_delivery("SHIP-MULTI", 3),
			[None] * 5 + ["PRODUCT-2", 4, "个", None, None, None, None, "Second lens"],
		])
		record, = records
		self.assertEqual(record.origins, (2, 3))
		self.assertEqual([line.po_no for line in record.lines], ["00010", "00010"])
		self.assertEqual(record.summary["original_number"], "SHIP-MULTI")

	def test_same_item_on_two_lines_without_a_reference_is_pending(self):
		note, = archived_delivery_rows([source_delivery("SHIP", 3)])
		order = candidate("ORDER-001", 2)
		order.lines.append(frappe._dict(order.lines[0], row=3, order_line="LINE-2"))
		progress = history.match_deliveries([note], [order])
		self.assertIsNone(progress[("archive", 2, 2)].qty)
		self.assertTrue(progress[("archive", 2, 3)].review)
		self.assertNotIn("order", note.lines[0])

	def test_finalized_archive_delivery_is_counted_once_and_partial_trace_is_pending(self):
		all_rows = [
			source_delivery("ALREADY-IMPORTED", 3),
			source_delivery("PARTIAL-IMPORT", 2),
			[None] * 5 + ["PRODUCT-2", 4, "个", None, None, None, None, "Second lens"],
		]
		doc = snapshot("Delivery Note", DELIVERY_HEADERS, all_rows)
		confirmed = frappe._dict(name="DN-1", company=COMPANY, customer="QA Buyer", docstatus=2)
		with (
			patch.object(history.history, "_can_use_archive", return_value=True),
			patch.object(history, "completed_documents", return_value={(2,): "DN-1", (3,): "DN-1"}),
			patch.object(frappe, "get_all", side_effect=lambda doctype, **kwargs: [COMPANY] if doctype == "Company" else []),
			patch.object(frappe, "get_list", side_effect=[[confirmed], []]),
			patch.object(history, "get_permitted_fields", return_value=["company", "customer", "docstatus", "name"]),
		):
			pending, traced = deliveries._archived_delivery_results(doc)
		remaining, = pending
		self.assertEqual(traced["DN-1"].summary["original_number"], "ALREADY-IMPORTED")
		self.assertEqual(remaining.summary["original_number"], "PARTIAL-IMPORT")
		self.assertTrue(remaining.summary["review"])
		progress = history.match_deliveries([remaining], [candidate("ORDER-001", 2)])
		self.assertIsNone(progress[("archive", 2, 2)].qty)

	def test_order_archive_progress_uses_same_historical_matches_as_delivery_list(self):
		doc = order_workbook()
		note, = archived_delivery_rows([source_delivery("SHIP", 3)])
		formal = candidate("FORMAL-OTHER-PRODUCT", "OTHER-LINE")
		formal.key = ("formal", "FORMAL-OTHER-PRODUCT")
		formal.lines[0].item_code = "PRODUCT-2"
		formal_header = frappe._dict(company=COMPANY, customer="QA Buyer", po_no="00010")
		with (
			patch.object(frappe, "get_all", return_value=[frappe._dict(name=COMPANY)]),
			patch.object(frappe, "get_list", return_value=[formal_header]),
			patch.object(orders, "_readable_customers", return_value={}),
			patch.object(deliveries.history, "_can_use_archive", return_value=True),
			patch.object(deliveries, "get_permitted_fields", return_value=list(deliveries.ORDER_LINK_FIELDS)),
			patch.object(orders, "_readable_child_fields", return_value=deliveries.ORDER_LINE_FIELDS),
			patch.object(orders, "completed_documents", return_value={}),
			patch.object(history, "completed_documents", return_value={}),
			patch.object(deliveries, "_formal_order_candidates", return_value={"FORMAL-OTHER-PRODUCT": formal}),
			patch.object(deliveries.sales_archive_items, "resolve_items", side_effect=resolve_codes),
		):
			record, = deliveries._archive_orders_for_matching(doc)
			orders._link_archive_orders([record], doc.task, deliveries.ORDER_LINK_FIELDS, [], [])
			self.assertTrue(record.summary["review"])
			result = deliveries._history_matches([record], doc.task, [note])
		item = deliveries._archived_progress_item(record, record.item_lines[0], result, with_deliveries=True)
		self.assertEqual((item["qty"], item["matched_qty"], item["uom"], item["review"]), (10, 3, "个", False))
		self.assertEqual(item["deliveries"][0]["reference"]["number"], "SHIP")
		self.assertEqual(note.lines[0].order["row"], record.origins[0])

	def test_traced_posted_lines_preserve_review_links_without_double_counting_native_progress(self):
		doc = order_workbook()
		migrated, = archived_delivery_rows([source_delivery("MIGRATED", 3)])
		migrated.posted = frappe._dict(name="DN-IMPORTED", docstatus=1, is_return=0)
		item = frappe._dict(parent="DN-IMPORTED", name="DN-ITEM", item_code="PRODUCT-1", qty=4, uom="个",
			against_sales_order=None, so_detail=None)
		formal = candidate("FORMAL-SO", "FORMAL-ROW", ref="FORMAL-ROW")
		formal.key = ("formal", "FORMAL-SO")
		formal.reference = {"source": "formal", "number": "FORMAL-SO"}
		with (
			patch.object(frappe, "get_all", return_value=[frappe._dict(name=COMPANY)]),
			patch.object(orders, "_readable_customers", return_value={}),
			patch.object(deliveries, "_available_archive", return_value=(object(), None, False)),
			patch.object(deliveries, "_archived_delivery_results", return_value=([], {"DN-IMPORTED": migrated})),
			patch.object(deliveries, "get_permitted_fields", return_value=deliveries.ORDER_LINK_FIELDS),
			patch.object(orders, "_readable_child_fields",
				side_effect=lambda doctype, *args: deliveries.POSTED_ITEM_FIELDS if doctype == "Delivery Note Item"
				else deliveries.ORDER_LINE_FIELDS),
			patch.object(deliveries, "_formal_order_candidates", return_value={}),
			patch.object(deliveries, "_delivery_items", return_value=[item]),
			patch.object(deliveries.sales_archive_items, "resolve_items", side_effect=resolve_codes),
			patch.object(history, "completed_documents", return_value={}),
		):
			record, = deliveries._archive_orders_for_matching(doc)
			progress = deliveries._history_progress([record], doc.task)
			entry = deliveries._archived_progress_item(record, record.item_lines[0], progress, with_deliveries=True)
			self.assertEqual(entry["matched_qty"], 4)
			self.assertFalse(entry["review"])
			self.assertEqual(entry["deliveries"][0]["reference"], {"source": "formal", "number": "DN-IMPORTED"})

			item.update(against_sales_order="FORMAL-SO", so_detail="FORMAL-ROW")
			with patch.object(deliveries, "_formal_order_candidates", return_value={"FORMAL-SO": formal}):
				progress = deliveries._history_progress([], None)
			self.assertEqual(migrated.lines[0].order, formal.reference)
			self.assertNotIn(("formal", "FORMAL-SO", "FORMAL-ROW"), progress)

	def test_explicit_native_order_reference_does_not_require_a_sales_order_archive(self):
		specified, po_only = archived_delivery_rows([
			source_delivery("EXPLICIT", 3, order_number="FORMAL-SO", line="FORMAL-ROW"),
			source_delivery("PO-ONLY", 4),
		])
		formal = candidate("FORMAL-SO", "FORMAL-ROW", ref="FORMAL-ROW")
		formal.key = ("formal", "FORMAL-SO")
		formal.reference = {"source": "formal", "number": "FORMAL-SO"}
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(deliveries, "get_permitted_fields", return_value=deliveries.ORDER_LINK_FIELDS),
			patch.object(orders, "_readable_child_fields", return_value=deliveries.ORDER_LINE_FIELDS),
			patch.object(deliveries, "_available_archive", side_effect=[(object(), None, False), (None, None, False)]),
			patch.object(deliveries, "_archived_delivery_results", return_value=([specified, po_only], {})),
			patch.object(deliveries, "_formal_order_candidates", return_value={"FORMAL-SO": formal}),
			patch.object(deliveries.sales_archive_items, "resolve_items", side_effect=resolve_codes),
		):
			result = deliveries.get_deliveries(source="archive")
		by_number = {row["original_number"]: row["items"][0] for row in result["rows"]}
		self.assertEqual(by_number["EXPLICIT"]["order"], formal.reference)
		self.assertTrue(by_number["PO-ONLY"]["review"])
		self.assertIsNone(by_number["PO-ONLY"]["order"])

	def test_invalid_archive_configuration_keeps_formal_deliveries_available(self):
		row = frappe._dict(name="DN-1")
		count = frappe._dict(total=1)
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe.permissions, "can_export", return_value=True),
			patch.object(deliveries, "get_permitted_fields", return_value={"name"}),
			patch.object(orders, "_readable_child_fields", return_value=set()),
			patch.object(frappe, "get_list", side_effect=[[count], [row], [count]]),
			patch.object(history.archive, "get_list_history_source", side_effect=frappe.ValidationError),
		):
			result = deliveries.get_deliveries(source="all")
		self.assertTrue(result["history_unavailable"])
		self.assertEqual(result["total"], 1)
		self.assertEqual(result["rows"][0]["number"], "DN-1")
		self.assertEqual(result["export_total"], 1)
		self.assertEqual(result["export_source"], "formal")

	def test_linked_order_archive_failure_keeps_formal_delivery_export(self):
		delivery, = archived_delivery_rows([source_delivery("DN-HISTORY", 2)])
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe.permissions, "can_export", return_value=True),
			patch.object(deliveries, "get_permitted_fields", return_value={"name"}),
			patch.object(orders, "_readable_child_fields", return_value=set()),
			patch.object(frappe, "get_list",
				side_effect=[[frappe._dict(total=1)], [frappe._dict(name="DN-1")], [frappe._dict(total=1)]]),
			patch.object(deliveries, "_available_archive", side_effect=[(object(), None, False), (None, None, True)]),
			patch.object(deliveries, "_archived_delivery_results", return_value=([delivery], {})),
		):
			result = deliveries.get_deliveries(source="all")
		self.assertTrue(result["history_unavailable"])
		self.assertEqual(result["total"], 2)
		self.assertEqual(result["export_total"], 1)
		self.assertEqual(result["export_source"], "formal")

	def test_combined_pages_preserve_original_delivery_reference_after_deduplication(self):
		traced, pending = archived_delivery_rows([
			source_delivery("ORIGINAL-DN", 3), source_delivery("ARCHIVE-ONLY", 2),
		])
		pending.summary["date"] = date(2026, 8, 5)
		formal = [
			frappe._dict(name=f"DN-{day}", posting_date=date(2026, 8, day), docstatus=1, status="To Bill")
			for day in (7, 6, 4, 1)
		]

		def read_deliveries(doctype, **kwargs):
			self.assertEqual(doctype, "Delivery Note")
			rows = formal
			if kwargs["or_filters"]:
				self.assertIn("name IN ('DN-4')", kwargs["or_filters"][0].get_sql())
				rows = [row for row in rows if row.name == "DN-4"]
			if isinstance(kwargs["fields"][0], dict):
				return [frappe._dict(total=len(rows))]
			return rows[kwargs["start"]:kwargs["start"] + kwargs["page_length"]]

		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_list", side_effect=read_deliveries),
			patch.object(deliveries, "get_permitted_fields", return_value=["name", "posting_date", "docstatus", "status"]),
			patch.object(orders, "_readable_child_fields", return_value=set()),
			patch.object(orders, "PAGE_SIZE", 2),
			patch.object(deliveries.archive, "get_list_history_source"),
			patch.object(deliveries, "_available_archive", side_effect=[(object(), None, False), (None, None, False)] * 3),
			patch.object(deliveries, "_archived_delivery_results", return_value=([pending], {"DN-4": traced})),
		):
			first = deliveries.get_deliveries(source="all")
			second = deliveries.get_deliveries(source="all", start=2)
			search = deliveries.get_deliveries(source="all", keyword="ORIGINAL-DN")
		self.assertEqual(first["total"], 5)
		self.assertEqual([row["number"] for row in first["rows"]], ["DN-7", "DN-6"])
		self.assertEqual([row["original_number"] for row in second["rows"]], ["ARCHIVE-ONLY", "ORIGINAL-DN"])
		result, = search["rows"]
		self.assertEqual(result["number"], "DN-4")
		self.assertEqual(result["history"], traced.summary["history"])

	def test_delivery_links_respect_parent_read_scope(self):
		items = [
			frappe._dict(parent="PERMITTED", so_detail="SOI-1", qty=3, uom="Nos"),
			frappe._dict(parent="OTHER", so_detail="SOI-1", qty=7, uom="Nos"),
		]
		permitted = frappe._dict(name="PERMITTED", status="To Bill", is_return=0, posting_date=DAY)
		with (
			patch.object(deliveries.frappe, "has_permission", return_value=True),
			patch.object(orders, "_readable_child_fields", return_value={"against_sales_order", "so_detail", "qty", "uom"}),
			patch.object(deliveries, "get_permitted_fields", return_value=["status", "is_return", "posting_date"]),
			patch.object(deliveries.frappe, "get_list", side_effect=[items, [permitted]]) as query,
		):
			result = deliveries._formal_delivery_evidence("SO-1", {"SOI-1"})
		self.assertEqual([note["reference"]["number"] for note in result["SOI-1"]], ["PERMITTED"])
		self.assertEqual(query.call_args.kwargs["filters"]["docstatus"], 1)

	def test_archived_delivery_detail_rejects_changed_workbook(self):
		with (
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(history.archive, "get_list_history_source", return_value={"archived": True}),
			patch.object(history, "read_archive", return_value=frappe._dict(state={"source_hash": "current"})),
		):
			with self.assertRaises(frappe.ValidationError):
				deliveries.get_archived_delivery(2, "previous")
