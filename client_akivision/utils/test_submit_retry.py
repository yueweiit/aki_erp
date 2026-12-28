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
		self.state.local.message_log = ["Existing message"]
		self.state.local.cache = {}
		self.state.local.request_cache = {}
		self.state.local.aki_submit_retry_cleanup = None
		self.state.flags.currently_saving = []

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
		lock = self.state.cache.lock.return_value
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), "submitted"])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			self.assertEqual(submit_retry._retry(operation, lock_keys=("purchase",)), "submitted")
			self.state.cache.lock.assert_called_once_with(b"site|purchase", timeout=120, blocking_timeout=25)
			lock.acquire.assert_called_once()
			lock.release.assert_not_called()
			self.callbacks.run()
		lock.release.assert_called_once()

	def test_busy_item_does_not_keep_the_preceding_item_locked(self):
		events = []
		first = Mock()
		first.release.side_effect = lambda: events.append("release first")
		second = Mock()
		second.acquire.side_effect = [False, True]
		self.state.cache.lock.side_effect = (first, second)
		locks = []
		with patch.object(submit_retry, "frappe", self.state), patch.object(
			submit_retry, "sleep", side_effect=lambda _: events.append("wait")
		):
			self.assertTrue(submit_retry._acquire_gates(("a", "b"), locks))
		self.assertEqual(events, ["release first", "wait"])
		self.assertEqual(locks, [first, second])
		self.assertEqual(first.acquire.call_count, 2)
		second.acquire.assert_called_with(blocking=False)

	def test_redis_unavailability_keeps_database_retries(self):
		lock = self.state.cache.lock.return_value
		lock.acquire.side_effect = RedisError("unavailable")
		operation = Mock(side_effect=[frappe.QueryDeadlockError(), frappe.QueryDeadlockError(), "submitted"])
		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"):
			self.assertEqual(submit_retry._retry(operation, lock_keys=("purchase",)), "submitted")
		self.assertEqual(operation.call_count, 3)
		lock.acquire.assert_called_once()

	def test_purchase_retry_gate_releases_before_failing_enqueue_callback(self):
		self.state.db.after_rollback = CallbackManager()
		lock = self.state.cache.lock.return_value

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
		lock = self.state.cache.lock.return_value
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

	def test_planning_retry_takes_company_lock_before_native_submission(self):
		events = []
		self.state.get_doc.return_value = Mock(company="Company A", docstatus=0)
		self.state.get_doc.return_value.get.return_value = "demand"
		self.state.db.rollback.side_effect = lambda: (events.append("rollback"), self.callbacks.reset())

		def submit():
			events.append("submit")
			if events == ["submit"]:
				raise frappe.QueryDeadlockError()

		with patch.object(submit_retry, "frappe", self.state), patch.object(submit_retry, "sleep"), patch(
			"client_akivision.utils.supply_stock.lock_company", side_effect=events.append
		):
			for doctype in ("Sales Order", "Work Order", "Material Request"):
				with self.subTest(doctype=doctype):
					events.clear()
					before_retry = submit_retry._planning_lock({
						"doctype": doctype, "name": "Source", "company": "Company A",
						"custom_aki_plan_supply": 1, "custom_aki_supply_demand": "demand",
					})
					submit_retry._retry(submit, before_retry=before_retry)
					self.assertEqual(events, ["submit", "rollback", "rollback", "Company A", "submit"])

	def test_planning_retry_does_not_lock_an_unverified_company(self):
		source = Mock(company="Company B", docstatus=0)
		self.state.get_doc.return_value = source
		with patch.object(submit_retry, "frappe", self.state), patch(
			"client_akivision.utils.supply_stock.lock_company"
		) as company_lock:
			before_retry = submit_retry._planning_lock({
				"doctype": "Work Order", "name": "WO-1", "company": "Company A", "custom_aki_supply_demand": "demand",
			})
			before_retry()
			source.company = "Company A"
			source.has_permission.return_value = False
			before_retry()
		company_lock.assert_not_called()
