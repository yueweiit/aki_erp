"""Transaction and queue admission checks using isolated database savepoints."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import CallbackManager, add_to_date, now_datetime
from rq import Retry
from rq.job import JobStatus

from client_akivision.utils import fulfilment_queue, purchase_receiving_automation as receiving, supply_events, supply_work_orders


class TestFulfilmentQueue(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("test_fulfilment_queue")
		self.callbacks = CallbackManager()
		self.addCleanup(fulfilment_queue._clear_pending)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="test_fulfilment_queue")

	def test_work_order_submission_queues_one_root_replan(self):
		work = SimpleNamespace(doctype="Work Order", name="WO-1", company="QA", docstatus=1, _action="submit")
		with (
			patch.dict(frappe.flags, currently_saving=[(work.doctype, work.name)]),
			patch.object(supply_work_orders.supply_setup, "enabled", return_value=True),
			patch.object(supply_work_orders.supply_setup, "standalone_root", return_value=work.name),
			patch.object(supply_work_orders, "enqueue") as enqueue,
		):
			supply_work_orders.changed(work, "on_submit")
			supply_work_orders.changed(work, "on_change")
			enqueue.assert_called_once_with(work.name, work.company, queue="short")
			frappe.flags.currently_saving.clear()
			supply_work_orders.changed(work, "on_change")
			enqueue.assert_called_with(work.name, work.company, queue="default")

	def test_available_stock_scan_merges_only_unclaimed_first_pages_of_its_method(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		company = f"QA {frappe.generate_hash(length=10)}"
		method = fulfilment_queue.AVAILABLE_STOCK_SCAN

		def queue(item, *, scan=method, **kwargs):
			return fulfilment_queue.enqueue(scan, queue="default", coalesce_company=company,
				company=company, items=[item], **kwargs)

		with (
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
			patch.object(fulfilment_queue, "get_redis_conn") as redis,
		):
			seed = queue("A")
			merge = queue("B")
			queue("C", after="SO-010")
			queue("D", scan=fulfilment_queue.SUPPLY_SCAN)
			redis.return_value.pipeline.return_value.__enter__.return_value.execute.return_value = [b"queued"]
			args = dict(company=company, items=["A"])
			self.assertEqual(fulfilment_queue._merge_supply_scans(seed, "Administrator", args, method=method), [merge])
			self.assertEqual(args["items"], ["A", "B"])

	def test_receipt_records_work_when_default_queue_is_full(self):
		receipt = SimpleNamespace(doctype=receiving.RECEIPT, name="TEST-FULFILMENT-RECEIPT",
			company="Test Company",
			items=[SimpleNamespace(purchase_order="TEST-FULFILMENT-ORDER")])
		receipt.get = vars(receipt).get
		enqueued = []

		def enqueue(_worker, *, queue, name, **kwargs):
			if queue == "default":
				raise frappe.QueueOverloaded()
			enqueued.append(name)

		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(
			frappe.db, "after_rollback", CallbackManager()
		), patch.object(receiving, "_applies", return_value=True), patch.object(frappe, "enqueue", side_effect=enqueue), patch.object(
			fulfilment_queue, "get_job_status", return_value=None
		), patch.object(frappe.cache, "lock", return_value=MagicMock()):
			receiving.enqueue_next(receipt)
			short, ordinary = frappe.local.aki_fulfilment_jobs
			self.assertEqual(frappe.db.get_value(fulfilment_queue.DOCTYPE, ordinary, "queue"), "default")
			self.assertEqual(enqueued, [])
			self.callbacks.run()
			self.assertEqual(enqueued, [short])
			self.assertTrue(frappe.db.exists(fulfilment_queue.DOCTYPE, ordinary))

	def test_recovery_retries_job_and_preserves_original_actor(self):
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(frappe.db, "after_rollback", CallbackManager()):
			name = fulfilment_queue.enqueue(receiving.process, queue="short", doctype="Purchase Order", name="TEST")
			frappe.db.set_value(fulfilment_queue.DOCTYPE, name, "retry_after", add_to_date(now_datetime(), minutes=-1))
			with patch.object(frappe, "get_all", side_effect=lambda _, filters, **kwargs: [name] if filters["queue"] == "short" else []), patch.object(
				fulfilment_queue, "_dispatch", return_value=JobStatus.QUEUED
			) as dispatch, patch.object(frappe.db, "commit"):
				fulfilment_queue.recover_pending()
				dispatch.assert_called_once_with(name, "short", 0)
			frappe.set_user("Guest")
			actors = []
			get_attr = frappe.get_attr

			def resolve(method):
				if method == f"{receiving.__name__}.process":
					return lambda **args: actors.append((frappe.session.user, args))
				return get_attr(method)

			with patch.object(frappe, "get_attr", side_effect=resolve):
				fulfilment_queue.execute(name)
			self.assertEqual(actors, [("Administrator", {"doctype": "Purchase Order", "name": "TEST"})])
			self.assertEqual(frappe.session.user, "Guest")
			self.assertFalse(frappe.db.exists(fulfilment_queue.DOCTYPE, name))

	def test_sales_draft_worker_receives_durable_record_without_changing_queued_arguments(self):
		if frappe.db.db_type != "mariadb":
			self.skipTest("Requires the MariaDB first draft path")
		with (
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
		):
			name = fulfilment_queue.enqueue(fulfilment_queue.SALES_DRAFT, queue="short", sales_order="SO-1")
			record = fulfilment_queue._read_record(name)
			self.assertEqual(frappe.parse_json(record.arguments), {"sales_order": "SO-1"})
			original = frappe.get_attr
			worker = MagicMock()
			with patch.object(frappe, "get_attr",
				side_effect=lambda method: worker if method == fulfilment_queue.SALES_DRAFT else original(method)):
				fulfilment_queue._execute_claimed(name, record)
			worker.assert_called_once_with(sales_order="SO-1", durable_job=name)
			self.assertFalse(frappe.db.exists(fulfilment_queue.DOCTYPE, name))

	def test_savepoint_rollback_removes_only_its_dispatch(self):
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(frappe.db, "after_rollback", CallbackManager()):
			first = fulfilment_queue.enqueue(receiving.process, queue="short", doctype="Purchase Order", name="TEST-KEEP")
			frappe.db.savepoint("test_fulfilment_discard")
			fulfilment_queue.enqueue(receiving.process, queue="default", doctype="Purchase Order", name="TEST-DISCARD")
			frappe.db.rollback(save_point="test_fulfilment_discard")
			with patch.object(fulfilment_queue, "_dispatch") as dispatch:
				self.callbacks.run()
				dispatch.assert_called_once_with(first, "short", 0)

	def test_record_conflicts_retry_in_the_same_worker_context(self):
		record = frappe._dict(owner="Administrator", method="test.process", arguments="{}")
		worker = frappe._dict()
		observed = []
		with (
			patch.object(frappe.local, "job", worker, create=True),
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "rollback") as rollback,
			patch("client_akivision.utils.submit_retry.sleep"),
			patch.object(fulfilment_queue, "_claim", side_effect=[frappe.QueryDeadlockError(), record]) as claim,
			patch.object(fulfilment_queue, "_read_record", return_value=record),
			patch.object(frappe, "get_attr", return_value=lambda: observed.append(frappe.local.job)),
			patch.object(frappe.db, "delete", side_effect=[frappe.QueryTimeoutError(), None]),
		):
			fulfilment_queue.execute("test-job")
		self.assertEqual(claim.call_count, 2)
		self.assertEqual(rollback.call_count, 2)
		self.assertEqual(len(observed), 2)
		self.assertTrue(all(context is worker for context in observed))

	def test_exhausted_transient_attempt_requeues_the_original_job_at_the_tail(self):
		for error_type in (*fulfilment_queue.TRANSIENT_ERRORS, fulfilment_queue._RecordConflict):
			with (
				self.subTest(error=error_type),
				patch.object(fulfilment_queue, "_execute", side_effect=error_type) as execute,
				patch.object(fulfilment_queue, "get_current_job", return_value=SimpleNamespace(number_of_retries=1)),
				patch.object(frappe.db, "rollback") as rollback,
			):
				retry = fulfilment_queue.execute("test-job")
				self.assertIsInstance(retry, Retry)
				self.assertEqual((retry.max, retry.intervals), (2, [0]))
				execute.assert_called_once_with("test-job")
				rollback.assert_called_once()

	def test_fulfilment_requeue_limit_preserves_the_original_failure(self):
		error = frappe.QueryDeadlockError("test conflict")
		with (
			patch.object(fulfilment_queue, "_execute", side_effect=error),
			patch.object(fulfilment_queue, "get_current_job", return_value=SimpleNamespace(number_of_retries=2)),
			self.assertRaises(frappe.QueryDeadlockError) as failure,
		):
			fulfilment_queue.execute("test-job")
		self.assertIs(failure.exception, error)

	def test_fulfilment_does_not_requeue_a_business_validation_failure(self):
		with (
			patch.object(fulfilment_queue, "_execute", side_effect=frappe.ValidationError),
			patch.object(fulfilment_queue, "get_current_job") as worker,
			self.assertRaises(frappe.ValidationError),
		):
			fulfilment_queue.execute("test-job")
		worker.assert_not_called()

	def test_web_request_dispatches_only_after_acknowledgement(self):
		request = SimpleNamespace(after_response=CallbackManager())
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(
			frappe.db, "after_rollback", CallbackManager()
		), patch.object(frappe.local, "request", request, create=True), patch.object(fulfilment_queue, "_dispatch") as dispatch:
			name = fulfilment_queue.enqueue(receiving.process, queue="short", doctype="Purchase Order", name="TEST-WEB")
			self.callbacks.run()
			dispatch.assert_not_called()
			request.after_response.run()
			dispatch.assert_called_once_with(name, "short", 0)

	def test_coalesces_waiting_work_with_same_company_actor_and_arguments(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		kwargs = dict(queue="default", coalesce_company="Test Company", doctype="Work Order", name="TEST-WO")
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(
			frappe.db, "after_rollback", CallbackManager()
		):
			first = fulfilment_queue.enqueue(receiving.process, **kwargs)
			self.assertEqual(first, fulfilment_queue.enqueue(receiving.process, **kwargs))
			self.assertNotEqual(first, fulfilment_queue.enqueue(receiving.process, **{**kwargs, "name": "OTHER"}))
			self.assertNotEqual(first, fulfilment_queue.enqueue(receiving.process, **{**kwargs, "queue": "short"}))
			frappe.set_user("Guest")
			try:
				self.assertNotEqual(first, fulfilment_queue.enqueue(receiving.process, **kwargs))
			finally:
				frappe.set_user("Administrator")

	def test_running_job_leaves_one_successor_for_changes_committed_during_execution(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		kwargs = dict(queue="default", coalesce_company="Test Company", doctype="Purchase Order", name="TEST-KEEP")
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(
			frappe.db, "after_rollback", CallbackManager()
		), patch.object(frappe.db, "commit", side_effect=lambda: fulfilment_queue._clear_pending()):
			first = fulfilment_queue.enqueue(receiving.process, **kwargs)
			key = frappe.db.get_value(fulfilment_queue.DOCTYPE, first, "pending_key")

			def record_more_changes(**arguments):
				self.assertFalse(frappe.db.get_value(fulfilment_queue.DOCTYPE, first, "pending_key"))
				next_name = fulfilment_queue.enqueue(receiving.process, **kwargs)
				self.assertNotEqual(first, next_name)
				self.assertEqual(next_name, fulfilment_queue.enqueue(receiving.process, **kwargs))
				with patch.object(fulfilment_queue, "get_job_status", return_value=JobStatus.STARTED), patch.object(
					fulfilment_queue, "_dispatch"
				) as dispatch, patch.object(frappe.cache, "lock", return_value=MagicMock()):
					pending = frappe.db.get_value(
						fulfilment_queue.DOCTYPE, next_name, ["name", *fulfilment_queue.PENDING_FIELDS], as_dict=True
					)
					self.assertIsNone(fulfilment_queue._dispatch_coalesced(pending))
					dispatch.assert_not_called()

			get_attr = frappe.get_attr

			def resolve(method):
				return record_more_changes if method == f"{receiving.__name__}.process" else get_attr(method)

			with patch.object(frappe, "get_attr", side_effect=resolve):
				fulfilment_queue.execute(first)
			self.assertFalse(frappe.db.exists(fulfilment_queue.DOCTYPE, first))
			self.assertTrue(frappe.db.exists(fulfilment_queue.DOCTYPE, {"pending_key": key}))
			with patch.object(fulfilment_queue, "_dispatch_coalesced") as dispatch:
				fulfilment_queue._dispatch_successor(key)
				dispatch.assert_called_once()
				self.assertEqual(dispatch.call_args.args[0].pending_key, key)

	def test_short_tasks_join_the_tail_even_for_a_legacy_priority_record(self):
		with patch.object(fulfilment_queue, "get_job_status", return_value=None), patch.object(
			frappe.cache, "lock", return_value=MagicMock()
		), patch.object(frappe, "enqueue") as enqueue:
			fulfilment_queue._dispatch("test-inspection", "short", True)
			self.assertFalse(enqueue.call_args.kwargs["at_front"])

	def test_attempt_failed_before_claim_does_not_block_later_source_changes(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		kwargs = dict(queue="default", coalesce_company="Test Company", doctype="Purchase Order", name="TEST-FAILED")
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(
			frappe.db, "after_rollback", CallbackManager()
		):
			first = fulfilment_queue.enqueue(receiving.process, **kwargs)
			frappe.db.set_value(fulfilment_queue.DOCTYPE, first, "retry_after", add_to_date(now_datetime(), minutes=-1))
			with patch.object(fulfilment_queue, "_dispatch_coalesced", return_value=JobStatus.FAILED), patch.object(frappe.db, "commit"):
				fulfilment_queue.recover_pending()
			self.assertTrue(frappe.db.exists(fulfilment_queue.DOCTYPE, first))
			self.assertFalse(frappe.db.get_value(fulfilment_queue.DOCTYPE, first, "pending_key"))
			self.assertNotEqual(first, fulfilment_queue.enqueue(receiving.process, **kwargs))

	def test_later_committed_request_rearms_a_failed_pending_record_during_recovery(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		kwargs = dict(queue="default", coalesce_company="Test Company", doctype="Purchase Order", name="TEST-REARM")
		with (
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.cache, "lock", return_value=MagicMock()),
			patch.object(fulfilment_queue, "get_job_status", side_effect=[None, JobStatus.FAILED]),
			patch.object(fulfilment_queue, "get_job") as lookup,
			patch.object(frappe, "enqueue") as enqueue,
		):
			first = fulfilment_queue.enqueue(receiving.process, **kwargs)
			self.callbacks.run()
			first_event = enqueue.call_args.kwargs["event"]
			lookup.return_value = SimpleNamespace(kwargs={"event": first_event})
			self.assertEqual(first, fulfilment_queue.enqueue(receiving.process, **kwargs))
			frappe.db.set_value(fulfilment_queue.DOCTYPE, first, "retry_after",
				add_to_date(now_datetime(), minutes=-1), update_modified=False)

			# The second request committed, but its post-response dispatch did not run.
			get_all = frappe.get_all

			def only_this_job(doctype, filters, **options):
				if doctype == fulfilment_queue.DOCTYPE and "queue" in filters:
					return [first] if filters["queue"] == "default" else []
				return get_all(doctype, filters=filters, **options)

			with patch.object(frappe, "get_all", side_effect=only_this_job):
				fulfilment_queue.recover_pending()
			self.assertEqual(enqueue.call_count, 2)
			self.assertEqual(enqueue.call_args.kwargs["name"], first)
			self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
			self.assertGreater(enqueue.call_args.kwargs["event"], first_event)
			self.assertTrue(frappe.db.get_value(fulfilment_queue.DOCTYPE, first, "pending_key"))

	def test_recovery_leaves_a_newer_pending_version_for_dispatch(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		kwargs = dict(queue="default", coalesce_company="Test Company", doctype="Purchase Order", name="TEST-RECOVERY")
		now = now_datetime()
		due = add_to_date(now, minutes=-1)
		fields = [*fulfilment_queue._dispatch_fields(), "retry_after"]
		with (
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
			patch.object(frappe.db, "commit"),
		):
			name = fulfilment_queue.enqueue(receiving.process, **kwargs)
			frappe.db.set_value(fulfilment_queue.DOCTYPE, name, "retry_after", due, update_modified=False)
			with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as read:

				def dispatch(record):
					self.assertFalse(any(call.kwargs.get("for_update") for call in read.call_args_list))
					self.assertEqual(fulfilment_queue.enqueue(receiving.process, **kwargs), record.name)
					return JobStatus.FAILED

				with patch.object(fulfilment_queue, "_dispatch_coalesced", side_effect=dispatch):
					fulfilment_queue._recover_one(name, now, add_to_date(now, minutes=1), fields)
			self.assertEqual(frappe.db.get_value(fulfilment_queue.DOCTYPE, name, "retry_after"), due)
			self.assertTrue(frappe.db.get_value(fulfilment_queue.DOCTYPE, name, "pending_key"))

	def test_delayed_dispatch_does_not_rearm_a_newer_failed_attempt(self):
		created = now_datetime()
		stale = frappe._dict(creation=created, modified=created)
		newer = f"{fulfilment_queue.VERSION_EVENT_PREFIX}{add_to_date(created, seconds=1)}"
		with (
			patch.object(fulfilment_queue, "get_job_status", return_value=JobStatus.FAILED),
			patch.object(fulfilment_queue, "get_job", return_value=SimpleNamespace(kwargs={"event": newer})),
			patch.object(frappe.cache, "lock", return_value=MagicMock()),
			patch.object(frappe, "enqueue") as enqueue,
		):
			self.assertEqual(fulfilment_queue._dispatch("test-stale", "default", False, pending=stale), JobStatus.FAILED)
		enqueue.assert_not_called()

	def test_recovery_continues_after_a_record_exhausts_conflict_retries(self):
		recovered = []

		def recover(name, *_args):
			if name == "locked":
				raise frappe.QueryDeadlockError()
			recovered.append(name)

		with (
			patch.object(frappe, "get_all", side_effect=[["locked", "ready"], []]),
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "commit"),
			patch.object(frappe.db, "rollback") as rollback,
			patch("client_akivision.utils.submit_retry.sleep"),
			patch.object(fulfilment_queue, "_recover_one", side_effect=recover),
		):
			fulfilment_queue.recover_pending()
		self.assertEqual(recovered, ["ready"])
		rollback.assert_called()

	def test_full_default_queue_keeps_a_supply_scan_continuation(self):
		rows = [
			frappe._dict(sales_order=f"SO-{number:03d}", need_date="2026-12-29")
			for number in range(100)
		]
		sql = frappe.db.sql

		def select_orders(query, *args, **kwargs):
			if isinstance(query, str) and "GROUP BY d.sales_order" in query:
				return rows
			return sql(query, *args, **kwargs)

		with (
			patch.object(supply_events.supply_setup, "enabled", return_value=True),
			patch.object(frappe.db, "sql", side_effect=select_orders),
			patch.object(supply_events, "enqueue_order") as enqueue_order,
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
			patch.object(frappe.cache, "lock", return_value=MagicMock()),
			patch.object(fulfilment_queue, "get_job_status", return_value=None),
			patch.object(frappe, "enqueue", side_effect=frappe.QueueOverloaded) as enqueue,
		):
			supply_events.replan_affected("Test Company", ["TEST-ITEM"])
			enqueue.assert_not_called()
			self.assertEqual(enqueue_order.call_count, 100)
			name, = frappe.local.aki_fulfilment_jobs
			self.callbacks.run()
			enqueue.assert_called_once()
			arguments, retry_after = frappe.db.get_value(fulfilment_queue.DOCTYPE, name, ["arguments", "retry_after"])
			self.assertTrue(retry_after)
			self.assertEqual(frappe.parse_json(arguments)["after_name"], "SO-099")

	def test_batched_scan_merges_only_eligible_committed_intents(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		company = f"Test Batch {frappe.generate_hash(length=10)}"
		sql = frappe.db.sql
		scans = []

		def queue(item, *, target=company, queue="default", **args):
			return fulfilment_queue.enqueue(supply_events.replan_affected, queue=queue, coalesce_company=target,
				company=target, items=[item], **args)

		def read(query, *args, **kwargs):
			if isinstance(query, str) and "GROUP BY d.sales_order" in query:
				scans.append(args[0][1])
				return [frappe._dict(sales_order=f"SO-{idx:03d}", need_date="2026-12-29") for idx in range(100)]
			return sql(query, *args, **kwargs)

		with (
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
			patch.object(frappe.db, "commit", side_effect=fulfilment_queue._clear_pending),
			patch.object(frappe.db, "sql", side_effect=read),
			patch.object(supply_events.supply_setup, "enabled", return_value=True),
			patch.object(supply_events, "enqueue_order") as enqueue_order,
			patch.object(fulfilment_queue, "get_redis_conn") as redis,
		):
			first = queue("ITEM-A")
			second = queue("ITEM-B")
			planning_only = queue("ITEM-PLAN", supply_only=True)
			failed = queue("ITEM-FAILED")
			other = queue("ITEM-C", target=f"{company} Other")
			continuation = queue("ITEM-D", after_name="OTHER")
			short = queue("ITEM-E", queue="short")
			frappe.set_user("Guest")
			another_actor = queue("ITEM-F")
			frappe.set_user("Administrator")
			keys = {
				name: fulfilment_queue.Job.key_for(fulfilment_queue.create_job_id(f"aki-fulfilment:{name}"))
				for name in (second, failed)
			}
			pipe = redis.return_value.pipeline.return_value.__enter__.return_value
			pipe.execute.side_effect = lambda: [
				b"failed" if call.args[0] == keys[failed] else b"queued" for call in pipe.hget.call_args_list
			]
			fulfilment_queue.execute(first)
			self.assertEqual(scans, [("ITEM-A", "ITEM-B")])
			self.assertEqual(enqueue_order.call_count, 100)
			self.assertFalse(frappe.db.exists(fulfilment_queue.DOCTYPE, first))
			self.assertFalse(frappe.db.exists(fulfilment_queue.DOCTYPE, second))
			for name in (failed, other, continuation, short, another_actor, planning_only):
				self.assertTrue(frappe.db.exists(fulfilment_queue.DOCTYPE, name))
			paged, = frappe.local.aki_fulfilment_jobs
			args = frappe.parse_json(frappe.db.get_value(fulfilment_queue.DOCTYPE, paged, "arguments"))
			self.assertEqual(args["items"], ["ITEM-A", "ITEM-B"])
			self.assertEqual(args["after_name"], "SO-099")
			self.assertIsNone(args["after_date"])

	def test_supply_scan_checks_rq_before_locking_and_skips_newer_requests(self):
		if not fulfilment_queue._supports_coalescing():
			self.skipTest("Requires the MariaDB fulfilment queue schema")
		company = f"Test Batch Version {frappe.generate_hash(length=8)}"
		source = dict(company=company, items=["ITEM-B"])
		options = dict(queue="default", coalesce_company=company, **source)
		with (
			patch.object(frappe.db, "after_commit", self.callbacks),
			patch.object(frappe.db, "after_rollback", CallbackManager()),
			patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql,
			patch.object(fulfilment_queue, "get_redis_conn") as redis,
		):
			pending = fulfilment_queue.enqueue(supply_events.replan_affected, **options)

			def read_queue():
				self.assertFalse(any("FOR UPDATE SKIP LOCKED" in str(call.args[0]) for call in sql.call_args_list))
				self.assertEqual(fulfilment_queue.enqueue(supply_events.replan_affected, **options), pending)
				return [b"queued"]

			redis.return_value.pipeline.return_value.__enter__.return_value.execute.side_effect = read_queue
			args = dict(company=company, items=["ITEM-A"])
			self.assertEqual(fulfilment_queue._merge_supply_scans("first", "Administrator", args), [])
			self.assertEqual(args["items"], ["ITEM-A"])
