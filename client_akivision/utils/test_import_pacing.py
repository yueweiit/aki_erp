import unittest
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

from frappe.core.doctype.data_import import importer as native_import
from frappe.utils import CallbackManager, create_batch
from redis.exceptions import ConnectionError
from redis.sentinel import Sentinel
from rq.timeouts import JobTimeoutException

from client_akivision.utils import import_pacing


class TestImportPacing(unittest.TestCase):
	def setUp(self):
		self.now = 0.0
		self.waits = []
		self.queue = Mock()
		self.count = PropertyMock(return_value=3)
		type(self.queue).count = self.count
		clock = patch.object(import_pacing, "monotonic", side_effect=lambda: self.now)
		pause = patch.object(import_pacing, "sleep", side_effect=self.advance)
		self.addCleanup(clock.stop)
		self.addCleanup(pause.stop)
		clock.start()
		pause.start()

	def advance(self, seconds):
		self.now += seconds
		self.waits.append(seconds)

	def test_samples_shared_queue_at_most_twice_per_second_and_resumes(self):
		pacing = import_pacing.ImportPacing(self.queue, timeout=20, remaining=20)
		pacing.after_commit()
		pacing.after_commit()
		self.assertEqual(self.waits, [0.05, 0.05])
		self.count.assert_called_once_with()
		self.count.return_value = 2
		self.now = 0.5
		pacing.after_commit()
		self.assertEqual(self.count.call_count, 2)
		self.assertEqual(len(self.waits), 2)

	def test_redis_error_resumes_import_and_later_samples_can_pause_again(self):
		self.count.side_effect = [3, ConnectionError("queue offline"), 4]
		pacing = import_pacing.ImportPacing(self.queue, timeout=20, remaining=20)
		pacing.after_commit()
		self.now = 0.5
		pacing.after_commit()
		pacing.after_commit()
		self.assertEqual(self.waits, [0.05])
		self.now = 1
		pacing.after_commit()
		self.assertEqual(self.waits, [0.05, 0.05])

	def test_total_pause_uses_at_most_five_percent_of_job_timeout(self):
		pacing = import_pacing.ImportPacing(self.queue, timeout=2, remaining=2)
		for _ in range(10):
			pacing.after_commit()
		self.assertAlmostEqual(sum(self.waits), 0.1)
		self.assertTrue(all(0 < wait <= 0.05 for wait in self.waits))

	def test_failed_probes_also_use_the_budget(self):
		def time_out():
			self.now += 0.11
			raise ConnectionError("queue did not respond")

		self.count.side_effect = time_out
		pacing = import_pacing.ImportPacing(self.queue, timeout=10, remaining=10)
		for _ in range(8):
			pacing.after_commit()
			self.now += 0.5
		self.assertEqual(self.count.call_count, 4)
		self.assertAlmostEqual(pacing.pause_budget, 0.06)
		self.assertFalse(self.waits)

	def test_sentinel_probe_uses_separate_bounded_discovery_and_master_connections(self):
		sentinel = Sentinel([("localhost", 26379)], sentinel_kwargs={"username": "observer"})
		with sentinel.master_for("test", username="job-reader") as original, patch.object(
			import_pacing, "generate_qname", return_value="test:short",
		):
			with import_pacing._short_queue(original).connection as probe:
				master = probe.connection_pool
				node = master.sentinel_manager.sentinels[0].connection_pool
				self.assertIsNot(master, original.connection_pool)
				self.assertIsNot(master.sentinel_manager, sentinel)
				self.assertEqual(master.service_name, "test")
				for pool, username in ((master, "job-reader"), (node, "observer")):
					self.assertEqual(pool.connection_kwargs["username"], username)
					self.assertEqual(pool.connection_kwargs["socket_timeout"], 0.05)
					self.assertEqual(pool.connection_kwargs["socket_connect_timeout"], 0.05)
			self.assertIsNone(original.connection_pool.connection_kwargs.get("socket_timeout"))
			sentinel.sentinels[0].close()

	def test_import_near_timeout_does_not_wait(self):
		pacing = import_pacing.ImportPacing(self.queue, timeout=20, remaining=0.49)
		pacing.after_commit()
		self.count.assert_not_called()
		self.assertFalse(self.waits)

	def test_small_or_synchronous_import_does_not_read_queue(self):
		with patch.object(import_pacing, "get_current_job", return_value=None) as job:
			self.assertIsNone(import_pacing.for_job(99))
			job.assert_not_called()
			self.assertIsNone(import_pacing.for_job(100))
			job.assert_called_once_with()

	def test_restarted_import_uses_the_same_rq_pause_budget(self):
		job = SimpleNamespace(connection=self.queue.connection, timeout=2, started_at=None)
		with patch.object(import_pacing, "get_current_job", return_value=job), patch.object(
			import_pacing, "_short_queue", return_value=self.queue,
		) as short_queue:
			pacing = import_pacing.for_job(100)
			pacing.after_commit()
			self.assertIs(import_pacing.for_job(100), pacing)
		self.assertAlmostEqual(pacing.pause_budget, 0.05)
		short_queue.assert_called_once_with(job.connection)

	def test_native_import_yields_only_after_successful_commit(self):
		callbacks = CallbackManager()
		state = SimpleNamespace(
			local=SimpleNamespace(job=SimpleNamespace(method=import_pacing.NATIVE_JOB)),
			db=SimpleNamespace(after_commit=callbacks),
		)
		pacing = Mock()
		importer = SimpleNamespace(import_file=SimpleNamespace(data=range(100), get_payloads_for_import=lambda: [1, 2, 3, 4]),
			process_doc=Mock(side_effect=["ITEM-1", ValueError("validation"), "ITEM-2"]))
		with patch.object(import_pacing, "frappe", state), patch.object(
			import_pacing, "for_job", return_value=pacing,
		):
			self.assertIs(import_pacing.pace_native_rows(importer), importer)
			batches = create_batch(importer.import_file.get_payloads_for_import(), 2)
			first = next(batches)
			self.assertEqual(importer.process_doc(next(first)), "ITEM-1")
			pacing.after_commit.assert_not_called()
			callbacks.run()
			pacing.after_commit.assert_not_called()
			item = next(first)
			pacing.after_commit.assert_called_once()
			with self.assertRaises(ValueError):
				importer.process_doc(item)
			callbacks.run()
			second = next(batches)
			importer.process_doc(next(second))
			pacing.after_commit.assert_called_once()
			callbacks.reset()  # The importer rolled back writing its import log.
			callbacks.run()
			self.assertEqual(next(second), 4)
			pacing.after_commit.assert_called_once()

	def test_native_import_timeout_during_pacing_does_not_log_committed_row_as_failed(self):
		callbacks = CallbackManager()
		logs = []
		state = SimpleNamespace(
			local=SimpleNamespace(job=SimpleNamespace(method=import_pacing.NATIVE_JOB)),
			db=SimpleNamespace(after_commit=callbacks, commit=callbacks.run),
			conf=SimpleNamespace(data_import_batch_size=1),
			get_all=lambda *_a, **_kw: logs[:], utils=SimpleNamespace(create_batch=create_batch),
		)
		payloads = [SimpleNamespace(doc=SimpleNamespace(name=f"ITEM-{number}"), rows=[SimpleNamespace(row_number=number)])
			for number in (2, 3)]
		importer = SimpleNamespace(
			doctype="Item", console=False, data_import=Mock(name="import-test", status="Pending"),
			import_file=SimpleNamespace(data=range(100), get_payloads_for_import=lambda: payloads, get_warnings=list),
			process_doc=Mock(side_effect=lambda doc: doc), before_import=Mock(), after_import=Mock(), get_eta=Mock(),
		)
		pacing = Mock(after_commit=Mock(side_effect=JobTimeoutException))
		with (
			patch.object(import_pacing, "frappe", state), patch.object(import_pacing, "for_job", return_value=pacing),
			patch.object(native_import, "frappe", state),
			patch.object(native_import, "create_import_log", side_effect=lambda _task, _index, log: logs.append(log)),
		):
			import_pacing.pace_native_rows(importer)
			with self.assertRaises(JobTimeoutException):
				native_import.Importer.import_data(importer)
		self.assertEqual(logs, [{"success": True, "docname": "ITEM-2", "row_indexes": [2]}])
		importer.process_doc.__wrapped__.assert_called_once_with(payloads[0].doc)
