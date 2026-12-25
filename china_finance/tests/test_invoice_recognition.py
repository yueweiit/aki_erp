import unittest
from unittest.mock import MagicMock, Mock, patch

import frappe
from frappe.utils import CallbackManager, add_to_date, now_datetime
from redis.exceptions import ConnectionError as RedisConnectionError

from china_finance.services import invoice_recognition
from china_finance.services.invoice_recognition import normalize_recognition_result, validate_recognized_data


class TestInvoiceRecognition(unittest.TestCase):
	def test_normalize_recognition_result_keeps_supported_fields(self):
		data = normalize_recognition_result({
			"data": {
				"invoice_type": "增值税专用发票", "invoice_number": "12345678", "invoice_date": "2026-09-04",
				"seller_name": "销售方", "seller_tax_id": "91310000TEST", "currency": "CNY",
				"items": [{"item_name": "服务费", "net_amount": "100", "tax_rate": "6", "tax_amount": "6"}],
			}
		}, "进项")
		self.assertEqual(data["direction"], "进项")
		self.assertEqual(data["currency"], "CNY")
		self.assertEqual(data["items"][0]["net_amount"], 100.0)
		self.assertEqual(data["items"][0]["tax_amount"], 6.0)

	def test_validate_requires_invoice_header_and_items(self):
		warnings = validate_recognized_data({"items": [], "currency": "CNY"}, "进项")
		self.assertTrue(any("缺少必填字段" in warning for warning in warnings))
		self.assertIn("未识别到发票明细", warnings)

	def test_normalize_defaults_invoice_status_and_currency(self):
		data = normalize_recognition_result({"invoice_number": "A1", "items": []}, "销项")
		self.assertEqual(data["currency"], "CNY")
		self.assertEqual(data["invoice_status"], "蓝票")
		self.assertEqual(data["direction"], "销项")

	def test_normalize_ignores_provider_metadata(self):
		data = normalize_recognition_result({"request_id": "ocr-1", "warnings": ["review"], "data": {"invoice_number": "A1", "items": []}}, "进项")
		self.assertNotIn("request_id", data)
		self.assertNotIn("warnings", data)


class TestInvoiceRecognitionDispatch(unittest.TestCase):
	def setUp(self):
		self.doc = frappe._dict(name="OCR-QUEUE-TEST", status="Draft", source_file="/private/files/qa.pdf",
			company="TEST", owner=frappe.session.user, file_hash="test-only", direction="进项", check_permission=Mock())
		self.callbacks = CallbackManager()
		self.db = Mock(after_commit=self.callbacks, get_value=Mock(return_value=None), set_value=self.set_value)

	def set_value(self, doctype, name, field, value=None, **kwargs):
		if isinstance(field, dict):
			self.doc.update(field)
		else:
			self.doc[field] = value

	@patch.object(invoice_recognition, "_require_role")
	@patch.object(invoice_recognition, "_validate_file")
	@patch.object(invoice_recognition, "_get_settings", return_value=frappe._dict(invoice_recognition_enabled=1))
	def test_scheduled_recovery_after_failed_dispatch(self, *_):
		with patch.object(frappe, "db", self.db), patch.object(frappe, "get_doc", return_value=self.doc), patch.object(
			frappe.cache, "lock", return_value=MagicMock()
		), patch.object(invoice_recognition, "is_job_enqueued", return_value=False), patch.object(
			frappe, "enqueue", side_effect=[RedisConnectionError("queue down"), None]
		) as enqueue, patch.object(frappe, "get_all", side_effect=lambda dt, **kw: (
			[self.doc.name] if kw["filters"]["status"] == "Queued" else []
		)):
			self.assertEqual(invoice_recognition.recognize_invoice(self.doc.name)["status"], "Queued")
			enqueue.assert_not_called()
			self.callbacks.run()
			self.assertEqual(self.doc.status, "Queued")
			self.doc.next_queue_attempt = add_to_date(now_datetime(), minutes=-1)
			self.db.get_value.return_value = self.doc
			invoice_recognition.recover_recognition_queue()
			self.callbacks.run()
			self.assertEqual(enqueue.call_count, 2)
			enqueue.assert_called_with(invoice_recognition.run_invoice_recognition, queue="long",
				job_id=f"invoice-recognition:{self.doc.name}", deduplicate=True, name=self.doc.name,
				requested_by=self.doc.owner)

	@patch.object(invoice_recognition, "_require_role")
	@patch.object(invoice_recognition, "_validate_file")
	@patch.object(invoice_recognition, "_get_settings", return_value=frappe._dict(invoice_recognition_enabled=1))
	def test_two_jobs_claim_the_same_record_only_once(self, *_):
		self.doc.status = "Queued"
		self.doc.db_set = lambda field, value, **kwargs: self.doc.update({field: value})
		provider = Mock(name="provider")
		provider.recognize.return_value = {"data": {}}
		with patch.object(frappe, "db", self.db), patch.object(frappe, "get_doc", return_value=self.doc) as get_doc, patch.object(
			invoice_recognition, "get_provider", return_value=provider
		):
			invoice_recognition.run_invoice_recognition(self.doc.name)
			invoice_recognition.run_invoice_recognition(self.doc.name)
		get_doc.assert_called_with(invoice_recognition.RECOGNITION, self.doc.name, for_update=True)
		self.db.commit.assert_called_once()
		provider.recognize.assert_called_once()
		self.assertEqual(self.doc.status, "Needs Review")
