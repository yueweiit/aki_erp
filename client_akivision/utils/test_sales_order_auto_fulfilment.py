from contextlib import nullcontext
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.model.document import get_document_cache_key
from frappe.tests import IntegrationTestCase

from client_akivision.utils import automatic_delivery, supply_stock
from client_akivision.utils.sales_order_auto_fulfilment import (
	_get_pending_stock_qty,
	_notify_production_users,
	_run_non_blocking,
	create_draft_fulfilment_documents,
	work_order_coverage,
)


class TestSalesOrderAutoFulfilment(IntegrationTestCase):
	def test_pending_stock_qty_uses_conversion_factor(self):
		row = MagicMock(stock_qty=50, delivered_qty=3, conversion_factor=5)
		self.assertEqual(_get_pending_stock_qty(row), 35)

	def test_pending_stock_qty_never_becomes_negative(self):
		row = MagicMock(stock_qty=10, delivered_qty=12, conversion_factor=1)
		self.assertEqual(_get_pending_stock_qty(row), 0)

	def test_unassigned_legacy_work_only_blocks_the_ambiguous_product(self):
		order = SimpleNamespace(items=[
			frappe._dict(name="a1", item_code="A"), frappe._dict(name="a2", item_code="A"),
			frappe._dict(name="b", item_code="B")])
		issues = []
		rows = [frappe._dict(production_item="A", qty=3), frappe._dict(production_item="A", qty=1),
			frappe._dict(production_item="B", qty=2), frappe._dict(production_item="B", sales_order_item="b", qty=4),
			frappe._dict(production_item="A", sales_order_item="a1", qty=2)]
		covered, ambiguous = work_order_coverage(order, rows, issues)
		self.assertEqual(dict(covered), {"a1": 2, "b": 6})
		self.assertEqual(ambiguous, {"A"})
		self.assertEqual(len(issues), 1)

	def test_pending_priority_order_with_stale_snapshot_retries_before_planning(self):
		snapshot = frappe._dict(company="Company A", docstatus=0, modified="2026-12-29 08:00:00")
		order = frappe._dict(name="SO-TEST", company="Company A", docstatus=1, modified="2026-12-29 08:00:10",
			status="To Deliver and Bill", custom_aki_plan_supply=1, check_permission=MagicMock())
		with (
			patch.object(frappe.db, "get_value", return_value=snapshot),
			patch.object(frappe, "get_cached_doc"),
			patch.object(frappe, "get_doc", return_value=order) as current,
			patch.object(frappe, "get_meta"),
			patch.object(automatic_delivery, "enabled", return_value=True),
			patch.object(automatic_delivery, "service_user", return_value=nullcontext()),
			patch.object(automatic_delivery.supply_setup, "enabled", return_value=True),
			patch.object(automatic_delivery.supply_stock, "lock_company") as lock_company,
			patch.object(automatic_delivery, "process_earlier_lines") as plan,
		):
			with self.assertRaises(automatic_delivery.SalesSourceSnapshotChanged):
				automatic_delivery._process(order.name)
		lock_company.assert_called_once_with(order.company)
		current.assert_called_once_with("Sales Order", order.name, for_update=True)
		order.check_permission.assert_called_once_with("read")
		plan.assert_not_called()

	def test_delivery_retries_when_reserved_quantity_changes_without_an_order_edit(self):
		item = frappe._dict(name="line-a", modified="2026-12-29 08:00:00", stock_reserved_qty=2)
		order = SimpleNamespace(name="SO-TEST", items=[item])
		stale = frappe._dict(item, stock_reserved_qty=0)
		with patch.object(frappe, "get_all", return_value=[stale]):
			with self.assertRaises(automatic_delivery.SalesSourceSnapshotChanged):
				automatic_delivery._check_delivery_item_snapshot(order)

	def test_delivery_matches_decimal_stock_quantities_loaded_by_the_order(self):
		item = frappe._dict(name="line-a", item_code="ITEM", qty=0.1, stock_qty=0.3, conversion_factor=3)
		order = SimpleNamespace(name="SO-TEST", items=[item])
		stored = frappe._dict(item, qty=Decimal("0.1"), stock_qty=Decimal("0.3"))
		with patch.object(frappe, "get_all", return_value=[stored]):
			automatic_delivery._check_delivery_item_snapshot(order)

	def test_delivery_retries_when_a_reservation_moves_at_the_same_quantity(self):
		order = frappe._dict(name="SO-TEST")
		current = frappe._dict(name="SRE-TEST", voucher_detail_no="line-a", warehouse="Warehouse B", qty=2)
		stale = frappe._dict(current, warehouse="Warehouse A")
		with patch.object(frappe.db, "sql", side_effect=[[current], [stale]]) as read:
			with self.assertRaises(automatic_delivery.SalesSourceSnapshotChanged):
				automatic_delivery.reservations_by_row(order, verify_snapshot=True)
		self.assertTrue(read.call_args_list[0].args[0].endswith("FOR UPDATE"))
		self.assertFalse(read.call_args_list[1].args[0].endswith("FOR UPDATE"))

	def test_supply_plan_skips_legacy_quantity_query_for_unique_products(self):
		order = SimpleNamespace(name="SO-TEST", custom_aki_plan_supply=1, items=[
			frappe._dict(name="line-a", item_code="A"), frappe._dict(name="line-b", item_code="B"),
		])
		order.get = vars(order).get
		with patch.object(frappe.db, "sql") as query:
			self.assertEqual(automatic_delivery._delivery_work_coverage(order, []), ({}, set()))
			query.assert_not_called()

	def test_supply_plan_checks_unassigned_held_work_on_duplicate_product_lines(self):
		order = SimpleNamespace(name="SO-TEST", custom_aki_plan_supply=1, items=[
			frappe._dict(name="line-a", item_code="A"), frappe._dict(name="line-b", item_code="A"),
		])
		order.get = vars(order).get
		issues = []
		with patch.object(frappe.db, "sql", side_effect=[[], [frappe._dict(production_item="A", qty=1)]]) as sql:
			covered, ambiguous = automatic_delivery._delivery_work_coverage(order, issues)
		self.assertFalse(covered)
		self.assertEqual(ambiguous, {"A"})
		self.assertEqual(len(issues), 1)
		self.assertEqual(sql.call_count, 2)

	def test_component_attributes_batch_retains_historical_item_links(self):
		normal = frappe._dict(name="B", is_stock_item=0, stock_uom="Each")
		history = frappe._dict(is_stock_item=1, stock_uom="Box")
		with (
			patch.dict(frappe.db.value_cache),
			patch.object(frappe, "get_all", return_value=[normal]) as batch,
			patch.object(frappe, "get_cached_value", return_value=history) as fallback,
		):
			frappe.db.value_cache.pop("Item", None)
			self.assertEqual(supply_stock.component_items(["b-old", "B", "B"]), {"B": normal, "b-old": history})
		batch.assert_called_once_with("Item", filters={"name": ["in", ["B", "b-old"]]},
			fields=["name", "is_stock_item", "stock_uom"])
		fallback.assert_called_once_with("Item", "b-old", ["is_stock_item", "stock_uom"], as_dict=True)

	def test_component_attributes_batch_only_cache_misses_and_follow_item_invalidation(self):
		warm, first, second = "QA-WARM-COMPONENT", "QA-COMPONENT-A", "QA-COMPONENT-B"
		warm_key = frappe.cache.make_key(get_document_cache_key("Item", warm))
		warm_item = frappe._dict(is_stock_item=1, stock_uom="Each")
		first_item = frappe._dict(name=first, is_stock_item=1, stock_uom="Box")
		second_item = frappe._dict(name=second, is_stock_item=0, stock_uom="Each")
		changed = frappe._dict(first_item, stock_uom="Pair")
		query = MagicMock(side_effect=[[first_item, second_item], [changed, second_item]])
		native_get_all = frappe.get_all

		def get_all(doctype, *args, **kwargs):
			if doctype == "Item":
				return query(doctype, *args, **kwargs)
			return native_get_all(doctype, *args, **kwargs)

		with (
			patch.dict(frappe.local.cache, {warm_key: warm_item}),
			patch.dict(frappe.db.value_cache),
			patch.object(frappe, "get_all", side_effect=get_all),
			patch.object(frappe, "get_cached_value") as fallback,
		):
			frappe.db.value_cache.pop("Item", None)
			expected = {warm: warm_item, first: first_item, second: second_item}
			self.assertEqual(supply_stock.component_items([warm, first, second]), expected)
			self.assertIsNone(frappe.db.get_value("Item", "QA-COMPONENT-MISSING", "stock_uom", cache=True))
			self.assertEqual(supply_stock.component_items([second, first, warm]), expected)
			query.assert_called_once_with(
				"Item", filters={"name": ["in", [first, second]]}, fields=["name", "is_stock_item", "stock_uom"],
			)
			frappe.clear_document_cache("Item", first)
			self.assertEqual(supply_stock.component_items([warm, first, second])[first], changed)
			self.assertEqual(query.call_count, 2)
			fallback.assert_not_called()

	def test_secondary_notification_failure_does_not_escape(self):
		callback = MagicMock(side_effect=RuntimeError("notification unavailable"))
		with (
			patch("client_akivision.utils.sales_order_auto_fulfilment.frappe.db.savepoint"),
			patch("client_akivision.utils.sales_order_auto_fulfilment.frappe.db.rollback") as rollback,
			patch("client_akivision.utils.sales_order_auto_fulfilment.frappe.log_error") as log_error,
		):
			result = _run_non_blocking("notification_test", "通知失败", callback)

		self.assertIsNone(result)
		rollback.assert_called_once_with(save_point="notification_test")
		log_error.assert_called_once()

	@patch("client_akivision.utils.sales_order_auto_fulfilment._get_production_users", return_value=[])
	def test_notification_is_skipped_without_production_users(self, _users):
		with patch(
			"frappe.desk.doctype.notification_log.notification_log.make_notification_logs"
		) as make_logs:
			_notify_production_users(frappe._dict(name="SAL-ORD-TEST"), ["WO-TEST-1"])
			make_logs.assert_not_called()

	@patch(
		"client_akivision.utils.sales_order_auto_fulfilment._get_production_users",
		return_value=["production@example.com"],
	)
	def test_multiple_work_orders_generate_one_merged_notification(self, _users):
		with patch(
			"frappe.desk.doctype.notification_log.notification_log.make_notification_logs"
		) as make_logs:
			_notify_production_users(frappe._dict(name="SAL-ORD-TEST"), ["WO-TEST-1", "WO-TEST-2"])

		make_logs.assert_called_once()
		doc, users = make_logs.call_args.args
		self.assertEqual(users, ["production@example.com"])
		self.assertEqual(doc.document_type, "Sales Order")
		self.assertEqual(doc.document_name, "SAL-ORD-TEST")
		self.assertIn("WO-TEST-1", doc.email_content)
		self.assertIn("WO-TEST-2", doc.email_content)

	@patch("client_akivision.utils.sales_order_auto_fulfilment._add_result_comment")
	@patch("client_akivision.utils.sales_order_auto_fulfilment._notify_production_users")
	@patch("client_akivision.utils.sales_order_auto_fulfilment._get_valid_bom", return_value="BOM-TEST")
	@patch("client_akivision.utils.sales_order_auto_fulfilment._is_production_candidate", return_value=True)
	@patch("client_akivision.utils.sales_order_auto_fulfilment._get_existing_work_order_qty", return_value=({}, set()))
	@patch("client_akivision.utils.sales_order_auto_fulfilment._get_existing_delivery_note_qty", return_value={})
	@patch("client_akivision.utils.sales_order_auto_fulfilment._has_open_delivery_note", return_value=False)
	def test_partial_stock_creates_delivery_note_and_shortage_work_order(
		self,
		_has_delivery,
		_delivery_qty,
		_work_qty,
		_candidate,
		_bom,
		notify,
		_comment,
	):
		item = frappe._dict(
			name="SO-ITEM-1",
			idx=1,
			item_code="FG-TEST",
			stock_qty=100,
			delivered_qty=0,
			conversion_factor=1,
			stock_reserved_qty=0,
		)
		sales_order = frappe.get_doc(dict(
			doctype="Sales Order", name="SAL-ORD-TEST",
			docstatus=1,
			status="To Deliver and Bill",
			company="Test Company",
			items=[item],
		))
		item = sales_order.items[0]
		delivery_note = SimpleNamespace(name="DN-TEST", items=[frappe._dict(so_detail=item.name, stock_qty=60)])
		work_order = frappe._dict(name="WO-TEST")

		with (
			patch("client_akivision.utils.sales_order_auto_fulfilment.frappe.db.sql"),
			patch("frappe.db.get_value", return_value=sales_order.company),
			patch("client_akivision.utils.sales_warehouse.uses_warehouse_workflow", return_value=False),
			patch("client_akivision.utils.automatic_delivery.enabled", return_value=False),
			patch("client_akivision.utils.sales_order_auto_fulfilment.frappe.get_doc", return_value=sales_order),
			patch("client_akivision.utils.sales_order_auto_fulfilment._create_draft_delivery_note", return_value=delivery_note),
			patch("client_akivision.utils.sales_order_auto_fulfilment._create_draft_work_order", return_value=work_order) as create_work_order,
		):
			result = create_draft_fulfilment_documents(sales_order.name)

		self.assertEqual(result["delivery_note"], delivery_note.name)
		self.assertEqual(result["work_orders"], [work_order.name])
		create_work_order.assert_called_once_with(sales_order, item, 40, "BOM-TEST")
		notify.assert_called_once_with(sales_order, [work_order.name])
