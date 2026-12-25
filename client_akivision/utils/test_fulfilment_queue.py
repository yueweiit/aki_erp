"""Transaction and queue admission checks using isolated database savepoints."""

import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import CallbackManager, add_to_date, now_datetime
from rq.job import JobStatus

from client_akivision.utils import fulfilment_queue, purchase_receiving_automation as receiving


class TestFulfilmentQueue(unittest.TestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("test_fulfilment_queue")
		self.callbacks = CallbackManager()
		self.addCleanup(fulfilment_queue._clear_pending)

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback(save_point="test_fulfilment_queue")

	def test_receipt_records_work_when_default_queue_is_full(self):
		receipt = SimpleNamespace(doctype=receiving.RECEIPT, name="TEST-FULFILMENT-RECEIPT",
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
			) as dispatch:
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

	def test_savepoint_rollback_removes_only_its_dispatch(self):
		with patch.object(frappe.db, "after_commit", self.callbacks), patch.object(frappe.db, "after_rollback", CallbackManager()):
			first = fulfilment_queue.enqueue(receiving.process, queue="short", doctype="Purchase Order", name="TEST-KEEP")
			frappe.db.savepoint("test_fulfilment_discard")
			fulfilment_queue.enqueue(receiving.process, queue="default", doctype="Purchase Order", name="TEST-DISCARD")
			frappe.db.rollback(save_point="test_fulfilment_discard")
			with patch.object(fulfilment_queue, "_dispatch") as dispatch:
				self.callbacks.run()
				dispatch.assert_called_once_with(first, "short", 0)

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
