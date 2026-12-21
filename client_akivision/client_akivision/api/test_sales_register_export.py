from datetime import date
from decimal import Decimal
from io import BytesIO
from unittest import TestCase
from unittest.mock import patch

import frappe
from openpyxl import load_workbook

from client_akivision.client_akivision.api import sales_register_export as export
from client_akivision.utils import customer_reconciliation_pdf as reconciliation
from client_akivision.utils import desk_data_export, selected_document_export

ORDER = "Sales Order"
DELIVERY = "Delivery Note"


def record(name):
	return {
		"number": name,
		"source": "formal",
		"po_no": "00035",
		"amount": 200,
		"currency": "CNY",
		"items": [{"goods_name": "=1+2", "unit_price": 10}, {"goods_name": "Lens", "unit_price": 20}],
		"indicator": {"docstatus": 1, "per_delivered": 40},
	}


def page(rows):
	return {
		"history_unavailable": False,
		"rows": rows,
		"total": len(rows),
		"read_amounts": True,
		"read_prices": True,
		"read_sales_person": True,
	}


class TestSalesRegisterExport(TestCase):
	def setUp(self):
		self.permissions = self.enterContext(
			patch.object(export, "export_permission_filters", return_value=[])
		)
		self.query = self.enterContext(patch.object(export.unified_sales_orders, "_query_orders"))

	def test_all_pages_reuse_current_filters_and_ignore_native_list(self):
		rows = [record(str(i)) for i in range(21)]
		rows[-1]["source"] = "archive"
		args = {"source": "all", "keyword": "Lens", "sales_person": "an", "po_no": "003"}
		self.query.return_value = page(rows)
		result = export._register(ORDER, frappe.as_json(args), None, "view")
		self.query.assert_called_once_with(**args, export_filters=[])
		self.assertEqual(len(result["rows"]), 21)
		self.assertEqual(result["rows"][-1]["source"], "archive")

	def test_selected_rows_and_update_templates_must_be_system_documents(self):
		self.query.return_value = page([record("SO-1")])
		with patch.object(desk_data_export, "download_desk_export") as template:
			export.download_register(
				ORDER, {"source": "all"}, '["SO-1"]', purpose="update", fields={ORDER: ["name"]}
			)
		self.query.assert_called_once_with(source="formal", export_filters=[[ORDER, "name", "in", ["SO-1"]]])
		self.assertEqual(template.call_args.kwargs["scope"], "selected")
		self.assertEqual(template.call_args.kwargs["names"], ["SO-1"])
		self.assertEqual(template.call_args.kwargs["purpose"], "update")
		with self.assertRaises(frappe.ValidationError):
			export._register(ORDER, {"source": "all"}, ["SO-1", "unknown"], "view")

	def test_owner_export_excludes_archive_and_preserves_the_owner_filter(self):
		owner = [[DELIVERY, "owner", "in", ["user"]]]
		self.permissions.return_value = owner
		with patch.object(
			export.unified_delivery_notes, "_query_deliveries", return_value=page([record("DN")])
		) as query:
			export._register(DELIVERY, {"source": "all", "task_view": "waiting"}, None, "view")
		query.assert_called_once_with(
			source="all", task_view="waiting", export_filters=owner, system_only=True
		)

	def test_changed_count_or_archive_in_update_aborts_the_export(self):
		self.query.return_value = page([record("SO-1")])
		with self.assertRaises(frappe.ValidationError):
			export.download_register(ORDER, {"source": "all"}, expected_total=2)
		self.query.return_value = page([dict(record("OLD"), source="archive")])
		with self.assertRaises(frappe.ValidationError):
			export._register(ORDER, {}, None, "update")

	def test_explicit_selection_cannot_silently_drop_another_owners_record(self):
		self.permissions.return_value = [[ORDER, "owner", "in", ["user"]]]
		self.query.return_value = page([record("SO-1")])
		with self.assertRaises(frappe.PermissionError):
			export._register(ORDER, {}, ["SO-1", "SO-2"], "view")

	def test_limited_export_count_reuses_the_filtered_formal_query(self):
		filters, search = [["docstatus", "=", 1]], [["name", "like", "%SO%"]]
		with (
			patch.object(frappe.permissions, "can_export", return_value=True) as can_export,
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_list", return_value=[frappe._dict(total=3)]) as query,
		):
			count = export.unified_sales_orders._owner_export_total
			for doctype in (ORDER, DELIVERY):
				can_export.side_effect = None
				query.reset_mock()
				self.assertIsNone(count(doctype, filters, search, 8, None))
				can_export.side_effect = lambda dt, is_owner=False, **kwargs: is_owner
				self.assertIsNone(count(doctype, filters, search, 8, []))
				self.assertEqual(count(doctype, filters, search, 0, None), 0)
				query.assert_not_called()
				self.assertEqual(count(doctype, filters, search, 8, None), 3)
				self.assertEqual(query.call_args.kwargs["or_filters"], search)
				self.assertEqual(query.call_args.kwargs["filters"], [
					["docstatus", "=", 1], [doctype, "owner", "in", [frappe.session.user]],
				])
				self.assertEqual(len(filters), 1)

	def test_workbook_matches_overdue_status_and_marks_header_and_line_review(self):
		order = record("SO-1")
		order["status"] = "To Deliver and Bill"
		order["indicator"].update(advance_payment_status="", skip_delivery_note=0,
			per_billed=0, delivery_date="2026-11-30")
		order["display_status"] = export.unified_sales_orders._display_status(order, date(2026, 12, 1))
		archived = dict(record("OLD"), source="archive", review=True)
		delivery = dict(record("DN"), items=[{}, {"review": True}])
		with patch.object(export, "_", side_effect=lambda key, **kwargs: key):
			for doctype, rows in ((ORDER, [order, archived]), (DELIVERY, [delivery])):
				book = load_workbook(BytesIO(export._workbook(doctype, page(rows))), read_only=True)
				try:
					header, *lines = book.active.values
				finally:
					book.close()
				if doctype == ORDER:
					self.assertEqual(lines[0][header.index("Status")], "Overdue")
				self.assertIsNone(lines[0][header.index("Review Status")])
				self.assertEqual(lines[-1][header.index("Review Status")], "Archive needs review")

	def test_invalid_scopes_and_incomplete_exports_are_rejected(self):
		for filters, names in (
			({"start": 20}, None),
			({"export_filters": []}, None),
			({"keyword": []}, None),
			({"pending_only": "yes"}, None),
			({}, []),
			({"source": "archive"}, ["SO-1"]),
		):
			with self.assertRaises(frappe.ValidationError):
				export._register(ORDER, filters, names, "view")
		self.query.assert_not_called()
		for override in (
			{"history_unavailable": True},
			{"total": 2},
			{"total": export.MAX_DOCUMENTS + 1},
			{"rows": [{"items": [{}] * (export.MAX_ROWS + 1)}]},
		):
			self.query.return_value = {**page([record("SO-1")]), **override}
			with self.assertRaises(frappe.ValidationError):
				export._register(ORDER, {}, None, "view")

	def test_workbook_marks_history_keeps_leading_zeroes_and_counts_total_once(self):
		first = record("SO-1")
		second = dict(record("OLD-1"), source="archive")
		result = page([first, second])
		with patch.object(export, "_", side_effect=lambda key, **kwargs: key):
			book = load_workbook(BytesIO(export._workbook(ORDER, result)), read_only=True)
			try:
				header, *lines = list(book.active.values)
			finally:
				book.close()
		self.assertEqual([r[header.index("Order Total Amount")] for r in lines], [200, None, 200, None])
		self.assertEqual(lines[0][header.index("Customer PO No")], "00035")
		self.assertEqual(lines[0][header.index("Goods Name")], "=1+2")
		self.assertEqual(lines[2][header.index("Source")], "Archived sales records")
		self.assertEqual(lines[2][header.index("Original Order No")], "OLD-1")
		self.assertIsNone(lines[2][header.index("System Order No")])
		result.update(read_amounts=False, read_prices=False, read_sales_person=False)
		self.assertFalse(
			{"amount", "unit_price", "sales_person"} & dict(export._columns(False, result)).keys()
		)

	def test_hidden_amounts_and_invalid_document_groups_cannot_be_reconciled(self):
		allowed = export.unified_sales_orders.AMOUNT_FIELDS
		doc = frappe._dict(
			company="Company", customer="AC1", currency="CNY", docstatus=1, check_permission=lambda p: None
		)
		with (
			patch.object(frappe.model, "get_permitted_fields", return_value=allowed),
			patch.object(
				export.unified_sales_orders, "_readable_child_fields", return_value={"rate"}
			) as fields,
			patch.object(reconciliation, "read_doc") as read,
		):
			with self.assertRaises(frappe.PermissionError):
				reconciliation.reconciliation_documents(ORDER, ["SO-1"])
			read.assert_not_called()
			fields.return_value = {"rate", "amount"}
			for change in (
				{"docstatus": 0},
				{"docstatus": 2},
				{"customer": "AC2"},
				{"company": "Other"},
				{"currency": "USD"},
			):
				read.side_effect = [doc, frappe._dict({**doc, **change})]
				with self.assertRaises(frappe.ValidationError):
					reconciliation.reconciliation_documents(ORDER, ["SO-1", "SO-2"])


class TestRegisterReconciliation(TestCase):
	def setUp(self):
		line = frappe._dict(item_code="LENS", item_name="Lens", uom="Box", stock_uom="Pcs",
			qty=2, rate=100, amount=200)
		self.doc = frappe._dict(name="DN-1", posting_date="2026-11-01", transaction_date="2026-10-01",
			company="Test", customer="AC1", currency="CNY", docstatus=1, items=[line], grand_total=226)
		self.documents = self.enterContext(
			patch.object(reconciliation, "reconciliation_documents", return_value=[self.doc])
		)

	def test_pdf_and_preview_use_grand_total_and_transaction_unit_for_each_document(self):
		discounted = frappe._dict({**self.doc, "name": "DN-2", "grand_total": 188.80})
		self.documents.return_value = [self.doc, discounted]
		with patch.object(frappe.db, "get_value", return_value=None):
			for doctype in (ORDER, DELIVERY):
				data = reconciliation._build(doctype, ["DN-1", "DN-2"])
				preview = reconciliation.preview_customer_reconciliation(doctype, ["DN-1", "DN-2"])
				self.assertEqual(preview["total"], Decimal("414.80"))
				self.assertEqual(data["total"], sum(line["amount"] for line in data["rows"]))
				self.assertEqual([line["amount"] for line in data["rows"]], [200, 26, 200, Decimal("-11.2")])
				self.assertEqual([line["uom"] for line in data["rows"]], ["Box", "", "Box", ""])
				self.assertEqual([line["qty"] for line in data["rows"]], [2, "", 2, ""])
				self.assertEqual(data["rows"][-1]["document_no"], "DN-2")
		html = frappe.render_template("templates/customer_reconciliation_pdf.html", data)
		self.assertIn(frappe._(DELIVERY), html)
		self.assertIn("Box", html)
		self.assertIn(data["rate_label"], html)
		self.assertIn(data["rows"][1]["item_name"], html)

	def test_delivery_spreadsheet_uses_the_same_numeric_amounts_and_transaction_units(self):
		with patch.object(selected_document_export, "provide_binary_file") as send:
			selected_document_export.download_reconciliation_export(DELIVERY, ["DN-1"])
		self.documents.assert_called_once_with(DELIVERY, ["DN-1"], spreadsheet=True)
		book = load_workbook(BytesIO(send.call_args.args[2]), read_only=True)
		try:
			header, goods, charges = book.active.values
		finally:
			book.close()
		self.assertEqual(header[5], frappe._("Transaction UOM"))
		self.assertEqual(goods[5:9], ("Box", 100, 2, 200))
		self.assertEqual(charges[5:9], (None, None, None, 26))

	def test_tax_included_and_return_amounts_and_incomplete_documents(self):
		self.doc.grand_total = 200
		self.assertEqual(len(list(reconciliation.reconciliation_lines(self.doc))), 1)
		self.doc["items"][0].update(qty=-2, amount=-200)
		self.doc.grand_total = -226
		self.assertEqual([r["amount"] for r in reconciliation.reconciliation_lines(self.doc)], [-200, -26])
		for missing in ({"grand_total": None}, {"items": []}, {"items": [frappe._dict(amount=None)]}):
			with self.assertRaises(frappe.ValidationError):
				list(reconciliation.reconciliation_lines(frappe._dict({**self.doc, **missing})))
