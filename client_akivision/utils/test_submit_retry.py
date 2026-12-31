import unittest
from unittest.mock import Mock, patch

import frappe
from frappe.utils import CallbackManager
from redis.exceptions import RedisError

from client_akivision.utils import submit_retry


class TestSubmitRetry(unittest.TestCase):
	def setUp(self):
		self.callbacks = CallbackManager()
		self.state = Mock(db=Mock(after_commit=self.callbacks, rollback=Mock(side_effect=self.callbacks.reset)),
			QueryDeadlockError=frappe.QueryDeadlockError)
		self.state.QueryTimeoutError = frappe.QueryTimeoutError
		self.state.db.get_single_value.return_value = 0
		self.state.local.message_log = ["Existing message"]
		self.state.local.cache = {}
		self.state.local.request_cache = {}
		self.state.local.aki_submit_retry_cleanup = None
		self.state.flags.currently_saving = []
		self.gate_client = Mock()
		self.gate_client.exists.return_value = 0
		self.gate_client.lock.return_value.redis = self.gate_client
		connection = patch.object(submit_retry, "short_redis_connection", return_value=self.gate_client)
		connection.start()
		self.addCleanup(connection.stop)

	def test_retry_clears_aborted_callbacks_and_reuses_original_payload(self):
		attempts, jobs = [], []

		def submit(doc):
			attempts.append(doc)
			self.callbacks.add(lambda: jobs.append(doc))
			if len(attempts) == 1:
				self.state.local.message_log.append("Aborted message")
				self.state.local.cache["discarded"] = True
				self.state.local.request_cache["discarded"] = True
				self.state.flags.currently_saving.append(("Purchase Order", "PO-1"))
				raise frappe.QueryDeadlockError()
			return "submitted"

		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			self.assertEqual(submit_retry._retry(submit, "original"), "submitted")
		self.callbacks.run()
		self.assertEqual(attempts, ["original", "original"])
		self.assertEqual(jobs, ["original"])
		self.assertEqual(self.state.local.message_log, ["Existing message"])
		self.assertEqual(self.state.local.cache, {})
		self.assertEqual(self.state.local.request_cache, {})
		self.assertEqual(self.state.flags.currently_saving, [])

	def test_failure_after_commit_is_not_retried(self):
		def submit():
			self.callbacks.run()
			raise frappe.QueryDeadlockError()

		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep") as delay:
			with self.assertRaises(frappe.QueryDeadlockError):
				submit_retry._retry(submit)
		delay.assert_not_called()

	def test_warehouse_confirmation_retries_on_a_stale_snapshot(self):
		from client_akivision.utils import sales_warehouse

		confirmation = {"confirmed": True, "already_confirmed": True}
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(sales_warehouse, "_confirm_delivery_warehouse",
				side_effect=[frappe.QueryDeadlockError(), confirmation]) as confirm,
		):
			self.assertEqual(sales_warehouse.confirm_delivery_warehouse("DN-1", "version-1"), confirmation)
		self.assertEqual([call.args for call in confirm.call_args_list], [("DN-1", "version-1")] * 2)
		self.state.db.rollback.assert_called_once()

	def test_first_warehouse_draft_keeps_order_scope_during_database_retries(self):
		from client_akivision.utils import sales_warehouse

		self.state.local.job = object()
		self.state.db.sql.return_value = [("JOB-1",)]
		draft = {"draft": "DN-1"}
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(sales_warehouse, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(sales_warehouse, "_prepare_first_draft", side_effect=[
				frappe.QueryDeadlockError(), frappe.QueryDeadlockError(), frappe.QueryTimeoutError(), draft,
			]) as prepare,
		):
			self.assertEqual(sales_warehouse.try_first_draft("SO-1", object(), "JOB-1"), draft)
		self.assertEqual(prepare.call_count, 4)
		self.assertEqual(self.state.db.sql.call_count, 4)

	def test_first_warehouse_draft_falls_back_after_continuous_database_conflicts(self):
		from client_akivision.utils import sales_warehouse

		self.state.local.job = object()
		self.state.db.sql.return_value = [("JOB-1",)]
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(sales_warehouse, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(sales_warehouse, "_prepare_first_draft", side_effect=frappe.QueryDeadlockError()) as prepare,
		):
			self.assertIsNone(sales_warehouse.try_first_draft("SO-1", object(), "JOB-1"))
		self.assertEqual(prepare.call_count, len(submit_retry.RETRY_DELAYS))
		self.assertEqual(self.state.db.sql.call_count, prepare.call_count + 1)

	def test_first_warehouse_draft_falls_back_after_relocking_a_changed_source_intent(self):
		from client_akivision.utils import automatic_delivery, sales_warehouse

		self.state.local.job = object()
		self.state.db.sql.return_value = [("JOB-1",)]
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(sales_warehouse, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(sales_warehouse, "_prepare_first_draft",
				side_effect=automatic_delivery.SalesSourceSnapshotChanged("SO-1")) as prepare,
		):
			self.assertIsNone(sales_warehouse.try_first_draft("SO-1", object(), "JOB-1"))
		prepare.assert_called_once()
		self.assertEqual(self.state.db.sql.call_count, 2)

	def test_worker_retry_keeps_its_job_and_user(self):
		job = object()
		self.state.local.job = job
		self.state.session.user = "warehouse@example.test"
		attempts = []

		@submit_retry.retry_job
		def process(name):
			attempts.append((name, self.state.local.job, self.state.session.user))
			if len(attempts) == 1:
				raise frappe.QueryDeadlockError()

		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			process("PR-1")
		self.assertEqual(attempts, [("PR-1", job, "warehouse@example.test")] * 2)

	def test_purchase_retry_gate_is_released_only_with_the_transaction(self):
		self.state.cache.make_key.return_value = b"site|purchase"
		self.state.db.after_rollback = CallbackManager()
		lock = self.gate_client.lock.return_value
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), "submitted"])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			self.assertEqual(submit_retry._retry(operation, lock_keys=("purchase",)), "submitted")
			self.gate_client.lock.assert_called_once_with(b"site|purchase", timeout=120)
			lock.acquire.assert_called_once_with(blocking=False)
			lock.release.assert_not_called()
			self.gate_client.close.assert_not_called()
			self.callbacks.run()
		lock.release.assert_called_once()
		self.gate_client.close.assert_called_once()

	def test_busy_item_releases_company_and_preceding_item_before_waiting(self):
		events = []
		first = Mock()
		first.redis.exists.return_value = 0
		first.release.side_effect = lambda: events.append("release first")
		second = Mock()
		second.acquire.side_effect = [False, True]
		self.state.db.rollback.side_effect = lambda: events.append("release company")
		locks = []
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep", side_effect=lambda _: events.append("wait")),
			patch("client_akivision.utils.supply_stock.lock_company", side_effect=lambda *_a, **_kw: events.append("lock company")),
		):
			self.assertTrue(submit_retry._acquire_gates([first, second], locks, "Company A", float("inf")))
		self.assertEqual(events, ["lock company", "release company", "release first", "wait", "lock company"])
		self.assertEqual(locks, [first, second])
		self.assertEqual(first.acquire.call_count, 2)
		second.acquire.assert_called_with(blocking=False)

	def test_busy_company_does_not_take_an_item_gate(self):
		gate = Mock()
		gate.redis.exists.return_value = 0
		locks = []
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep") as wait,
			patch("client_akivision.utils.supply_stock.lock_company",
				side_effect=[frappe.QueryTimeoutError(), None]) as lock_company,
		):
			wait.side_effect = lambda _: gate.acquire.assert_not_called()
			self.assertTrue(submit_retry._acquire_gates([gate], locks, "Company A", float("inf")))
		self.assertEqual(lock_company.call_count, 2)
		lock_company.assert_called_with("Company A", wait_seconds=submit_retry.GATE_WAIT_SECONDS)
		self.state.db.rollback.assert_called_once()
		gate.acquire.assert_called_once_with(blocking=False)

	def test_redis_timeout_rolls_back_company_before_cleanup_and_fallback(self):
		events = []
		first, second = Mock(), Mock()
		first.redis.exists.return_value = 0
		first.release.side_effect = lambda: events.append("release first")
		second.acquire.side_effect = RedisError("read timed out")
		self.state.db.rollback.side_effect = lambda: events.append("release company")
		gates, locks = [first, second], []
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch("client_akivision.utils.supply_stock.lock_company", side_effect=lambda *_a, **_kw: events.append("lock company")),
		):
			self.assertTrue(submit_retry._acquire_gates(gates, locks, "Company A", float("inf")))
		self.assertEqual(events, ["lock company", "release company", "release first", "lock company"])
		self.assertEqual((gates, locks), ([], []))
		second.acquire.assert_called_once()

	def test_failed_redis_handshake_falls_back_without_attempting_a_gate(self):
		self.gate_client.ping.side_effect = RedisError("connection timed out")
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), "submitted"])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			self.assertEqual(submit_retry._retry(operation, lock_keys=("purchase",)), "submitted")
		self.gate_client.lock.assert_not_called()
		self.gate_client.close.assert_called_once()

	def test_ineligible_planning_company_ends_snapshot_before_item_gate(self):
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), "submitted"])
		gate = self.gate_client.lock.return_value
		gate.acquire.side_effect = lambda **_kw: self.assertEqual(self.state.db.rollback.call_count, 2) or True
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			submit_retry._retry(operation, lock_keys=("item",), planning_company=lambda: None)
			self.callbacks.run()
		self.assertEqual(operation.call_count, 2)

	def test_lock_budget_is_shared_by_later_native_attempts(self):
		now = 0.0
		gate = self.gate_client.lock.return_value
		calls = []

		def wait(seconds):
			nonlocal now
			now += seconds

		def operation():
			calls.append(now)
			if len(calls) == 2:
				wait(submit_retry.GATE_WAIT_SECONDS)
			raise frappe.QueryDeadlockError()

		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "monotonic", side_effect=lambda: now),
			patch.object(submit_retry, "sleep", side_effect=wait),
		):
			with self.assertRaises(frappe.QueryDeadlockError):
				submit_retry._retry(operation, lock_keys=("shared",))
		self.assertEqual(len(calls), 2)
		gate.acquire.assert_called_once_with(blocking=False)
		gate.release.assert_called_once()

	def test_redis_unavailability_keeps_database_retries(self):
		lock = self.gate_client.lock.return_value
		lock.acquire.side_effect = RedisError("unavailable")
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), frappe.QueryDeadlockError(), "submitted"])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			self.assertEqual(submit_retry._retry(operation, lock_keys=("purchase",)), "submitted")
		self.assertEqual(operation.call_count, 3)
		lock.acquire.assert_called_once()

	def test_purchase_retry_gate_releases_before_failing_enqueue_callback(self):
		self.state.db.after_rollback = CallbackManager()
		lock = self.gate_client.lock.return_value

		def failed_enqueue():
			lock.release.assert_called_once()
			raise ConnectionError("Queue service disconnected")

		def submit():
			self.callbacks.add(failed_enqueue)
			return "submitted"

		operation = Mock(side_effect=[frappe.QueryDeadlockError(), None])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			def action():
				operation()
				return submit()

			self.assertEqual(submit_retry._retry(action, lock_keys=("purchase",)), "submitted")
			self.state.db.after_rollback.reset()
			with self.assertRaises(ConnectionError):
				self.callbacks.run()
			submit_retry.cleanup_request()
		lock.release.assert_called_once()

	def test_request_cleanup_releases_gate_when_commit_callbacks_do_not_run(self):
		self.state.db.after_rollback = CallbackManager()
		lock = self.gate_client.lock.return_value
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), "submitted"])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			submit_retry._retry(operation, lock_keys=("purchase",))
			self.state.db.after_rollback.reset()
			submit_retry.cleanup_request()
			submit_retry.cleanup_request()
		self.assertEqual(self.state.db.rollback.call_count, 2)
		lock.release.assert_called_once()

	def test_retry_keys_cover_shared_items_in_a_stable_order(self):
		data = {"company": "Company A", "doctype": "Purchase Order", "items": [{"item_code": "B"}, {"item_code": "A"}]}
		keys = submit_retry._retry_keys(data)
		self.assertEqual(len(keys), 2)
		self.assertEqual(keys, submit_retry._retry_keys({**data, "company": "Company B", "items": data["items"][::-1]}))
		self.assertEqual(submit_retry._retry_keys({**data, "is_subcontracted": 1}), ("aki_fulfilment_submit:Company A",))
		work = {"doctype": "Work Order", "company": "Company A", "custom_aki_supply_demand": "Demand",
			"production_item": "B", "required_items": [{"item_code": "A"}]}
		self.assertEqual(submit_retry._retry_keys(work), keys)
		self.assertEqual(submit_retry._retry_keys({**work, "production_item": None}), ("aki_fulfilment_submit:Company A",))

	def test_planning_retry_takes_company_lock_before_native_submission(self):
		events = []
		self.state.get_doc.return_value = Mock(company="Company A", docstatus=0)
		self.state.get_doc.return_value.get.return_value = "demand"
		self.state.db.rollback.side_effect = lambda: (events.append("rollback"), self.callbacks.reset())

		def submit():
			events.append("submit")
			if events == ["submit"]:
				raise frappe.QueryDeadlockError()

		gate = self.gate_client.lock.return_value
		self.gate_client.ping.side_effect = lambda: events.append("connect Redis")
		gate.acquire.side_effect = lambda **_kw: events.append("item gate") or True
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch("client_akivision.utils.supply_stock.lock_company", side_effect=lambda name, **_kw: events.append(name)),
		):
			for doctype in ("Sales Order", "Work Order", "Material Request"):
				with self.subTest(doctype=doctype):
					events.clear()
					company_lookup = submit_retry._planning_company({
						"doctype": doctype, "name": "Source", "company": "Company A",
						"custom_aki_plan_supply": 1, "custom_aki_supply_demand": "demand",
					})
					submit_retry._retry(submit, lock_keys=("shared",), planning_company=company_lookup)
					self.callbacks.run()
					self.assertEqual(events, ["submit", "rollback", "connect Redis", "rollback", "Company A", "item gate", "submit"])

	def test_successful_native_submit_never_opens_a_redis_retry_connection(self):
		data = {"doctype": "Purchase Order", "name": "PO-1", "company": "Company A", "items": [{"item_code": "A"}]}
		self.state.parse_json.return_value = data
		self.state.db.db_type = "mariadb"
		committed = Mock()
		self.callbacks.add(committed)
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "short_redis_connection", side_effect=RedisError("DNS unavailable")) as connect,
			patch.object(submit_retry, "native_savedocs", return_value="desk") as desk,
			patch.object(submit_retry, "native_submit", return_value="api") as api,
		):
			self.state.request.path = "/api/method/frappe.desk.form.save.savedocs"
			self.assertEqual(submit_retry.savedocs(data, "Submit"), "desk")
			self.state.request.path = "/api/method/frappe.client.submit"
			self.assertEqual(submit_retry.submit(data), "api")
			desk.assert_called_once_with(data, "Submit")
			api.assert_called_once_with(data)
		connect.assert_not_called()
		self.state.get_doc.assert_not_called()
		self.state.db.rollback.assert_not_called()
		self.callbacks.run()
		committed.assert_called_once()

	def test_receipt_checks_stock_locks_only_after_a_conflict(self):
		data = {"doctype": "Purchase Receipt", "name": "PR-1", "company": "Test Company",
			"items": [{"item_code": "LENS", "purchase_order": "PO-1", "purchase_order_item": "LINE-1"}]}
		self.state.parse_json.return_value = data
		self.state.db.db_type = "mariadb"
		self.state.db.after_rollback = CallbackManager()
		steps = []

		def submit(doc, action):
			self.assertIs(doc, data)
			self.assertEqual(action, "Submit")
			steps.append("submit")
			if steps == ["submit"]:
				raise frappe.QueryDeadlockError()
			return "submitted"

		def lock_receipt(doc, deadline):
			self.assertIs(doc, data)
			self.assertEqual(deadline, 125)
			self.gate_client.lock.return_value.acquire.assert_called_once_with(blocking=False)
			steps.append("lock receipt bins")

		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(submit_retry, "monotonic", return_value=100),
			patch.object(submit_retry, "native_savedocs", side_effect=submit),
			patch.object(submit_retry, "_lock_receipt_ordered_bins", side_effect=lock_receipt),
		):
			self.assertEqual(submit_retry.savedocs(data, "Submit"), "submitted")
			self.callbacks.run()
		self.assertEqual(steps, ["submit", "lock receipt bins", "submit"])

	def test_order_stock_lock_is_only_used_after_a_conflict(self):
		data = {"doctype": "Purchase Order", "name": "PO-1", "company": "Test Company"}
		self.state.parse_json.return_value = data
		self.state.db.db_type = "mariadb"
		self.state.db.after_rollback = CallbackManager()
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(submit_retry, "monotonic", return_value=100),
			patch.object(submit_retry, "native_savedocs", side_effect=[frappe.QueryDeadlockError(), "submitted"]),
			patch.object(submit_retry, "_lock_ordered_bins_for_purchase_order") as lock,
		):
			self.assertEqual(submit_retry.savedocs(data, "Submit"), "submitted")
			lock.assert_called_once_with(data, 125)

	def test_order_stock_lock_checks_the_saved_draft_and_locks_rows_in_native_order(self):
		items = [
			{"name": "STOCK-LINE", "item_code": "LENS", "warehouse": "AVAILABLE"},
			{"name": "SERVICE-LINE", "item_code": "FEE", "warehouse": None},
		]
		data = {"name": "PO-1", "company": "Test Company", "modified": "version-1", "items": items}
		saved_items = [items[0], {**items[1], "warehouse": ""}]
		source = frappe._dict({**data, "items": saved_items}, docstatus=0, has_permission=Mock(return_value=True))
		self.state.get_doc.return_value = source
		self.state.get_cached_value.side_effect = lambda doctype, *_args: data["company"] if doctype == "Warehouse" else 1
		self.state.db.get_value.return_value = "BIN-1"
		self.state.db.sql.return_value = [("locked",)]
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "monotonic", return_value=10):
			submit_retry._lock_ordered_bins_for_purchase_order({**data, "modified": "changed"}, 30)
			submit_retry._lock_ordered_bins_for_purchase_order({**data, "custom_source_allocations": [1]}, 30)
			self.state.db.sql.assert_not_called()
			source.has_permission.return_value = False
			submit_retry._lock_ordered_bins_for_purchase_order(data, 30)
			self.state.db.sql.assert_not_called()
			source.has_permission.return_value = True
			submit_retry._lock_ordered_bins_for_purchase_order(data, 30)
		self.state.db.rollback.assert_called_once()
		self.state.db.get_value.assert_called_once_with(
			"Bin", {"item_code": "LENS", "warehouse": "AVAILABLE"}, "name",
		)
		self.assertEqual(
			[(call.args[0].rsplit(" FOR UPDATE ", 1)[1], call.args[1]) for call in self.state.db.sql.call_args_list],
			[
				("WAIT 20", ("PO-1", "Test Company", "version-1")),
				("NOWAIT", "FEE"),
				("NOWAIT", "LENS"),
				("WAIT 20", "BIN-1"),
			],
		)

	def test_order_stock_lock_releases_partial_locks_before_native_retry(self):
		items = [{"name": "LINE", "item_code": "LENS", "warehouse": "AVAILABLE"}]
		data = {"doctype": "Purchase Order", "name": "PO-1", "company": "Test Company",
			"modified": "version-1", "items": items}
		self.state.parse_json.return_value = data
		self.state.db.db_type = "mariadb"
		self.state.db.after_rollback = CallbackManager()
		self.state.get_doc.return_value = frappe._dict(data, docstatus=0, has_permission=Mock(return_value=True))
		self.state.get_cached_value.side_effect = lambda doctype, *_args: data["company"] if doctype == "Warehouse" else 1
		self.state.db.get_value.return_value = "BIN-1"
		events = []

		def rollback():
			events.append("rollback")
			self.callbacks.reset()

		def query(sql, _values):
			if "FROM `tabItem`" in sql:
				self.assertTrue(sql.endswith("FOR UPDATE NOWAIT"))
				events.append("busy Item")
				raise frappe.QueryTimeoutError()
			self.assertIn("FROM `tabPurchase Order`", sql)
			events.append("locked order")
			return [("PO-1",)]

		def submit(doc):
			self.assertIs(doc, data)
			events.append("submit")
			if len(events) == 1:
				raise frappe.QueryDeadlockError()
			return "submitted"

		self.state.db.rollback.side_effect = rollback
		self.state.db.sql.side_effect = query
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep"),
			patch.object(submit_retry, "monotonic", return_value=100),
			patch.object(submit_retry, "native_submit", side_effect=submit),
		):
			self.assertEqual(submit_retry.submit(data), "submitted")
			lock = self.gate_client.lock.return_value
			lock.release.assert_not_called()
			self.callbacks.run()
			lock.release.assert_called_once()
		self.assertEqual(events, ["submit", "rollback", "rollback", "locked order", "busy Item", "rollback", "submit"])

	def test_purchase_retries_read_bin_names_in_one_query_and_preserve_pair_order(self):
		pairs = [("a", "WH"), ("B", "WH"), ("C", "WH"), ("Historical", "WH")]
		balances = {pairs[1]: ("BIN-B",), pairs[0]: ("BIN-A",), pairs[3]: ("BIN-A",)}
		with patch("erpnext.stock.stock_balance._get_bin_values", return_value=balances) as lookup:
			self.assertEqual(submit_retry._purchase_bin_names(pairs), ("BIN-A", "BIN-B"))
		lookup.assert_called_once()
		self.assertEqual(lookup.call_args.args[2]["pairs"], tuple(pairs))

	def test_receipt_retry_locks_purchase_order_warehouses_in_a_fresh_transaction(self):
		items = [
			frappe._dict(item_code="B", warehouse="QUARANTINE", purchase_order="PO-2", purchase_order_item="LINE-2"),
			frappe._dict(item_code="A", warehouse="QUARANTINE", purchase_order="PO-1", purchase_order_item="LINE-1"),
		]
		data = {"doctype": "Purchase Receipt", "name": "PR-1", "company": "Test Company", "items": items}
		events = []
		source = Mock(company=data["company"], docstatus=0, modified="saved revision", items=items)
		source.has_permission.side_effect = lambda kind: events.append(kind) or True
		self.state.get_doc.return_value = source
		self.state.db.rollback.side_effect = lambda: events.append("rollback")
		locked = []

		def query(sql, values):
			self.assertEqual(events, ["submit", "rollback"])
			self.assertTrue(sql.endswith("FOR UPDATE WAIT 24"))
			locked.append(values)
			if "FROM `tabPurchase Order Item`" in sql:
				return [("PO-2", "LINE-2", "B", "FINISHED"), ("PO-1", "LINE-1", "A", "COMPONENTS")]
			return [("locked",)]

		self.state.db.sql.side_effect = query
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "monotonic", return_value=101):
			submit_retry._lock_receipt_ordered_bins(data, 125)
		self.assertEqual(locked, [
			("PO-1", "Test Company"), ("PO-2", "Test Company"), ("PR-1", "saved revision"),
			("A",), ("B",), (("LINE-1", "LINE-2"), ("PO-1", "PO-2")), ("A", "COMPONENTS"), ("B", "FINISHED"),
		])

	def test_receipt_retry_only_locks_items_eligible_for_purchase_rate_updates(self):
		items = [
			frappe._dict(item_code="A", purchase_order="PO-1", purchase_order_item="LINE-1"),
			frappe._dict(item_code="GIFT", purchase_order="PO-1", purchase_order_item="LINE-2", is_free_item=1),
		]
		data = {"doctype": "Purchase Receipt", "name": "PR-1", "company": "Test Company", "items": items}
		self.state.get_doc.return_value = Mock(company=data["company"], docstatus=0, modified="saved", items=items)
		ordered_bins = [("PO-1", "LINE-1", "A", "AVAILABLE"), ("PO-1", "LINE-2", "GIFT", "AVAILABLE")]
		self.state.db.sql.side_effect = lambda sql, _params: ordered_bins if "`tabPurchase Order Item`" in sql else [
			("locked",),
		]
		with patch.object(submit_retry, "frappe", self.state):
			for flags, disabled, expected_items in (
				({}, 0, [("A",)]),
				({}, 1, []),
				({"is_return": 1}, 0, []),
				({"is_internal_supplier": 1}, 0, []),
			):
				with self.subTest(flags=flags, disabled=disabled):
					self.state.db.get_single_value.return_value = disabled
					self.state.db.sql.reset_mock()
					submit_retry._lock_receipt_ordered_bins({**data, **flags}, submit_retry.monotonic() + 5)
					queries = self.state.db.sql.call_args_list
					self.assertEqual([call.args[1] for call in queries if "FROM `tabItem`" in call.args[0]], expected_items)
					self.assertEqual([call.args[1] for call in queries if "FROM `tabBin`" in call.args[0]],
						[("A", "AVAILABLE"), ("GIFT", "AVAILABLE")])

	def test_receipt_retry_does_not_lock_unverified_purchase_order_rows(self):
		items = [frappe._dict(item_code="A", purchase_order="PO-1", purchase_order_item="LINE-1")]
		data = {"doctype": "Purchase Receipt", "name": "PR-1", "company": "Test Company", "items": items}
		source = Mock(company=data["company"], docstatus=0, items=items)
		self.state.get_doc.return_value = source
		with patch.object(submit_retry, "frappe", self.state):
			source.has_permission.return_value = False
			submit_retry._lock_receipt_ordered_bins(data, float("inf"))
			source.has_permission.return_value = True
			submit_retry._lock_receipt_ordered_bins(
				{**data, "items": [{**items[0], "purchase_order_item": "OTHER-LINE"}]}, float("inf"),
			)
		self.state.db.sql.assert_not_called()
		self.assertEqual(self.state.db.rollback.call_count, 2)

	def test_observed_busy_item_waits_before_acquiring_the_company_lock(self):
		events = []
		gate = self.gate_client.lock.return_value
		self.gate_client.exists.side_effect = [1, 0]
		gate.acquire.side_effect = lambda **_kwargs: events.append("item gate") or True
		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep", side_effect=lambda _: events.append("wait")),
			patch("client_akivision.utils.supply_stock.lock_company", side_effect=lambda name, **_kw: events.append(name)),
		):
			self.assertTrue(submit_retry._acquire_gates([gate], [], "Company A", float("inf")))
		self.assertEqual(events, ["wait", "Company A", "item gate"])
		self.assertEqual(self.gate_client.exists.call_count, 2)
		self.state.db.rollback.assert_not_called()

	def test_busy_item_does_not_open_eligibility_snapshot_before_waiting(self):
		gate = self.gate_client.lock.return_value
		self.gate_client.exists.side_effect = [1, 0]
		lookup = Mock(return_value="Company A")

		def wait(_duration):
			lookup.assert_not_called()
			self.state.db.rollback.assert_not_called()

		with (
			patch.object(submit_retry, "frappe", self.state),
			patch.object(submit_retry, "sleep", side_effect=wait) as pause,
			patch("client_akivision.utils.supply_stock.lock_company") as lock_company,
		):
			self.assertTrue(submit_retry._acquire_gates(
				[gate], [], None, float("inf"), planning_company=lookup,
			))
		pause.assert_called_once()
		lookup.assert_called_once_with()
		self.state.db.rollback.assert_called_once()
		lock_company.assert_called_once()

	def test_planning_retry_does_not_lock_an_unverified_company(self):
		source = Mock(company="Company B", docstatus=0)
		self.state.get_doc.return_value = source
		with patch.object(submit_retry, "frappe", self.state):
			company_lookup = submit_retry._planning_company({
				"doctype": "Work Order", "name": "WO-1", "company": "Company A", "custom_aki_supply_demand": "demand",
			})
			self.assertIsNone(company_lookup())
			source.company = "Company A"
			source.has_permission.return_value = False
			self.assertIsNone(company_lookup())
