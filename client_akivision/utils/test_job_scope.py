"""Run on the disposable access site. No changes to responsibility settings or business records persist."""

import hashlib
import json
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import frappe
import frappe.handler
from frappe.core.doctype.file.file import File
from openpyxl import Workbook
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request, Response

from client_akivision.client_akivision.api import sales_import_history as archive, sales_register_export
from client_akivision.client_akivision.api import unified_sales_orders as orders
from client_akivision.client_akivision.api import unified_delivery_notes as deliveries
from client_akivision.client_akivision.report.realtime_inventory import realtime_inventory as inventory
from client_akivision.utils import access_policy as policy
from client_akivision.utils import amount_guard
from client_akivision.utils import job_profiles as jobs
from client_akivision.utils import job_scope, project_workbench, quality_work_orders, test_job_access
from client_akivision.utils.access_policy_inventory import visible_warehouse_names
from client_akivision.utils.test_access_policy import record


class TestJobScope(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		if frappe.local.site != "aki-access-qa.localhost":
			raise RuntimeError("Requires the disposable AKI access site")
		frappe.set_user("Administrator")
		cls.addClassCleanup(test_job_access.TestJobAccess.cleanup_site)
		cls.enterClassContext(patch.object(policy, "enabled", return_value=False))
		from client_akivision.utils import job_setup

		job_setup.ensure_profiles()
		job_setup._grant("Work Order", jobs.QUALITY_WORK_ORDER_READER, read=1)
		cls.prefix = p = "JOBS-" + uuid4().hex[:8] + "-"
		cls.company = p + "CO"
		record("Company", cls.company, company_name=cls.company, abbr=p[:8], default_currency="CNY",
			default_wip_warehouse=p+"WIP")
		cls.users = {name: test_job_access.TestJobAccess.user(name) for name in jobs.STANDARD}
		for i, user in enumerate(cls.users.values()):
			record("User Permission", p+str(i), user=user, allow="Company", for_value=cls.company,
				apply_to_all_doctypes=1)
			frappe.clear_cache(user=user)
		for i, wh in enumerate(("WIP", "FG", "OTHER")):
			record("Warehouse", p+wh, warehouse_name=p+wh, company=cls.company,
				lft=6000+2*i, rgt=6001+2*i, is_group=0, disabled=0)
			if wh != "OTHER":
				record("User Permission", p+wh, allow="Warehouse", user=cls.users[jobs.PRODUCTION],
					for_value=p+wh, apply_to_all_doctypes=1)
			for item in ("FIN", "RAW"):
				record("Bin", p+wh+item, warehouse=p+wh, item_code=p+item, actual_qty=2, stock_value=30)
		for item in ("FIN", "RAW"):
			record("Item", p+item, item_code=p+item, item_group=job_scope.FINISHED_GOODS_ITEM_GROUP if item=="FIN" else "Other",
				is_stock_item=1, is_sales_item=1, disabled=0)
		for name in jobs.SELLERS:
			record("Employee", p+name, user_id=cls.users[name], status="Active", company=cls.company)
			record("Sales Person", p+name, employee=p+name, enabled=1, is_group=0)
		for i, assigned in enumerate((jobs.SALES, jobs.LEAD, "other")):
			order = p+"SO"+str(i)
			record("Sales Order", order, company=cls.company, custom_sales_person=p+assigned)
			record("Delivery Note", p+"DN"+str(i), company=cls.company)
			record("Delivery Note Item", p+"ROW"+str(i), parent=p+"DN"+str(i), parenttype="Delivery Note",
				parentfield="items", against_sales_order=order)
		record("Delivery Note Item", p+"MIXED", parent=p+"DN2", parenttype="Delivery Note",
			parentfield="items", against_sales_order=p+"SO0")
		record("Sales Team", p+"TEAM", parent=p+"SO1", parenttype="Sales Order",
			parentfield="sales_team", sales_person=p+jobs.SALES)
		for i, specialist in enumerate((None, p+jobs.SALES)):
			record("Purchase Order", p+"PO"+str(i), company=cls.company, custom_procurement_specialist=specialist)
		record("Purchase Order", p+"HIDDEN", company="Other Company")
		record("Project", p+"PJ", project_name=p+"PJ", company=cls.company, custom_project_leader=cls.users[jobs.BUY],
			custom_progress_mode=project_workbench.MODE, custom_project_stage="进行中", status="Open")
		record("Project Progress Item", p+"NODE", parenttype="Project", parent=p+"PJ",
			parentfield="custom_project_progress_items", responsible_user=cls.users[jobs.SALES], status="待开始",
			subject="QA", weight=100, completion_rule="Manual", expected_end_date=frappe.utils.today())
		record("Project User", p+"MEMBER", parent=p+"PJ", parenttype="Project", parentfield="users",
			user=cls.users[jobs.ENGINEERING])
		for i, project in enumerate((p+"PJ", None)):
			record("Work Order", p+"WO"+str(i), project=project, company=cls.company, fg_warehouse=p+"FG",
				source_warehouse=p+"WIP", bom_no=p+"BOM"+str(i))
			record("BOM", p+"BOM"+str(i), company=cls.company)
		record("Work Order Item", p+"SUB", parent=p+"WO1", parenttype="Work Order", parentfield="required_items",
			source_warehouse=p+"OTHER")

	def setUp(self):
		frappe.db.savepoint("job_rules")
		for profile in (jobs.QUALITY, jobs.WAREHOUSE):
			self.addCleanup(frappe.clear_cache, user=self.users[profile])
		self.addCleanup(frappe.db.rollback, save_point="job_rules")
		self.addCleanup(frappe.set_user, "Administrator")

	def check_scope(self, profile, dt, *names):
		frappe.set_user(self.users[profile])
		filters = {"name": ["like", self.prefix+"%"]}
		seen = set(frappe.get_list(dt, filters=filters, pluck="name", limit_page_length=0))
		self.assertEqual(seen, {self.prefix+n for n in names}, (profile, dt))
		for name in frappe.get_all(dt, filters=filters, pluck="name"):
			self.assertEqual(bool(frappe.has_permission(dt, "read", doc=name)), name in seen, name)

	def _create_user_with_role(self, role, *profiles):
		profile = self.prefix + role
		record("Role Profile", profile, role_profile=profile)
		record("Has Role", profile, parent=profile, parenttype="Role Profile", parentfield="roles", role=role)
		return test_job_access.TestJobAccess.user(*profiles, profile)

	def test_sample_loan_company_handler_returns_and_attachments(self):
		from client_akivision.utils import sample_loan_access as samples

		p = self.prefix
		a, lead = self.users[jobs.SALES], self.users[jobs.LEAD]
		b = test_job_access.TestJobAccess.user(jobs.SALES)
		record("User Permission", p+"second", user=b, allow="Company", for_value=self.company,
			apply_to_all_doctypes=1)
		frappe.clear_cache(user=b)
		for dt in samples.LOANS:
			rt = dt+" Return"
			key = samples.RETURNS[rt][1]
			for suffix, handler in (("A", a), ("B", b), ("LEAD", lead), ("UNKNOWN", None), ("OTHER", a)):
				name = p+suffix
				company = self.company if suffix != "OTHER" else "Other Company"
				values = {"handled_by": handler} if dt == samples.OUT else {"loaned_by": handler}
				record(dt, name, company=company, owner=self.users[jobs.WAREHOUSE], **values)
				record(dt+" Item", name, parent=name, parenttype=dt, parentfield="items", qty=2)
				record(rt, name, company=company, owner=self.users[jobs.WAREHOUSE], **{key: name})
				record("File", name+dt, attached_to_doctype=dt, attached_to_name=name, is_private=1)
			record(rt, p+"CROSS", company=self.company, **{key: p+"OTHER"})
			record(rt, p+"ORPHAN", company=self.company, **{key: p+"MISSING"})
			for doctype in (dt, rt):
				for actor, expected in ((a, ["A"]), (b, ["B"]), (lead, ["A","B","LEAD","UNKNOWN"])):
					frappe.set_user(actor)
					visible = frappe.get_list(doctype, filters={"name": ["like", p+"%"]}, pluck="name")
					self.assertEqual(set(visible), {p+s for s in expected}, doctype)
					for suffix in ("A", "B", "LEAD", "UNKNOWN", "OTHER"):
						self.assertEqual(frappe.has_permission(doctype, "read", doc=p+suffix), suffix in expected)
						own = (suffix, actor) in (("A", a), ("B", b), ("LEAD", lead))
						for action in ("write", "submit"):
							self.assertEqual(frappe.has_permission(doctype, action, doc=p+suffix),
								own and dt == samples.OUT, (doctype, suffix, action))
					self.assertEqual(frappe.has_permission(doctype, "create"), dt == samples.OUT)
				frappe.set_user("Administrator")
			frappe.set_user(a)
			self.assertFalse(frappe.has_permission("File", "read", doc=p+"B"+dt))
			self.assertTrue(frappe.has_permission("File", "read", doc=p+"A"+dt))
			self.assertEqual(frappe.get_list("File", filters={"attached_to_doctype":dt,
				"name":["like",p+"%"]}, pluck="name"), [p+"A"+dt])
			frappe.set_user("Administrator")

	def test_sample_history_and_row_picker_during_amount_protection(self):
		from client_akivision.utils import sample_loan_access as samples

		def request(cmd, **args):
			req = Request.from_values(path=f"/api/method/{cmd}", method="POST")
			with (
				patch.object(frappe.local, "request", req, create=True),
				patch.object(frappe.local, "form_dict", frappe._dict(args)),
				patch.dict(frappe.flags),
				patch.object(amount_guard.policy, "enabled", return_value=True),
			):
				amount_guard.authorize()
				value = frappe.handler.execute_cmd(cmd)
				response = Response(frappe.as_json({"message": value}), mimetype="application/json")
				amount_guard.after_request(response, req)
				self.assertEqual(response.status_code, 200)
				return response.get_json()["message"]

		p = self.prefix
		seller, lead = self.users[jobs.SALES], self.users[jobs.LEAD]
		for rt, (dt, key) in samples.RETURNS.items():
			for name, actor in ((p+"A", seller), (p+"B", lead)):
				record(dt, name, company=self.company, loaned_by=actor, docstatus=1)
				record(dt+" Item", name, parent=name, parenttype=dt, parentfield="items",
					item_code=p+"FIN", docstatus=1, qty=3, returned=0)
				record(rt, name, company=self.company, docstatus=1, return_qty=1, **{key: name})
			frappe.set_user(seller)
			filters = json.dumps({"name": ["like", p+"%"]})
			handler = "handled_by" if dt == samples.OUT else "loaned_by"
			for loan, columns in ((dt, ["name", handler]), (rt, ["name", "return_qty"])):
				data = request("frappe.desk.reportview.get", doctype=loan, filters=filters,
					fields=json.dumps(columns))
				self.assertEqual([row[data["keys"].index("name")] for row in data["values"]], [p+"A"])
			frappe.set_user("Administrator")

		frappe.set_user(lead)
		child = samples.OUT+" Item"
		search = "frappe.desk.search.search_link"
		ui = "client_akivision.utils.sample_loan_ui."
		frappe.db.set_value("Warehouse", p+"FG", "custom_aki_is_sample_warehouse", 1)
		stores = request("client_akivision.utils.sample_loan_settings.get_sample_warehouses",
			company=self.company, include_away=0)
		self.assertEqual(stores["storages"], [p+"FG"])
		location = {"company": self.company, "warehouse": p+"FG"}
		items = request(search, doctype="Item", txt=p+"FIN", query=ui+"available_items",
			filters=json.dumps(location))
		self.assertEqual([row["value"] for row in items], [p+"FIN"])
		self.assertEqual(request(ui+"sample_numbers", item_code=p+"FIN", outward=1, **location), [])
		with self.assertRaises(frappe.PermissionError):
			request(ui+"row_details", doctype=child, name=p+"A", company=self.company)
		picker = dict(doctype=child, query="client_akivision.utils.sample_loan_ui.loan_rows",
			filters=json.dumps({"company": self.company}))
		self.assertEqual([row["value"] for row in request(search, txt="", **picker)], [p+"B"])
		self.assertEqual(request("frappe.client.validate_link_and_fetch", docname=p+"B", **picker)["name"], p+"B")
		for cmd, args in (
			("frappe.client.get_list", {"doctype": child}),
			(search, {"doctype": child, "txt": ""}),
			("frappe.client.validate_link_and_fetch", dict(picker, docname=p+"B", fields_to_fetch='["qty"]')),
			("frappe.desk.reportview.get", {"doctype": samples.OUT, "fields": '["handled_by.email as email"]'}),
			("frappe.client.get_list", {"doctype": samples.IN, "filters": '{"valuation_rate": 1}'}),
		):
			with self.subTest(cmd=cmd, args=args), self.assertRaises(frappe.PermissionError):
				request(cmd, **args)

	def test_sample_reader_alone_and_old_shares_cannot_expand_sales_access(self):
		from client_akivision.utils import job_shares, sample_loan_access as samples

		job_shares.install()
		user = self.users[jobs.SALES]
		unassigned = test_job_access.TestJobAccess.user(roles=(jobs.SAMPLE_READER,))
		name = self.prefix + "UNASSIGNED"
		record(samples.IN, name, company=self.company, loaned_by=self.users[jobs.LEAD])
		record("DocShare", name, share_doctype=samples.IN, share_name=name, user=user, read=1, write=1)
		for actor in (user, unassigned):
			frappe.set_user(actor)
			self.assertFalse(frappe.has_permission(samples.IN, "read", doc=name))
			self.assertFalse(frappe.get_list(samples.IN, filters={"name": name}))

	def test_sample_handler_legacy_rows_and_delegation(self):
		from client_akivision.utils import sample_loan_access as samples
		from client_akivision.utils.sample_loan_ui import loan_rows, row_details

		p = self.prefix
		a, b = self.users[jobs.SALES], self.users[jobs.LEAD]
		for suffix, header, rows in (("OWN", a, [a, ""]), ("ONLYROWS", None, [a,a]), ("MIXED", a, [a,b]),
			("TEXT", "QA", ["QA"]), ("BLANK", None, [None]), ("LEAD", b, [b])):
			record(samples.OUT, p+suffix, company=self.company, loaned_by=header, docstatus=1, status="Loaned")
			for idx, actor in enumerate(rows, 1):
				record(samples.OUT+" Item", p+suffix+str(idx), parent=p+suffix, parenttype=samples.OUT,
					parentfield="items", loaned_by=actor, idx=idx, item_code=p+"FIN", docstatus=1, qty=1, returned=0)
		self.check_scope(jobs.SALES, samples.OUT, "OWN", "ONLYROWS")
		rows = loan_rows(samples.OUT+" Item", "", "name", 0, 20, {"company":self.company})
		self.assertEqual({row[1] for row in rows}, {p+"OWN",p+"ONLYROWS"})
		with self.assertRaises(frappe.PermissionError):
			row_details(samples.OUT+" Item", p+"MIXED1", self.company, p+"MIXED")
		doc = frappe.get_doc(dict(doctype=samples.OUT, __islocal=1, company=self.company, items=[{"qty":1}]))
		doc.set_defaults()
		self.assertEqual((doc.handled_by, doc.items[0].loaned_by), (a, a))
		doc.handled_by = b
		with self.assertRaises(frappe.PermissionError):
			policy.validate(doc)
		frappe.set_user(b)
		choices = loan_rows(samples.OUT+" Item", "", "name", 0, 20, {"company":self.company})
		self.assertEqual({row[1] for row in choices}, {p+"LEAD"})
		with self.assertRaises(frappe.PermissionError):
			row_details(samples.OUT+" Item", p+"OWN1", self.company, p+"OWN")
		other = frappe.get_doc(samples.OUT, p+"OWN")
		other.handled_by = other.loaned_by = b
		for item in other.items:
			item.loaned_by = b
		with self.assertRaises(frappe.PermissionError):
			policy.validate(other)
		with self.assertRaises(frappe.PermissionError):
			policy.validate(frappe.get_doc(dict(doctype=samples.OUT+" Return", __islocal=1, company=self.company,
				sample_loan_out=p+"OWN")))
		frappe.set_user(self.users[jobs.WAREHOUSE])
		delegated = frappe.get_doc(dict(doctype=samples.OUT, company=self.company, handled_by=a, items=[{"qty":1}]))
		delegated.set_defaults()
		self.assertEqual(delegated.items[0].loaned_by,a)
		delegated.append("items", {"loaned_by": b})
		with self.assertRaises(frappe.ValidationError):
			delegated.set_defaults()
		# Changing the handler in Desk updates all displayed rows, but must not merge mixed historical handlers.
		frappe.db.set_value(samples.OUT, p+"MIXED", "docstatus", 0)
		draft = frappe.get_doc(samples.OUT, p+"MIXED")
		draft.load_doc_before_save()
		draft.handled_by = a
		for row in draft.items:
			row.loaned_by = a
		with self.assertRaises(frappe.ValidationError):
			draft.set_defaults()

	def test_orders_and_mixed_delivery(self):
		self.check_scope(jobs.SALES, "Sales Order", "SO0", "SO1")
		self.check_scope(jobs.SALES, "Delivery Note", "DN0", "DN1")
		self.check_scope(jobs.LEAD, "Sales Order", "SO0", "SO1", "SO2")
		self.assertFalse(frappe.has_permission("Sales Order", "write", doc=self.prefix+"SO0"))
		self.assertTrue(frappe.has_permission("Sales Order", "write", doc=self.prefix+"SO1"))
		self.check_scope(jobs.LEAD, "Delivery Note", "DN1")
		self.check_scope(jobs.BUY, "Purchase Order", "PO0", "PO1")

	def test_sales_lead_can_follow_company_deliveries_without_new_action_permissions(self):
		p = self.prefix
		frappe.db.set_value("Delivery Note", p+"DN0", {"docstatus": 1, "grand_total": 190391})
		frappe.db.set_value("Delivery Note Item", p+"ROW0", {"so_detail": p+"LINE", "qty": 3, "rate": 63463})
		record("Sales Order Item", p+"LINE", parent=p+"SO0", parenttype="Sales Order", parentfield="items",
			item_code=p+"FIN", qty=6, uom="Nos")
		record("Delivery Note", p+"DN-DIRECT", company=self.company)
		other = frappe.db.get_value("Company", {"name": ["!=", self.company]}, "name")
		record("Delivery Note", p+"DN-OTHER", company=other)
		frappe.set_user(self.users[jobs.LEAD])
		page = deliveries.get_deliveries(source="all", keyword=p)
		displayed = {row["number"]: row for row in page["rows"]}
		self.assertEqual(set(displayed), {p+"DN0", p+"DN1", p+"DN2", p+"DN-DIRECT"})
		self.assertEqual(page["total"], len(displayed))
		self.assertLessEqual(page["export_total"], 1)
		self.assertTrue(displayed[p+"DN0"]["read_only"])
		self.assertNotIn("read_only", displayed[p+"DN1"])
		self.assertNotIn(p+"DN0", [r["number"] for r in deliveries.get_deliveries(pending_only=1, keyword=p)["rows"]])
		for permission in ("read", "write", "submit", "export", "print"):
			self.assertFalse(frappe.has_permission("Delivery Note", permission, doc=p+"DN0"))
		export = deliveries._query_deliveries(source="formal", keyword=p, export_filters=[])
		self.assertEqual([r["number"] for r in export["rows"]], [p+"DN1"])
		detail = deliveries.get_delivery_detail(p+"DN0")
		self.assertEqual(detail["items"][0]["qty"], 3)
		self.assertNotIn("grand_total", detail)
		self.assertNotIn("rate", detail["items"][0])
		with self.assertRaises(frappe.PermissionError):
			deliveries.get_delivery_detail(p+"DN-OTHER")
		linked = deliveries.get_order_delivery_progress(sales_order=p+"SO0")["items"][0]["deliveries"]
		self.assertEqual(linked[0]["reference"], {"source": "formal", "number": p+"DN0", "read_only": True})
		self.assertEqual(linked[0]["qty"], 3)
		self._check_protected_delivery_request("get_delivery_detail", {"delivery_note": p+"DN0"}, detail)

		frappe.set_user(self.users[jobs.SALES])
		displayed = deliveries.get_deliveries(source="all", keyword=p)["rows"]
		self.assertEqual({row["number"] for row in displayed}, {p+"DN0", p+"DN1"})
		with self.assertRaises(frappe.PermissionError):
			deliveries.get_delivery_detail(p+"DN-DIRECT")

	def test_sales_lead_delivery_archive_projects_permitted_company_rows_and_links(self):
		company = self.company
		lead = test_job_access.TestJobAccess.user(jobs.LEAD, jobs.SALES)
		finance_lead = test_job_access.TestJobAccess.user(jobs.LEAD, jobs.FINANCE)
		archive_manager = self._create_user_with_role("System Manager", jobs.LEAD, jobs.FINANCE)
		record("Employee", self.prefix+"DELIVERY-LEAD", user_id=lead, status="Active", company=company)
		for i, user in enumerate((finance_lead, archive_manager)):
			record("User Permission", self.prefix+"ARCHIVE"+str(i), user=user, allow="Company",
				for_value=company, apply_to_all_doctypes=1)
			frappe.clear_cache(user=user)
		other = frappe.db.get_value("Company", {"name": ["!=", company]}, "name")
		order_headers = ["公司", "客户名称", "客户订单号", "原订单编号", "订单日期", "产品代码", "数量", "单位"]
		delivery_headers = ["公司", "公司 [company]", "客户名称", "客户订单号", "原送货单号", "送货日期",
			"产品代码", "数量", "单位", "含税单价", "采购备注"]
		item = self.prefix+"FIN"
		order_rows = [[company, "Archive Buyer", "HIST-PO", "HIST-ORDER", "2026-11-01", item, 8, "Nos"]]
		delivery_rows = [
			[company, None, "Archive Buyer", "HIST-PO", "HIST-DN", "2026-11-02", item, 2, "Nos", 67891, "PRIVATE"],
			[other, None, "Archive Buyer", "HIST-PO", "OTHER-DN", "2026-11-02", item, 1, "Nos", 67892, "PRIVATE"],
			[company, other, "Archive Buyer", "HIST-PO", "MIXED-DN", "2026-11-02", item, 1, "Nos", 67893, "PRIVATE"],
		]
		with tempfile.TemporaryDirectory() as private:
			tasks, states = {}, {}
			for dt, headers, rows in (("Sales Order", order_headers, order_rows), ("Delivery Note", delivery_headers, delivery_rows)):
				book = Workbook()
				book.active.append(headers)
				for row in rows:
					book.active.append(row)
				snapshot = uuid4().hex
				path = Path(private)/f"{snapshot}.xlsx"
				book.save(path)
				book.close()
				state = {"snapshot": snapshot, "file_name": dt+".xlsx", "source_hash": hashlib.sha256(path.read_bytes()).hexdigest()}
				task = record("Data Import", self.prefix+dt, reference_doctype=dt, import_type="Insert New Records",
					owner="Administrator", template_options=json.dumps({archive.KEY: state}))
				states[dt] = state
				tasks[(frappe.local.site, task.name)] = dt
			with (
				patch.dict(archive.staging.TASKS, tasks, clear=True),
				patch.object(archive, "_snapshot_path", side_effect=lambda key: Path(private)/f"{key}.xlsx"),
			):
				frappe.set_user(lead)
				self.assertIsNone(archive.get_list_history_source("Delivery Note"))
				page = deliveries.get_deliveries(source="archive")
				self.assertEqual(page["total"], 1)
				self.assertNotIn("data_import", page["history_source"])
				row, = page["rows"]
				self.assertEqual(row["original_number"], "HIST-DN")
				self.assertEqual(row["items"][0]["qty"], 2)
				self.assertEqual(row["items"][0]["order"]["number"], "HIST-ORDER")
				for keyword in ("OTHER-DN", "MIXED-DN", "PRIVATE", "67891"):
					self.assertEqual(deliveries.get_deliveries(source="archive", keyword=keyword)["total"], 0)
				delivery_args = {"row": 2, "source_hash": states["Delivery Note"]["source_hash"]}
				detail = deliveries.get_archived_delivery(**delivery_args)
				self.assertIsNone(detail["data_import"])
				self.assertFalse({"含税单价", "采购备注"} & set(detail["columns"]))
				self.assertIn("数量", detail["columns"])
				self._check_protected_delivery_request("get_archived_delivery", delivery_args, detail)
				progress = deliveries.get_order_delivery_progress(row=2, source_hash=states["Sales Order"]["source_hash"])
				self.assertEqual(progress["items"][0]["matched_qty"], 2)
				self.assertEqual(progress["items"][0]["deliveries"][0]["reference"]["number"], "HIST-DN")
				sale, = orders.get_orders(source="archive")["rows"]
				self.assertEqual(sale["items"][0]["delivery_progress"]["matched_qty"], 2)
				for row_number in (3, 4):
					with self.assertRaises((frappe.DoesNotExistError, frappe.PermissionError)):
						deliveries.get_archived_delivery(row_number, delivery_args["source_hash"])
				with self.assertRaises(frappe.PermissionError):
					archive.download_source(self.prefix+"Delivery Note")

				frappe.set_user(finance_lead)
				self.assertIsNone(archive.get_list_history_source(deliveries.DOCTYPE))
				finance_row, = deliveries.get_deliveries(source="archive")["rows"]
				self.assertEqual(finance_row["original_number"], "HIST-DN")
				self.assertEqual(finance_row["items"][0]["order"]["number"], "HIST-ORDER")
				finance_detail = deliveries.get_archived_delivery(**delivery_args)
				self.assertIsNone(finance_detail["data_import"])
				self.assertNotIn("含税单价", finance_detail["columns"])

				frappe.set_user(archive_manager)
				full_page = deliveries.get_deliveries(source="archive")
				self.assertEqual(full_page["total"], 1)
				self.assertEqual(full_page["history_source"]["data_import"], self.prefix+"Delivery Note")
				exported = sales_register_export._register(deliveries.DOCTYPE, {"source": "archive"}, None, "view")
				self.assertEqual([row["original_number"] for row in exported["rows"]], ["HIST-DN"])

				frappe.set_user(lead)
				fields = set(deliveries.get_permitted_fields("Delivery Note")) - {"company"}
				with patch.object(deliveries, "get_permitted_fields", return_value=fields):
					unfiltered, = deliveries.get_deliveries(source="archive")["rows"]
					self.assertNotIn("company", unfiltered)
					self.assertEqual(deliveries.get_deliveries(source="archive", company=company)["total"], 0)

				frappe.set_user(self.users[jobs.SALES])
				self.assertEqual(deliveries.get_deliveries(source="archive")["total"], 0)
				with self.assertRaises(frappe.PermissionError):
					deliveries.get_archived_delivery(**delivery_args)

				frappe.set_user("Administrator")
				self._grant_warehouse(lead)
				frappe.set_user(lead)
				self.assertEqual(deliveries.get_deliveries(source="archive")["total"], 0)
				with self.assertRaises(frappe.PermissionError):
					deliveries.get_archived_delivery(**delivery_args)

	def test_sales_lead_delivery_overview_respects_child_warehouse_permissions(self):
		p = self.prefix
		lead = test_job_access.TestJobAccess.user(jobs.LEAD)
		employee = p+"WAREHOUSE-LEAD"
		record("Employee", employee, user_id=lead, status="Active", company=self.company)
		record("Sales Person", employee, employee=employee, enabled=1, is_group=0)
		frappe.db.set_value("Sales Order", p+"SO1", "custom_sales_person", employee)
		for row, warehouse in (("ROW0", "FG"), ("ROW1", "OTHER"), ("ROW2", "FG"), ("MIXED", "OTHER")):
			frappe.db.set_value(deliveries.ITEM_DOCTYPE, p+row, "warehouse", p+warehouse)
		record("User Permission", p+"DELIVERY-WAREHOUSE", user=lead, allow="Warehouse", for_value=p+"FG",
			apply_to_all_doctypes=0, applicable_for=deliveries.DOCTYPE)
		frappe.clear_cache(user=lead)
		frappe.set_user(lead)
		self.assertTrue(frappe.permissions.has_user_permission(frappe.get_doc(deliveries.DOCTYPE, p+"DN0")))
		self.assertFalse(frappe.permissions.has_user_permission(frappe.get_doc(deliveries.DOCTYPE, p+"DN2")))
		page = deliveries.get_deliveries(source="all", keyword=p)
		self.assertEqual(page["total"], 1)
		self.assertEqual([row["number"] for row in page["rows"]], [p+"DN0"])
		self.assertEqual(deliveries.get_delivery_detail(p+"DN0")["number"], p+"DN0")
		with self.assertRaises(frappe.PermissionError):
			deliveries.get_delivery_detail(p+"DN2")

	def test_formal_delivery_export_stays_available_when_archive_cannot_be_read(self):
		p = self.prefix
		exporter = self._create_user_with_role("Delivery User", jobs.LEAD)
		person = p+"DELIVERY-EXPORT"
		record("Employee", person, user_id=exporter, status="Active", company=self.company)
		record("Sales Person", person, employee=person, enabled=1, is_group=0)
		frappe.db.set_value("Sales Order", p+"SO1", "custom_sales_person", person)
		frappe.set_user(self.users[jobs.LEAD])
		with patch.object(deliveries, "_available_archive", return_value=(None, None, True)) as read:
			self.assertEqual(deliveries.get_deliveries(source="all", keyword=p)["export_total"], 0)
			frappe.set_user(exporter)
			display = deliveries.get_deliveries(source="all", keyword=p)
			self.assertTrue(display["history_unavailable"])
			self.assertGreater(display["total"], 1)
			self.assertEqual(display["export_total"], 1)
			self.assertEqual(display["export_source"], "formal")
			filters = {"source": display["export_source"], "keyword": p}
			for purpose in ("view", "update"):
				with self.subTest(purpose=purpose):
					result = sales_register_export._register(deliveries.DOCTYPE, filters, None, purpose)
					self.assertEqual([row["number"] for row in result["rows"]], [p+"DN1"])
			self.assertEqual(read.call_count, 2)
			with self.assertRaises(frappe.ValidationError):
				sales_register_export._register(deliveries.DOCTYPE, {"source": "all", "keyword": p}, None, "view")

	def _check_protected_delivery_request(self, method, args, expected):
		cmd = f"{deliveries.__name__}.{method}"
		request = Request(EnvironBuilder(path=f"/api/method/{cmd}").get_environ())
		with (
			patch.object(frappe.local, "request", request, create=True),
			patch.object(frappe.local, "form_dict", frappe._dict(args)),
			patch.dict(frappe.flags),
			patch.object(orders.amount_protection, "enabled", return_value=True),
		):
			amount_guard.authorize()
			response = Response(frappe.as_json({"message": frappe.handler.execute_cmd(cmd)}),
				mimetype="application/json")
			amount_guard.after_request(response, request)
			self.assertEqual(response.status_code, 200)
			self.assertEqual(response.get_json()["message"], json.loads(frappe.as_json(expected)))

	def test_sales_leads_can_read_scoped_archived_orders_without_import_permission(self):
		frappe.set_user("Administrator")
		lead_and_seller = test_job_access.TestJobAccess.user(jobs.LEAD, jobs.SALES)
		record("Employee", self.prefix+"ARCHIVE-LEAD", user_id=lead_and_seller, status="Active", company=self.company)
		other = frappe.db.get_value("Company", {"name": ["!=", self.company]}, "name")
		self.assertTrue(other)
		book = Workbook()
		book.active.append([
			"编号", "公司", "公司 [company]", "客户名称", "客户订单号", "订单日期",
			"货物名称", "数量", "含税单价", "含税总计", "币种", "采购成本", "明细不含税金额", "明细税额",
		])
		for index, (company, second_company) in enumerate((
			(self.company, None), (other, None), (self.company, other), (None, None),
		), 1):
			book.active.append([
				f"ARCHIVE-{index}", company, second_company, "Archive customer", f"PO-ARCHIVE-{index}",
				"2024-04-25", "Archive lens", 2, 35, 70, "CNY", "COST-PRIVATE", "62.17", "7.83",
			])
		book.active.append([
			"ARCHIVE-1", None, None, "Archive customer", "PO-ARCHIVE-1", "2024-04-25",
			"Included sleeve", 1, 0, None, "CNY", None, 0, 0,
		])
		with BytesIO() as output:
			book.save(output)
			content = output.getvalue()
		book.close()
		digest = hashlib.sha256(content).hexdigest()
		state = {"snapshot": "a"*32, "file_name": "Archive.xlsx", "source_hash": digest}
		task = record("Data Import", self.prefix+"ARCHIVE", reference_doctype="Sales Order",
			import_type="Insert New Records", owner="Administrator", template_options=json.dumps({archive.KEY: state}))
		with tempfile.TemporaryDirectory() as private:
			snapshot = Path(private)/"Archive.xlsx"
			snapshot.write_bytes(content)
			with (
				patch.dict(archive.staging.TASKS, {(frappe.local.site, task.name): "Sales Order"}, clear=True),
				patch.object(archive, "_snapshot_path", return_value=snapshot),
			):
				for user in (self.users[jobs.LEAD], lead_and_seller):
					frappe.set_user(user)
					self.assertIsNone(archive.get_list_history_source("Sales Order"))
					page = orders.get_orders(company=self.company)
					archived, = (r for r in page["rows"] if r["source"] == "archive")
					self.assertEqual(page["total"], 4)
					self.assertEqual(archived["number"], "ARCHIVE-1")
					self.assertEqual(archived["amount"], 70)
					self.assertEqual(len(archived["items"]), 2)
					self.assertEqual(archived["items"][0]["unit_price"], 35)
					self.assertEqual(orders.get_orders(source="archive", keyword="PO-ARCHIVE-1")["total"], 1)
					self.assertEqual(orders.get_orders(source="archive", keyword="COST-PRIVATE")["total"], 0)
					detail = orders.get_archived_order(2, digest)
					self.assertIsNone(detail["data_import"])
					self.assertEqual([row["row"] for row in detail["rows"]], [2, 6])
					self.assertNotIn("采购成本", detail["columns"])
					self.assertNotIn("COST-PRIVATE", detail["rows"][0]["values"])
					with self.assertRaises(frappe.PermissionError):
						archive.download_source(task.name)
					with self.assertRaises(frappe.ValidationError):
						orders.get_archived_order(2, "stale")
					for row in (3, 4, 5):
						with self.assertRaises(frappe.PermissionError):
							orders.get_archived_order(row, digest)

				native_fields = orders.get_permitted_fields

				def restricted_fields(doctype, *args, **kwargs):
					fields = native_fields(doctype, *args, **kwargs)
					if doctype == orders.ITEM_DOCTYPE:
						return set(fields) - {"qty", "net_amount", "tax_amount"}
					return fields

				with patch.object(orders, "get_permitted_fields", side_effect=restricted_fields):
					result, = orders.get_orders(source="archive")["rows"]
					self.assertTrue(all(item["qty"] is None for item in result["items"]))
					self.assertEqual(result["amount"], 70)
					self.assertEqual(result["items"][0]["unit_price"], 35)
					self.assertEqual(orders.get_orders(source="archive", keyword="62.17")["total"], 0)
					columns = orders.get_archived_order(2, digest)["columns"]
					self.assertFalse({"数量", "明细不含税金额", "明细税额"} & set(columns))

				with patch.object(orders.amount_protection, "allowed", return_value=False):
					protected = orders.get_orders(source="archive")["rows"][0]
					self.assertIsNone(protected["amount"])
					self.assertNotIn("unit_price", protected["items"][0])
					self.assertNotIn("含税单价", orders.get_archived_order(2, digest)["columns"])

				self._check_protected_archive_request(2, digest, other)
				frappe.set_user("Administrator")
				self._check_protected_archive_request(2, digest, other)
				self._check_protected_archive_request(4, digest, other, company_verified=False)

				frappe.set_user(self.users[jobs.SALES])
				self.assertEqual(orders.get_orders(source="archive")["total"], 0)
				with self.assertRaises(frappe.PermissionError):
					orders.get_archived_order(2, digest)

				frappe.set_user("Administrator")
				# A permissible company cannot stand in for a native restriction on a child link.
				record("User Permission", self.prefix+"LEAD-ITEM", user=lead_and_seller, allow="Item",
					for_value=self.prefix+"FIN", apply_to_all_doctypes=1)
				frappe.clear_cache(user=lead_and_seller)
				frappe.set_user(lead_and_seller)
				self.assertEqual(orders.get_orders(source="archive")["total"], 0)

				frappe.set_user("Administrator")
				attachment = record("File", self.prefix+"ARCHIVE-FILE", file_name="Archive.xlsx",
					file_url="/private/files/QA.xlsx", is_private=1, attached_to_doctype="Data Import",
					attached_to_name=task.name, owner="Administrator")
				legacy = {"attachment": attachment.name, "source_hash": digest}
				frappe.db.set_value("Data Import", task.name, "template_options", json.dumps({archive.KEY: legacy}))
				frappe.set_user(self.users[jobs.LEAD])
				with patch.object(File, "get_content", return_value=content) as read_file:
					self.assertEqual(orders.get_orders(source="archive")["total"], 1)
					self.assertEqual(orders.get_archived_order(2, digest)["file_name"], "Archive.xlsx")
					read_file.assert_called_with(encodings=())
					frappe.set_user("Administrator")
					frappe.db.set_value("File", attachment.name, "attached_to_name", "Another import")
					frappe.set_user(self.users[jobs.LEAD])
					self.assertEqual(orders.get_orders(source="archive")["total"], 0)
					with self.assertRaises(frappe.PermissionError):
						orders.get_archived_order(2, digest)

	def _check_protected_archive_request(self, row, digest, other_company, *, company_verified=True):
		cmd = amount_guard.ARCHIVED_ORDER
		request = Request(EnvironBuilder(path=f"/api/method/{cmd}").get_environ())
		for company in (other_company, self.company):
			with (
				patch.object(frappe.local, "request", request, create=True),
				patch.object(frappe.local, "form_dict", frappe._dict(row=row, source_hash=digest)),
				patch.dict(frappe.flags),
				patch.object(orders.amount_protection, "enabled", return_value=True),
				patch.object(orders.amount_protection, "grants", return_value={company: {"sales"}}),
			):
				amount_guard.authorize()
				detail = frappe.handler.execute_cmd(cmd)
				response = Response(frappe.as_json({"message": detail}), mimetype="application/json")
				amount_guard.after_request(response, request)
				self.assertEqual(response.status_code, 200)
				detail = response.get_json()["message"]
				self.assertIsNone(detail["data_import"])
				self.assertNotIn("采购成本", detail["columns"])
				self.assertEqual("含税单价" in detail["columns"], company_verified and company == self.company)

	def _grant_warehouse(self, user):
		record("User Permission", self.prefix+"GRANT"+uuid4().hex[:6], allow="Warehouse",
			user=user, for_value=self.prefix+"FG", apply_to_all_doctypes=1)
		frappe.clear_cache(user=user)

	def _stock_document(self, dt):
		p = self.prefix
		source, link, detail, party = job_scope.WAREHOUSE_SOURCES[dt]
		order = p + source
		if party == "supplier":
			record("Supplier", p+party, supplier_name=p+party)
		record(source, order, company=self.company, docstatus=1, project=p+"PJ", **{party: p+party})
		record(source+" Item", order+"-1", parenttype=source, parent=order, parentfield="items",
			warehouse=p+"FG", item_code=p+"FIN", docstatus=1)
		record(dt, p+dt, company=self.company, project=p+"PJ", **{party: p+party})
		record(dt+" Item", p+dt+"-1", parenttype=dt, parent=p+dt, parentfield="items",
			warehouse=p+"FG", item_code=p+"FIN", project=p+"PJ", **{link: order, detail: order+"-1"})
		return frappe.get_doc(dt, p+dt)

	def test_stock_operator_can_carry_forward_only_source_projects(self):
		p = self.prefix
		user = self.users[jobs.WAREHOUSE]
		self._grant_warehouse(user)
		record("Project", p+"OTHER", project_name=p+"OTHER", company=self.company)
		docs = [self._stock_document(dt) for dt in job_scope.WAREHOUSE_SOURCES]
		frappe.set_user(user)
		self.assertFalse(frappe.has_permission("Project", "read", doc=p+"PJ"))
		for doc in docs:
			source, link, detail, party = job_scope.WAREHOUSE_SOURCES[doc.doctype]
			self.assertTrue(frappe.has_permission(doc.doctype, "write", doc=doc))
			for event in ("validate", "before_submit", "before_cancel"):
				policy.validate(doc, event)
			row = doc.items[0]
			for target, key, value in [
				(doc, "project", p+"OTHER"), (row, "project", p+"OTHER"), (row, detail, "missing"),
				(row, link, "missing"), (row, "item_code", p+"RAW"), (row, "warehouse", p+"OTHER"),
				(doc, party, "other"), (doc, "company", "Other Company"),
			]:
				with self.subTest(doctype=doc.doctype, field=key):
					old = target.get(key)
					target.set(key, value)
					with self.assertRaises(frappe.PermissionError):
						policy.validate(doc)
					target.set(key, old)
			frappe.db.set_value(source, p+source, "project", "")
			with self.assertRaises(frappe.PermissionError):
				policy.validate(doc)
			frappe.db.set_value(source+" Item", p+source+"-1", "project", p+"PJ")
			policy.validate(doc)

	def test_production_can_track_unassigned_shortage_only_with_complete_authorized_sources(self):
		p = self.prefix
		for i in range(6):
			mr = p+"REQ"+str(i)
			record("Material Request", mr, company=self.company, material_request_type="Purchase",
				custom_production_shortage_request=int(i != 4), docstatus=1)
			record("Material Request Item", mr+"-1", parenttype="Material Request", parent=mr, parentfield="items",
				item_code=p+"RAW", warehouse=p+"OTHER" if i == 5 else None, docstatus=1)
			if i == 1:
				continue
			for j in range(2 if i == 2 else 1):
				work = p+"WO1" if i == 3 else p+"WO0"
				record("Material Request Source Detail", mr+"-s"+str(j), parenttype="Material Request",
					parent=mr, parentfield="custom_shortage_source_allocations", source_doctype="Work Order",
					work_order=work, source_name=work, warehouse=p+"OTHER" if j else p+"FG", item_code=p+"RAW", qty=2)
		self.check_scope(jobs.PRODUCTION, "Material Request", "REQ0")
		self.assertFalse(policy.matches("Material Request", p+"REQ0", ptype="write"))
		self.check_scope(jobs.BUY, "Material Request", *("REQ"+str(i) for i in range(6)))

	def test_warehouse_plus_sales_can_dispatch_another_sellers_delivery_in_authorized_warehouse(self):
		from werkzeug.wrappers import Response

		from client_akivision.client_akivision.api.unified_delivery_notes import get_deliveries
		from client_akivision.utils import access_policy_output as output
		from client_akivision.utils.customer_reconciliation_pdf import reconciliation_documents

		doc = self._stock_document("Delivery Note")
		user = test_job_access.TestJobAccess.user(jobs.WAREHOUSE, jobs.SALES)
		self._grant_warehouse(user)
		record("User Permission", self.prefix+"COWH", user=user, allow="Company",
			for_value=self.company, apply_to_all_doctypes=1)
		record("Employee", self.prefix+"MIXEMP", user_id=user, status="Active", company=self.company)
		record("Sales Person", self.prefix+"MIXSP", employee=self.prefix+"MIXEMP", enabled=1, is_group=0)
		frappe.db.set_value("Delivery Note", doc.name, "grand_total", 100)
		frappe.db.set_value("Delivery Note Item", doc.items[0].name, "rate", 50)
		doc.reload()
		frappe.clear_cache(user=user)
		frappe.set_user(user)
		order = doc.items[0].against_sales_order
		self.assertFalse(policy.matches("Sales Order", order, user, "write"))
		self.assertTrue(frappe.has_permission("Delivery Note", "write", doc=doc))
		policy.validate(doc)
		query = {"name": doc.name}
		dispatched = get_deliveries(company=self.company)["rows"]
		self.assertEqual([row["number"] for row in dispatched], [doc.name])
		self.assertNotIn("rate", dispatched[0]["items"][0])
		self.assertNotIn("grand_total", dispatched[0])
		self.assertFalse(frappe.get_list("Delivery Note", filters=query, fields=["name", "grand_total"]))
		self.assertFalse(frappe.get_list("Sales Order", filters={"name": order}, fields=["name", "grand_total"]))
		self.assertNotIn(7, doc.get_permlevel_access("write"))
		with self.assertRaises(frappe.PermissionError):
			reconciliation_documents("Delivery Note", [doc.name])
		response = Response(frappe.as_json({"docs": [doc.as_dict()]}), mimetype="application/json")
		output.after_request(response)
		data = response.get_json()["docs"][0]
		self.assertNotIn("grand_total", data)
		self.assertNotIn("rate", data["items"][0])
		self.assertEqual(data["items"][0]["warehouse"], self.prefix+"FG")
		print_doc = frappe.get_doc(doc.doctype, doc.name)
		output.before_print(print_doc)
		self.assertIsNone(print_doc.items[0].rate)
		print_doc.reload()
		print_doc.apply_fieldlevel_read_permissions()
		self.assertIsNone(print_doc.get("grand_total"))
		self.assertIsNone(print_doc.items[0].get("rate"))
		doc.items[0].warehouse = self.prefix+"OTHER"
		with self.assertRaises(frappe.PermissionError):
			policy.validate(doc)
		doc.items[0].warehouse = self.prefix+"FG"
		frappe.db.set_value("Sales Order", self.prefix+"SO0", "custom_sales_person", self.prefix+"MIXSP")
		doc.items[0].against_sales_order = self.prefix+"SO0"
		with self.assertRaises(frappe.PermissionError):
			policy.validate(doc)
		doc.items[0].against_sales_order = order
		frappe.db.set_value("Sales Order", order, "custom_sales_person", self.prefix+"MIXSP")
		policy.validate(doc)
		self.assertIn(7, doc.get_permlevel_access("read"))
		self.assertEqual(frappe.get_list("Delivery Note", filters=query, pluck="grand_total"), [100])
		doc.apply_fieldlevel_read_permissions()
		self.assertEqual(doc.items[0].rate, 50)

	def test_supplier_quote_restricted_across_output_paths(self):
		from werkzeug.wrappers import Response

		from client_akivision.utils import access_policy_output as output
		from client_akivision.utils import inventory_navigation

		p = self.prefix
		record("Supplier", p+"SUP", supplier_name=p+"SUP")
		record("Supplier Quotation", p+"QUOTE", supplier=p+"SUP", company=self.company, grand_total=50)
		record("Supplier Quotation Item", p+"QI", parenttype="Supplier Quotation", parent=p+"QUOTE",
			parentfield="items", rate=25, qty=2, amount=50)
		self.check_scope(jobs.BUY, "Supplier Quotation", "QUOTE")
		self.check_scope(jobs.WAREHOUSE, "Supplier Quotation")
		boot = frappe._dict(user=frappe._dict(can_read=["Supplier Quotation"]))
		inventory_navigation._apply_job_rules(boot)
		self.assertNotIn("Supplier Quotation", boot.user.can_read)
		doc = frappe.get_doc("Supplier Quotation", p+"QUOTE")
		response = Response(frappe.as_json({"docs": [doc.as_dict()]}), mimetype="application/json")
		output.after_request(response)
		data = response.get_json()["docs"][0]
		self.assertNotIn("grand_total", data)
		self.assertNotIn("rate", data["items"][0])
		output.before_print(doc)
		self.assertIsNone(doc.grand_total)
		self.assertIsNone(doc.items[0].rate)
		fields = output.export_fields({"Supplier Quotation Item": ["qty", "rate", "amount"]}, "Supplier Quotation")
		self.assertEqual(fields["Supplier Quotation Item"], ["qty"])
		frappe.set_user(self.users[jobs.BUY])
		doc.reload()
		output.before_print(doc)
		self.assertEqual(doc.items[0].rate, 25)
		self.assertEqual(doc.grand_total, 50)

	def test_old_shares_do_not_override_current_job_or_change_stored_grants(self):
		from client_akivision.utils import job_shares

		p = self.prefix
		user = self.users[jobs.SALES]
		job_shares.install()
		for i, target in enumerate((user, None)):
			record("DocShare", p+"SHARE"+str(i), share_doctype="Sales Order", share_name=p+"SO2",
				user=target, everyone=int(not target), read=1, write=1)
		record("DocShare", p+"OTHER", share_doctype="Note", share_name=p+"NOTE", user=user, read=1)
		self.check_scope(jobs.SALES, "Sales Order", "SO0", "SO1")
		self.assertFalse(frappe.has_permission("Sales Order", "write", doc=p+"SO2"))
		self.assertFalse(frappe.share.get_shared("Sales Order", user, rights=["write"], limit=1))
		self.assertIn(p+"SO2", frappe.share.get_shared("Sales Order", "Administrator"))
		self.assertIn(p+"NOTE", frappe.share.get_shared("Note", user))
		self.assertEqual(frappe.db.count("DocShare", {"share_name": p+"SO2"}), 2)

	def test_job_change_takes_effect_on_preexisting_shares_immediately(self):
		p = self.prefix
		user = test_job_access.TestJobAccess.user(roles=("Projects User",))
		record("DocShare", p+"MOVE", share_doctype="Sales Order", share_name=p+"SO2", user=user, read=1)
		self.assertFalse(jobs.assigned(user))
		self.assertTrue(frappe.has_permission("Sales Order", "read", user=user, doc=p+"SO2"))
		account = frappe.get_doc("User", user)
		account.append("role_profiles", {"role_profile": jobs.PROJECTS})
		account.save()
		self.assertEqual(jobs.assigned(user), {jobs.PROJECTS})
		self.assertFalse(frappe.has_permission("Sales Order", "read", user=user, doc=p+"SO2"))
		self.assertTrue(frappe.db.exists("DocShare", p+"MOVE"))

	def test_projects_and_production(self):
		for name in (jobs.BUY, jobs.SALES, jobs.ENGINEERING):
			self.check_scope(name, "Project", "PJ")
			self.assertEqual(bool(frappe.has_permission("Project", "write", doc=self.prefix+"PJ")), name==jobs.ENGINEERING)
		self.check_scope(jobs.PROJECTS, "Project")
		self.assertFalse(frappe.has_permission("Work Order"))
		for name in (jobs.ENGINEERING, jobs.PRODUCTION):
			self.check_scope(name, "Work Order", "WO0")
			self.check_scope(name, "BOM", "BOM0")
			self.assertFalse(frappe.has_permission("BOM", "write", doc=self.prefix+"BOM0"))
			self.assertEqual(bool(frappe.has_permission("Work Order", "write", doc=self.prefix+"WO0")), name==jobs.PRODUCTION)
		frappe.set_user(self.users[jobs.DATA])
		self.assertTrue(frappe.has_permission("BOM", "write", doc=self.prefix+"BOM0"))

	def test_project_viewers_cannot_query_tasks_and_shared_suppliers_require_a_company(self):
		for profile in (jobs.SALES, jobs.LEAD, jobs.BUY):
			self.assertEqual(policy.condition("Task", self.users[profile]), job_scope.DENY)
		with patch.object(job_scope, "companies", return_value=set()):
			self.assertEqual(policy.condition("Supplier", self.users[jobs.BUY]), job_scope.DENY)

	def test_supplier_rules_obey_company_and_price_maintenance_scope(self):
		p = self.prefix
		record("Supplier", p+"SUP", supplier_name=p+"SUP")
		for index, company in enumerate([self.company, "", "Other Company"]):
			record("Pricing Rule", p+"PRICE"+str(index), company=company, supplier=p+"SUP")
		self.check_scope(jobs.BUY, "Pricing Rule", "PRICE0", "PRICE1")
		rule = frappe.get_doc("Pricing Rule", p+"PRICE0")
		rule.company = "Other Company"
		with self.assertRaises(frappe.PermissionError):
			policy.validate(rule)
		frappe.set_user(self.users[jobs.SALES])
		with self.assertRaises(frappe.PermissionError):
			policy.validate(frappe.new_doc("Item Price"))

	def test_sales_upload_private_pdf_only_to_writable_order(self):
		from pypdf import PdfWriter

		frappe.set_user(self.users[jobs.SALES])
		writer = PdfWriter()
		writer.add_blank_page(width=100, height=100)
		writer.add_metadata({"/Title": self.prefix})
		content = BytesIO()
		writer.write(content)
		pdf = content.getvalue()
		content.seek(0)
		filename = self.prefix + "采购合同12-22(3).pdf"
		request = Request.from_values(path="/api/method/upload_file", method="POST",
			data={"file": (content, filename, "application/pdf")})
		self.addCleanup(request.close)
		params = frappe._dict(doctype="Sales Order", docname=self.prefix+"SO0", is_private="1")
		with (
			tempfile.TemporaryDirectory() as path,
			patch.object(frappe.local, "site_path", path),
			patch.object(frappe.local, "request", request, create=True),
			patch.object(frappe.local, "form_dict", params),
		):
			Path(path, "private", "files").mkdir(parents=True)
			file = frappe.handler.upload_file()
			self.assertEqual((file.attached_to_doctype, file.attached_to_name), ("Sales Order", params.docname))
			self.assertEqual(file.is_private, 1)
			self.assertEqual(file.file_type, "PDF")
			self.assertTrue(file.file_url.startswith("/private/files/"))
			self.assertEqual(Path(file.get_full_path()).read_bytes(), pdf)
			params.docname = self.prefix+"SO2"
			with self.assertRaises(frappe.PermissionError):
				frappe.handler.upload_file()

	def test_sales_inventory_by_model_unit_and_storage(self):
		from frappe.desk.query_report import build_xlsx_data, run

		p = self.prefix
		record("Warehouse", p+"TREE", company=self.company, disabled=0, is_group=1, lft=5999, rgt=6012)
		frappe.db.set_value("Company", self.company, "default_fg_warehouse", p+"TREE")
		frappe.db.set_value("Warehouse", p+"OTHER", "custom_aki_is_sample_warehouse", 1)
		frappe.db.set_value("Warehouse", p+"WIP", "custom_aki_stock_state", "Hold")
		for index, wh in enumerate(("TRANSIT", "DISABLED", "LOAN")):
			record("Warehouse", p+wh, company=self.company, disabled=int(wh == "DISABLED"), is_group=0,
				lft=6006+2*index, rgt=6007+2*index, warehouse_type="Transit" if wh == "TRANSIT" else None,
				custom_aki_is_sample_warehouse=int(wh == "LOAN"))
			record("Bin", p+wh+"FIN", item_code=p+"FIN", warehouse=p+wh, actual_qty=40)
		frappe.db.set_value("Company", self.company, "custom_aki_sample_away_warehouse", p+"LOAN")
		frappe.db.set_value("Item", p+"FIN", {"custom_internal_model": " Lens_A ", "stock_uom": "Nos"})
		frappe.db.set_value("Item", p+"RAW", {"custom_internal_model": "Lens_A", "stock_uom": "Nos"})
		for code, model, unit, qty in (
			("SECOND", "Lens_A", "Nos", 3), ("PACK", "Lens_A", "Box", 7),
			("NOMODEL", "", "Nos", 12), ("ZERO", "Lens_B", "Nos", 0),
			("DISABLED", "Lens_A", "Nos", 19),
		):
			record("Item", p+code, item_code=p+code, item_group=job_scope.FINISHED_GOODS_ITEM_GROUP,
				is_stock_item=1, is_sales_item=1, disabled=int(code == "DISABLED"), custom_internal_model=model, stock_uom=unit)
			if qty:
				record("Bin", p+"FG"+code, item_code=p+code, warehouse=p+"FG", actual_qty=qty)
		fields = ["internal_model", "finished_qty", "sample_qty", "stock_uom"]
		for profile in jobs.SELLERS:
			frappe.set_user(self.users[profile])
			response = run("Realtime Inventory", filters={"company": self.company, "show_zero_finished_goods": 1})
			self.assertFalse(response["add_total_row"])
			self.assertEqual([c["fieldname"] for c in response["columns"]], fields)
			rows = response["result"]
			self.assertEqual([(r["internal_model"], r["stock_uom"], r["finished_qty"], r["sample_qty"])
				for r in rows], [("Lens_A", "Box", 7, 0), ("Lens_A", "Nos", 5, 2)])
			self.assertTrue(all(set(row) == set(fields) for row in rows))
			self.assertEqual(amount_guard._stock_quantities(response)["result"], rows)
			export, _, _ = build_xlsx_data(frappe._dict(response), include_hidden_columns=True)
			self.assertEqual(export[1:], [["Lens_A", 7, 0, "Box"], ["Lens_A", 5, 2, "Nos"]])
			for query, expected in (("lens_b", [0]), ("Lens%", []), ("  LENS_A ", [7, 5]), (p+"FIN", [])):
				result = inventory.execute({"company": self.company, "internal_model": query})
				self.assertEqual([r.finished_qty for r in result[1]], expected)
			for branch, expected, excluded in (("FG", (2, "—"), 2), ("OTHER", ("—", 2), 1)):
				columns, (one,), message, *_ = inventory.execute({"company": self.company,
					"item_code": json.dumps([p+"FIN"]), "warehouse": p+branch})
				self.assertEqual((one.finished_qty, one.sample_qty), expected)
				self.assertEqual(columns[excluded]["fieldtype"], "Data")
				self.assertEqual(columns[3-excluded]["fieldtype"], "Float")
				self.assertIn(frappe._("Selected items and warehouses"), message)
				self.assertIn(frappe._("Selected items and warehouses"), columns[1]["label"])
				self.assertNotIn(p, message)
			columns, (one,), message, *_ = inventory.execute({"company": self.company, "item_code": [p+"FIN"]})
			self.assertEqual((one.finished_qty, one.sample_qty), (2, 2))
			self.assertIn(frappe._("Selected items"), message)
			self.assertIn(frappe._("Selected items"), columns[2]["label"])
			self.assertFalse(inventory.execute({"company": self.company, "item_code": p+"RAW"})[1])
			with self.assertRaises(frappe.ValidationError):
				inventory.execute({"company": self.company, "internal_model": ["Lens_A"]})
			with self.assertRaises(frappe.PermissionError):
				inventory.execute({"company": self.company, "warehouse": "foreign"})

	def test_sales_product_stock_excludes_quarantine_and_foreign_warehouses(self):
		from client_akivision.client_akivision.api.item_list import get_item_list_stock_context

		p = self.prefix
		record("Company", p+"SECOND", company_name=p+"SECOND", abbr=p[-7:], default_currency="CNY")
		frappe.db.set_value("Company", self.company, "default_fg_warehouse", p+"FG")
		frappe.db.set_value("Warehouse", p+"OTHER", "custom_aki_is_sample_warehouse", 1)
		frappe.db.set_value("Warehouse", p+"WIP", "custom_aki_stock_state", "Quarantine")
		frappe.db.set_value("Bin", p+"WIPFIN", "actual_qty", 100)
		frappe.db.set_value("Bin", p+"FGFIN", "actual_qty", 0)
		frappe.db.set_value("Item", p+"FIN", {"custom_internal_model": "X", "stock_uom": "Nos"})
		for profile in jobs.SELLERS:
			frappe.set_user(self.users[profile])
			args = dict(item_codes=[p+"FIN"], view="sales_product", include_zero_qty=1, company=self.company)
			stock = get_item_list_stock_context(**args)["items"][p+"FIN"]
			one, = inventory.execute({"company": self.company, "item_code": [p+"FIN"]})[1]
			self.assertEqual((one.finished_qty, one.sample_qty), (0, 2))
			self.assertEqual({r["warehouse"]: r["actual_qty"] for r in stock["warehouses"]},
				{p+"FG": one.finished_qty, p+"OTHER": one.sample_qty})
			with self.assertRaises(frappe.PermissionError):
				get_item_list_stock_context(**args, warehouse=p+"WIP")
			with self.assertRaises(frappe.PermissionError):
				get_item_list_stock_context(**{**args, "company": p+"SECOND"})
			with patch.object(frappe.defaults, "get_user_default", return_value=None):
				self.assertEqual(get_item_list_stock_context(**{**args, "company": None})["items"][p+"FIN"], stock)
		frappe.set_user("Administrator")
		raw = get_item_list_stock_context(**args)["items"][p+"FIN"]
		self.assertIn(p+"WIP", [r["warehouse"] for r in raw["warehouses"]])

	def test_scoped_sales_inventory_downloads_preserve_scope_without_item_codes(self):
		import csv
		from io import StringIO

		from openpyxl import load_workbook

		from client_akivision.utils import access_policy_inventory

		p = self.prefix
		frappe.db.set_value("Company", self.company, "default_fg_warehouse", p+"FG")
		frappe.db.set_value("Warehouse", p+"OTHER", "custom_aki_is_sample_warehouse", 1)
		frappe.db.set_value("Item", p+"FIN", {"custom_internal_model": "X", "stock_uom": "Nos"})
		filters = dict(company=self.company, item_code=[p+"FIN"], warehouse=p+"FG", internal_model="X")
		for profile in jobs.SELLERS:
			frappe.set_user(self.users[profile])
			for fmt, ext in (("Excel", "xlsx"), ("CSV", "csv")):
				for include in (0, 1):
					params = frappe._dict(cmd="frappe.desk.query_report.export_query", report_name="Realtime Inventory",
						file_format_type=fmt, filters=json.dumps(filters), include_filters=include,
						applied_filters=json.dumps({"Item": p+"FIN"}))
					response = frappe._dict()
					request = Request.from_values(path="/api/method/" + params.cmd, method="POST")
					with (
						request,
						patch.object(frappe.local, "request", request, create=True),
						patch.object(frappe.local, "form_dict", params),
						patch.object(frappe.local, "response", response),
					):
						policy.before_request()
						frappe.handler.execute_cmd(params.cmd)
					self.assertEqual(response.filename, frappe._("Realtime Inventory")+"."+ext)
					if fmt == "Excel":
						book = load_workbook(BytesIO(response.filecontent), read_only=True)
						rows = list(book.active.values)
						book.close()
					else:
						rows = list(csv.reader(StringIO(response.filecontent.decode())))
					self.assertNotIn(p+"FIN", str(rows))
					self.assertNotIn(p+"FG", str(rows))
					self.assertEqual(self.company in str(rows), bool(include))
					self.assertIn(frappe._("Selected items and warehouses"), rows[-2][1])
					self.assertEqual((rows[-1][0], float(rows[-1][1]), rows[-1][2]), ("X", 2, "—"))
			params.export_in_background = 1
			with (
				patch.object(frappe.local, "form_dict", params),
				patch("frappe.desk.utils.send_report_email") as delivery,
				patch.object(frappe, "enqueue") as queue,
			):
				access_policy_inventory.export_query()
				task, = queue.call_args.args
				options = queue.call_args.kwargs
				task(options["params"], options["csv_params"], background=True)
				self.assertEqual(delivery.call_args.args[1], frappe._("Realtime Inventory"))
				self.assertNotIn(p+"FIN", delivery.call_args.args[3].decode())
				with patch.object(job_scope, "sales_inventory_summary", return_value=False):
					with self.assertRaises(frappe.PermissionError):
						task(options["params"], options["csv_params"], background=True)
				delivery.assert_called_once()

	def test_inventory_export_hook_preserves_other_reports_and_export_permissions(self):
		from client_akivision.utils import access_policy_inventory

		params = frappe._dict(report_name="Realtime Inventory", filters={"company": self.company})
		frappe.set_user(self.users[jobs.WAREHOUSE])
		with patch.object(frappe.local, "form_dict", params), patch("frappe.desk.query_report.export_query") as native:
			access_policy_inventory.export_query()
			native.assert_called_once_with()
		frappe.set_user(self.users[jobs.SALES])
		with patch.object(frappe.local, "form_dict", params), patch("frappe.desk.query_report.export_query") as native:
			params.report_name = "Stock Balance"
			access_policy_inventory.export_query()
			native.assert_called_once_with()
			params.report_name = "Realtime Inventory"
			with (
				patch("frappe.permissions.can_export", side_effect=frappe.PermissionError) as can_export,
				patch("frappe.desk.query_report._export_query") as export,
				patch.object(frappe, "enqueue") as queue,
			):
				for background in (0, 1):
					params.export_in_background = background
					with self.assertRaises(frappe.PermissionError):
						access_policy_inventory.export_query()
					can_export.assert_called_with("Item", raise_exception=True)
				queue.assert_not_called()
				export.assert_not_called()

	def test_sales_inventory_ignores_other_locations_and_distinguishes_unconfigured_samples(self):
		p = self.prefix
		frappe.db.set_value("Company", self.company, "default_fg_warehouse", p+"FG")
		frappe.db.set_value("Item", p+"FIN", {"custom_internal_model": "A", "stock_uom": "Nos"})
		frappe.set_user(self.users[jobs.SALES])
		columns, rows = inventory.inventory_rows(frappe._dict(company=self.company), include_values=True)
		self.assertEqual(columns[2]["fieldtype"], "Data")
		self.assertEqual([dict(r) for r in rows], [dict(internal_model="A", finished_qty=2,
			sample_qty=frappe._("Not configured"), stock_uom="Nos")])
		frappe.set_user("Administrator")
		frappe.db.set_value("Warehouse", p+"OTHER", "custom_aki_is_sample_warehouse", 1)
		record("User Permission", p+"LIMIT", allow="Warehouse", user=self.users[jobs.SALES],
			for_value=p+"FG", apply_to_all_doctypes=0, applicable_for="Warehouse")
		self.addCleanup(frappe.clear_cache, user=self.users[jobs.SALES])
		frappe.clear_cache(user=self.users[jobs.SALES])
		frappe.set_user(self.users[jobs.SALES])
		self.assertEqual(inventory.execute({"company": self.company})[1], rows)
		with self.assertRaises(frappe.PermissionError):
			inventory.execute({"company": self.company, "warehouse": p+"OTHER"})

	def test_inventory_by_job(self):
		for name in jobs.SELLERS:
			self.check_scope(name, "Bin", "WIPFIN", "FGFIN", "OTHERFIN")
		self.check_scope(jobs.PRODUCTION, "Bin", "WIPFIN", "WIPRAW")
		self.assertEqual(visible_warehouse_names(self.company), {self.prefix+"WIP"})
		self.assertFalse(visible_warehouse_names(self.company, self.prefix+"FG"))
		frappe.db.set_value("Company", self.company, "default_wip_warehouse", "")
		self.assertFalse(visible_warehouse_names(self.company))
		for name in (jobs.PROJECTS, jobs.QUALITY):
			frappe.set_user(self.users[name])
			self.assertFalse(frappe.has_permission("Bin", "read"))

	def test_warehouse_stock_list_reads_company_inventory_with_or_without_operating_grants(self):
		from frappe.desk import reportview

		from custom_filters.custom_filters import warehouse

		p = self.prefix
		user = self.users[jobs.WAREHOUSE]
		group = p+"STORES"
		record("Warehouse", group, warehouse_name=group, company=self.company, lft=6200, rgt=6203, is_group=1)
		frappe.db.set_value("Warehouse", p+"FG", {"lft": 6201, "rgt": 6202, "parent_warehouse": group})
		foreign = p+"FOREIGN"
		record("Company", foreign, company_name=foreign, abbr=p[:7]+"F", default_currency="CNY")
		record("Warehouse", p+"FOREIGN-WH", company=foreign, lft=6300, rgt=6301)
		record("Bin", p+"FOREIGN-BIN", company=self.company, warehouse=p+"FOREIGN-WH", item_code=p+"FIN", actual_qty=99)

		args = dict(doctype="Bin", fields=["name", "warehouse", "actual_qty", "stock_value", "valuation_rate"],
			filters=[["Bin", "name", "like", p+"%"]], order_by="`tabBin`.`warehouse` asc",
			start=0, page_length=3, save_user_settings="false")
		native_count = frappe.get_attr(frappe.override_whitelisted_method("frappe.desk.reportview.get_count"))
		self.assertIs(native_count, reportview.get_count)
		for assigned in (False, True):
			if assigned:
				frappe.set_user("Administrator")
				record("User Permission", p+"STORES-GRANT", user=user, allow="Warehouse",
					for_value=group, apply_to_all_doctypes=1)
				frappe.clear_cache(user=user)
			self.check_scope(jobs.WAREHOUSE, "Bin", *(("FGFIN", "FGRAW") if assigned else ()))
			self.assertEqual(visible_warehouse_names(self.company), {p+"FG", p+"WIP", p+"OTHER"})
			self.assertEqual(warehouse.get_leaf_warehouses(group), [p+"FG"])
			self.assertEqual({row[0] for row in warehouse.search_inventory_warehouses(
				"Warehouse", p, "name", 0, 20, {"company": self.company},
			)}, {group, p+"FG", p+"WIP", p+"OTHER"})
			with self.assertRaises(frappe.PermissionError):
				warehouse.get_leaf_warehouses(p+"FOREIGN-WH")
			self.assertFalse(frappe.has_permission("Warehouse", "read", doc=p+"OTHER"))
			self.assertEqual(bool(policy.matches("Warehouse", p+"FG", user)), assigned)
			for allowed in (False, True):
				stock_entry = frappe.new_doc("Stock Entry", company=self.company, purpose="Material Receipt",
					items=[{"item_code": p+"FIN", "t_warehouse": p+("FG" if allowed else "OTHER")}])
				if allowed and assigned:
					job_scope.validate(stock_entry, user, jobs.assigned())
				else:
					with self.assertRaises(frappe.PermissionError):
						job_scope.validate(stock_entry, user, jobs.assigned())
			with patch.object(frappe.local, "form_dict", frappe._dict(args), create=True):
				page_one = warehouse.get_inventory_detail_rows()
				self.assertEqual(warehouse.get_inventory_detail_count(), 6)
				self.assertEqual(native_count(), 2 if assigned else 0)
			with patch.object(frappe.local, "form_dict", frappe._dict(args, start=3), create=True):
				page_two = warehouse.get_inventory_detail_rows()
			rows = [dict(zip(page["keys"], row)) for page in (page_one, page_two) for row in page["values"]]
			self.assertEqual({row["warehouse"] for row in rows}, {p+"FG", p+"WIP", p+"OTHER"})
			self.assertEqual([row["actual_qty"] for row in rows], [2] * 6)
			self.assertTrue(all("stock_value" not in row and "valuation_rate" not in row for row in rows))
			for row in rows:
				can_open_form = assigned and row["warehouse"] == p+"FG"
				self.assertIs(row["inventory_read_only"], not can_open_form)
				self.assertEqual(frappe.has_permission("Bin", "read", doc=row["name"]), can_open_form)
			self.assertIsNone(frappe.flags.get("aki_inventory_quantity_query"))

		method = "custom_filters.custom_filters.warehouse.get_leaf_warehouses"
		with (
			patch.object(policy, "enabled", return_value=True),
			patch.object(frappe.local, "request", Request.from_values(path=f"/api/method/{method}"), create=True),
			patch.object(frappe.local, "form_dict", frappe._dict(cmd=method, warehouse=p+"OTHER"), create=True),
		):
			policy.before_request()
			self.assertEqual(warehouse.get_leaf_warehouses(p+"OTHER"), [p+"OTHER"])
			self.assertFalse(policy.matches("Warehouse", p+"OTHER", user))

		frappe.set_user("Administrator")
		frappe.db.set_value("User Permission", p+"STORES-GRANT", "hide_descendants", 1)
		record("User Permission", p+"WAREHOUSE-ITEM", user=user, allow="Item", for_value=p+"FIN",
			apply_to_all_doctypes=1)
		frappe.clear_cache(user=user)
		frappe.set_user(user)
		self.assertFalse(frappe.has_permission("Warehouse", "read", doc=p+"FG"))
		self.assertEqual(visible_warehouse_names(self.company), {p+"FG", p+"WIP", p+"OTHER"})
		warehouse_filter = args["filters"] + [["Bin", "warehouse", "=", p+"OTHER"]]
		form = frappe._dict(args, filters=warehouse_filter, order_by="name asc")
		with patch.object(frappe.local, "form_dict", form, create=True):
			self.assertEqual(warehouse.get_inventory_detail_count(), 1)
			page = warehouse.get_inventory_detail_rows()
			[row] = [dict(zip(page["keys"], values)) for values in page["values"]]
			self.assertEqual(row["name"], p+"OTHERFIN")
			self.assertTrue(row["inventory_read_only"])
			self.assertNotIn("stock_value", frappe.model.get_permitted_fields("Bin", permission_type="read"))

	def test_warehouse_without_company_scope_keeps_legacy_stock_permissions(self):
		from custom_filters.custom_filters import warehouse

		from client_akivision.utils.inventory_read_scope import can_view_company_inventory

		p = self.prefix
		user = self.users[jobs.WAREHOUSE]
		other_company = p+"OTHER-CO"
		record("Company", other_company, company_name=other_company, abbr=p[:7]+"F", default_currency="CNY")
		frappe.db.delete("User Permission", {"user": user, "allow": "Company"})
		record("User Permission", p+"WIP-GRANT", user=user, allow="Warehouse", for_value=p+"WIP",
			apply_to_all_doctypes=1)
		for suffix, quantity in (("WIP", 2), ("OTHER", 17)):
			record("Stock Ledger Entry", p+suffix+"-SLE", item_code=p+"FIN", warehouse=p+suffix,
				company=self.company, posting_date="2026-12-01", actual_qty=quantity, is_cancelled=0)
		frappe.clear_cache(user=user)
		frappe.set_user(user)

		args = frappe._dict(doctype="Bin", fields=["name", "warehouse", "actual_qty"],
			filters=[["Bin", "name", "like", p+"%"]], page_length=20)
		with (
			patch.object(policy, "enabled", return_value=True),
			patch.object(frappe.local, "form_dict", args, create=True),
		):
			self.assertFalse(can_view_company_inventory())
			self.assertEqual(warehouse.get_inventory_detail_count(), 2)
			page = warehouse.get_inventory_detail_rows()
			self.assertNotIn("inventory_read_only", page["keys"])
			self.assertEqual({row[page["keys"].index("warehouse")] for row in page["values"]}, {p+"WIP"})
			self.assertEqual(visible_warehouse_names(self.company), {p+"WIP"})
			self.assertEqual(warehouse.get_leaf_warehouses(p+"WIP"), [p+"WIP"])
			columns, rows = inventory.execute({"company": self.company, "item_code": p+"FIN", "to_date": "2026-12-01"})
			self.assertEqual({row["warehouse"]: row["actual_qty"] for row in rows if row.get("warehouse")}, {p+"WIP": 2})
			self.assertNotIn("valuation_rate", {column["fieldname"] for column in columns})

	def test_warehouse_realtime_inventory_uses_company_scope_and_the_selected_warehouse(self):
		from frappe.desk import query_report
		from frappe.desk.search import search_link

		from client_akivision.utils import amount_protection
		from client_akivision.utils.inventory_read_scope import WAREHOUSE_SEARCH

		p = self.prefix
		user = self.users[jobs.WAREHOUSE]
		record("User Permission", p+"WIP-GRANT", user=user, allow="Warehouse", for_value=p+"WIP", apply_to_all_doctypes=1)
		for warehouse, qty in ((p+"WIP", 2), (p+"OTHER", 17)):
			record("Stock Ledger Entry", warehouse+"-SLE", item_code=p+"FIN", warehouse=warehouse,
				company=self.company, posting_date="2026-12-01", actual_qty=qty, stock_value=78, is_cancelled=0)
		frappe.clear_cache(user=user)
		frappe.set_user(user)
		filters = dict(company=self.company, item_code=[p+"FIN"], to_date="2026-12-01")
		report_name = "Realtime Inventory"
		method = "frappe.desk.query_report.run"
		request = Request.from_values(path=f"/api/method/{method}", method="GET")
		for protected in (False, True):
			search = dict(doctype="Warehouse", query=WAREHOUSE_SEARCH, txt=p+"OTHER", filters={"company": self.company})
			search_method = "frappe.desk.search.search_link"
			search_request = Request.from_values(path=f"/api/method/{search_method}", method="GET")
			with (
				patch.object(amount_protection, "enabled", return_value=protected),
				patch.object(frappe.local, "request", search_request, create=True),
				patch.object(frappe.local, "form_dict", frappe._dict(cmd=search_method, **search), create=True),
				patch.dict(frappe.flags),
			):
				if protected:
					amount_guard.authorize()
				self.assertEqual([row["value"] for row in search_link(**search)], [p+"OTHER"])
			for selected, expected in ((None, {p+"WIP": 2, p+"OTHER": 17}), (p+"OTHER", {p+"OTHER": 17})):
				with (
					patch.object(amount_protection, "enabled", return_value=protected),
					patch.object(frappe.local, "request", request, create=True),
					patch.object(frappe.local, "form_dict", frappe._dict(
						cmd=method, report_name=report_name, filters=frappe.as_json(dict(filters, warehouse=selected)),
					), create=True),
					patch.dict(frappe.flags),
				):
					if protected:
						amount_guard.authorize()
					policy.before_request()
					result = query_report.run(report_name, frappe.form_dict.filters, ignore_prepared_report=True)
				rows = [row for row in result["result"] if isinstance(row, dict) and row.get("warehouse")]
				self.assertEqual({row["warehouse"]: row["actual_qty"] for row in rows}, expected)
				self.assertTrue(all("stock_value" not in row and "valuation_rate" not in row for row in rows))
		self.assertFalse(frappe.has_permission("Warehouse", "read", doc=p+"OTHER"))

	def test_quality_work_order_read_follows_inspection_and_native_permissions(self):
		p = self.prefix
		user = self.users[jobs.QUALITY]
		work0, work1 = p+"WO0", p+"WO1"
		for work in (work0, work1):
			frappe.db.set_value("Work Order", work, {
				"production_item": p+"FIN", "qty": 8, "produced_qty": 3, "actual_operating_cost": 1234,
			})
		manual = record("Quality Inspection", p+"QI-WORK", company=self.company, owner=user,
			inspection_type="In Process", reference_type="Work Order", reference_name=work0, item_code=p+"FIN")
		receipt = record("Stock Entry", p+"QI-SOURCE", company=self.company, docstatus=1,
			purpose="Manufacture", work_order=work1, custom_aki_quarantine_receipt=1)
		line = record("Stock Entry Detail", p+"QI-ROW", parent=receipt.name, parentfield="items",
			parenttype="Stock Entry", item_code=p+"FIN", is_finished_item=1, t_warehouse=p+"FG")
		automatic = record("Quality Inspection", p+"QI-RECEIPT", company=self.company,
			inspection_type="In Process", reference_type="Stock Entry", reference_name=receipt.name,
			item_code=p+"FIN", custom_aki_source_row=line.name)
		other = p+"WO-OTHER"
		record("Work Order", other, company=self.company, production_item=p+"FIN", owner=user)
		for i, values in enumerate((
			{"docstatus": 2},
			{"item_code": p+"RAW"},
			{"custom_work_order": work0},
			{"inspection_type": "Incoming"},
			{"company": "Other Company"},
		)):
			record("Quality Inspection", p+"QI-BAD"+str(i), **{
				"company": self.company, "inspection_type": "In Process", "reference_type": "Work Order",
				"reference_name": other, "item_code": p+"FIN", **values,
			})
		foreign = p+"WO-FOREIGN"
		record("Work Order", foreign, company="Other Company", production_item=p+"FIN")
		record("Quality Inspection", p+"QI-FOREIGN", company="Other Company",
			inspection_type="In Process", reference_type="Work Order", reference_name=foreign, item_code=p+"FIN")
		self.check_scope(jobs.QUALITY, "Work Order", "WO0", "WO1")
		for work in (work0, work1):
			data = frappe.client.get("Work Order", work)
			self.assertEqual((data["qty"], data["produced_qty"]), (8, 3))
			self.assertIn(data.get("actual_operating_cost"), (None, 0))
			for action in ("create", "write", "submit", "cancel", "export", "print"):
				self.assertFalse(frappe.has_permission("Work Order", action, doc=work), action)
		for work in (other, foreign):
			with self.assertRaises(frappe.PermissionError):
				frappe.client.get("Work Order", work)
		self.assertFalse(frappe.has_permission("Job Card", "read"))
		self.assertFalse(frappe.has_permission("Production Plan", "read"))
		self.assertFalse(frappe.has_permission("Stock Entry", "create"))
		for inspection, work in ((manual, work0), (automatic, work1)):
			doc = frappe.get_doc("Quality Inspection", inspection.name)
			doc.check_permission("read")
			doc.run_method("onload")
			self.assertEqual(doc.get_onload("aki_quality_work_order"), work)

		frappe.set_user("Administrator")
		frappe.db.set_value("Quality Inspection", automatic.name, "custom_aki_source_row", p+"WRONG-ROW")
		self.check_scope(jobs.QUALITY, "Work Order", "WO0")
		frappe.set_user("Administrator")
		frappe.db.set_value("Quality Inspection", automatic.name, "custom_aki_source_row", line.name)
		frappe.db.set_value("Work Order Item", p+"SUB", "item_code", p+"RAW")
		record("User Permission", p+"QI-ITEM", user=user,
			allow="Item", for_value=p+"FIN", applicable_for="Work Order")
		frappe.clear_cache(user=user)
		self.check_scope(jobs.QUALITY, "Work Order", "WO0")
		with self.assertRaises(frappe.PermissionError):
			frappe.client.get("Work Order", work1)
		frappe.set_user("Administrator")
		frappe.db.delete("User Permission", {"user": user, "applicable_for": "Work Order"})
		record("User Permission", p+"QI-GRANT", user=user,
			allow="Quality Inspection", for_value=manual.name, apply_to_all_doctypes=1)
		frappe.clear_cache(user=user)
		self.check_scope(jobs.QUALITY, "Work Order", "WO0")
		with self.assertRaises(frappe.PermissionError):
			frappe.client.get("Work Order", work1)

	def test_semi_finished_receipt_inspection_links_to_the_parent_work_order(self):
		p = self.prefix
		work = p+"WO0"
		semi_finished = p+"SEMI"
		frappe.db.set_value("Work Order", work, {"production_item": p+"FIN", "track_semi_finished_goods": 1})
		record("Item", semi_finished, item_code=semi_finished, is_stock_item=1)
		job = record("Job Card", p+"SEMI-JOB", company=self.company, work_order=work, finished_good=semi_finished)
		receipt = record("Stock Entry", p+"SEMI-RECEIPT", company=self.company, docstatus=1,
			purpose="Manufacture", work_order=work, job_card=job.name, custom_aki_quarantine_receipt=1)
		line = record("Stock Entry Detail", p+"SEMI-ROW", parent=receipt.name, parentfield="items",
			parenttype="Stock Entry", item_code=semi_finished, is_finished_item=1, t_warehouse=p+"FG")
		inspection = record("Quality Inspection", p+"SEMI-QI", company=self.company, inspection_type="In Process",
			reference_type="Stock Entry", reference_name=receipt.name, item_code=semi_finished, custom_aki_source_row=line.name)

		self.check_scope(jobs.QUALITY, "Work Order", "WO0")
		inspection.check_permission("read")
		inspection.run_method("onload")
		self.assertEqual(inspection.get_onload("aki_quality_work_order"), work)

	def test_quality_reader_preserves_manual_and_production_access(self):
		p = self.prefix
		mixed = test_job_access.TestJobAccess.user(jobs.QUALITY, jobs.PRODUCTION)
		for doctype, name in (("Company", self.company), ("Warehouse", p+"FG"), ("Warehouse", p+"WIP")):
			record("User Permission", p+"MIX-"+name, user=mixed, allow=doctype,
				for_value=name, apply_to_all_doctypes=1)
		frappe.clear_cache(user=mixed)
		self.assertTrue(frappe.has_permission("Work Order", "write", doc=p+"WO0", user=mixed))
		self.assertFalse(frappe.has_permission("Work Order", "write", doc=p+"WO1", user=mixed))
		stale = test_job_access.TestJobAccess.user(roles=(jobs.QUALITY_WORK_ORDER_READER,))
		self.assertFalse(frappe.has_permission("Work Order", "read", doc=p+"WO0", user=stale))

	def test_legacy_quality_work_orders_still_require_a_readable_inspection(self):
		p = self.prefix
		user = self.users[jobs.QUALITY]
		for work, owner in ((p+"WO0", user), (p+"WO1", "Administrator")):
			frappe.db.set_value("Work Order", work, {"production_item": p+"FIN", "owner": user})
			record("Quality Inspection", work+"-QI", company=self.company, owner=owner,
				inspection_type="In Process", reference_type="Work Order", reference_name=work, item_code=p+"FIN")
		with patch.object(policy, "enabled", return_value=True):
			self.check_scope(jobs.QUALITY, "Work Order", "WO0")
			self.assertTrue(frappe.has_permission("Work Order", "read", doc=p+"WO0"))
			self.assertFalse(frappe.has_permission("Work Order", "read", doc=p+"WO1"))

	def test_read_only_work_order_actions_require_operation_permissions(self):
		p = self.prefix
		native = "erpnext.manufacturing.doctype.work_order.work_order."
		work = p+"WO0"
		frappe.db.set_value("Work Order", work, "production_item", p+"FIN")
		record("Quality Inspection", p+"QI-ACTIONS", company=self.company,
			inspection_type="In Process", reference_type="Work Order", reference_name=work, item_code=p+"FIN")
		frappe.set_user(self.users[jobs.QUALITY])
		work_order = frappe.get_doc("Work Order", work, check_permission="read")
		with self.assertRaises(frappe.PermissionError):
			work_order.make_bom()

		doc = frappe.as_json({"name": work})
		for action, args in (
			("stop_unstop", (work, "Stopped")),
			("close_work_order", (work, "Closed")),
			("make_stock_reservation_entries", (doc,)),
			("cancel_stock_reservation_entries", (doc, [])),
			("make_stock_entry", (work, "Manufacture")),
		):
			command = native + action
			with self.subTest(action=action), patch(command) as original:
				handler = frappe.get_attr(frappe.override_whitelisted_method(command))
				with self.assertRaises(frappe.PermissionError):
					handler(*args)
				original.assert_not_called()

	def test_work_order_bom_requires_create_and_read_permissions_for_the_source_entries(self):
		from client_akivision.utils import job_setup

		p = self.prefix
		work = p+"WO0"
		frappe.db.set_value("Work Order", work, {"production_item": p+"FIN", "docstatus": 1, "status": "Completed"})
		job_setup._grant("BOM", jobs.BOM_MAINTAINER, read=1, create=1)
		creator = test_job_access.TestJobAccess.user(jobs.PRODUCTION, jobs.DATA)
		self.addCleanup(frappe.clear_cache, user=creator)
		for doctype, name in (("Company", self.company), ("Warehouse", p+"FG"), ("Warehouse", p+"WIP")):
			record("User Permission", p+"BOM-"+name, user=creator, allow=doctype, for_value=name, apply_to_all_doctypes=1)
		frappe.clear_cache(user=creator)

		for suffix, status, source, target, item in (
			("-ALLOWED", 1, p+"WIP", None, p+"RAW"),
			("-OUTPUT", 1, None, p+"OTHER", p+"FIN"),
			("-RESTRICTED", 0, p+"OTHER", None, p+"RAW"),
		):
			receipt = record("Stock Entry", p+"BOM"+suffix, company=self.company, docstatus=status,
				purpose="Manufacture", work_order=work)
			record("Stock Entry Detail", receipt.name+"-ROW", parent=receipt.name, parenttype="Stock Entry",
				parentfield="items", s_warehouse=source, t_warehouse=target, item_code=item, qty=3)

		frappe.set_user(self.users[jobs.PRODUCTION])
		self.assertTrue(frappe.has_permission("Work Order", "write", doc=work))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Work Order", work).make_bom()

		frappe.set_user(creator)
		self.assertTrue(frappe.has_permission("Stock Entry", "read", doc=p+"BOM-ALLOWED"))
		self.assertFalse(frappe.has_permission("Stock Entry", "read", doc=p+"BOM-OUTPUT"))
		with patch.object(type(frappe.new_doc("BOM")), "set_bom_material_details"):
			bom = frappe.get_doc("Work Order", work).make_bom()
		self.assertEqual((bom.item, bom.company), (p+"FIN", self.company))
		self.assertEqual([(row.item_code, row.qty, row.source_warehouse) for row in bom.items], [(p+"RAW", 3, p+"WIP")])

		frappe.set_user("Administrator")
		frappe.db.set_value("Stock Entry", p+"BOM-RESTRICTED", "docstatus", 1)
		frappe.set_user(creator)
		self.assertFalse(frappe.has_permission("Stock Entry", "read", doc=p+"BOM-RESTRICTED"))
		with self.assertRaises(frappe.PermissionError):
			frappe.get_doc("Work Order", work).make_bom()

	def test_quality_work_order_computed_rows_keep_quantity_and_hide_cost(self):
		from client_akivision.utils import access_policy_output

		p = self.prefix
		work = p+"WO0"
		frappe.db.set_value("Work Order", work, {"production_item": p+"FIN", "qty": 8})
		frappe.db.set_value("BOM", p+"BOM0", "quantity", 2)
		record("BOM Item", p+"SERVICES", parent=p+"BOM0", parenttype="BOM", parentfield="items",
			item_code=p+"RAW", qty=2, base_rate=9, base_amount=18, is_stock_item=0, is_phantom_item=0)
		record("Stock Entry", p+"SECONDARY", company=self.company, work_order=work, docstatus=1,
			purpose="Manufacture")
		record("Stock Entry Detail", p+"SCRAP", parent=p+"SECONDARY", parenttype="Stock Entry",
			parentfield="items", item_code=p+"RAW", type="Scrap", qty=2, amount=432.50)
		record("Quality Inspection", p+"QI-COST", company=self.company,
			inspection_type="In Process", reference_type="Work Order", reference_name=work, item_code=p+"FIN")

		frappe.set_user(self.users[jobs.QUALITY])
		data = frappe.client.get("Work Order", work)
		for field, qty in (("non_stock_items", 8), ("secondary_items", 2)):
			(row,) = data[field]
			self.assertEqual((row["item_code"], row["qty"]), (p+"RAW", qty))
			self.assertIn(row.get("amount"), (None, 0))
			self.assertIn(row.get("rate"), (None, 0))
		response = Response(frappe.as_json({"data": data}), mimetype="application/json")
		with patch.object(frappe.local, "form_dict", frappe._dict()):
			access_policy_output.after_request(response)
		for field in ("non_stock_items", "secondary_items"):
			self.assertFalse({"rate", "amount"} & response.get_json()["data"][field][0].keys())

		frappe.set_user(self.users[jobs.FINANCE])
		data = frappe.client.get("Work Order", work)
		self.assertEqual(data["non_stock_items"][0]["amount"], 72)
		self.assertEqual(data["secondary_items"][0]["amount"], 432.50)
		self.assertEqual(frappe.db.get_value("Stock Entry Detail", p+"SCRAP", "amount"), 432.50)

	def test_production_actions_follow_write_scope_for_quality_and_production_user(self):
		from client_akivision.utils import fulfilment_tasks, production_drafts, supply_setup, supply_view

		p = self.prefix
		writable, read_only = p+"WO0", p+"WO1"
		mixed = test_job_access.TestJobAccess.user(jobs.QUALITY, jobs.PRODUCTION)
		for doctype, name in (("Company", self.company), ("Warehouse", p+"FG"), ("Warehouse", p+"WIP")):
			record("User Permission", p+"BATCH-"+name, user=mixed, allow=doctype,
				for_value=name, apply_to_all_doctypes=1)
		for work in (writable, read_only):
			frappe.db.set_value("Work Order", work, {
				"production_item": p+"FIN", "docstatus": 1, "qty": 4,
				supply_setup.SUPPLY_DEMAND_FIELD: p+"DEMAND", production_drafts.ISSUE: "Review batch",
			})
		record("Quality Inspection", p+"QI-ACTION", company=self.company,
			inspection_type="In Process", reference_type="Work Order", reference_name=read_only, item_code=p+"FIN")
		frappe.clear_cache(user=mixed)
		frappe.set_user(mixed)
		self.assertTrue(frappe.has_permission("Stock Entry", "create"))
		self.assertTrue(frappe.has_permission("Work Order", "read", doc=read_only))
		self.assertFalse(frappe.has_permission("Work Order", "write", doc=read_only))
		self.assertTrue(frappe.has_permission("Work Order", "write", doc=writable))

		step = (production_drafts.MAKE, 2)
		with (
			patch.object(supply_setup, "enabled", return_value=True),
			patch.object(supply_view, "_get_plan", return_value=[]),
			patch.object(production_drafts, "active_source", return_value=True),
			patch.object(production_drafts, "managed", return_value=True) as managed,
			patch.object(production_drafts, "_drafts", return_value=[]),
			patch.object(production_drafts, "preview", return_value=step),
			patch.object(production_drafts, "batch_step", return_value=step),
			patch.object(production_drafts, "enqueue") as enqueue,
			patch("erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry") as mapper,
		):
			for work, can_write in ((read_only, False), (writable, True)):
				candidate = frappe._dict(doctype="Work Order", name=work, stage="production_exception")
				task = fulfilment_tasks._task(candidate, self.company, "blocked")
				self.assertEqual(task["action"], "retry_production" if can_write else "open")
				self.assertEqual(fulfilment_tasks.get_progress("Work Order", work).retry_production, can_write)
			for action, args in (
				(production_drafts.retry, (read_only,)),
				(fulfilment_tasks.prepare_production_entry, (read_only, production_drafts.MAKE, 1, "")),
				(frappe.get_attr(frappe.override_whitelisted_method(
					"erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry"
				)), (read_only, production_drafts.MAKE)),
			):
				with self.assertRaises(frappe.PermissionError):
					action(*args)
			mapper.assert_not_called()
			enqueue.assert_not_called()
			production_drafts.retry(writable)
			self.assertEqual(enqueue.call_args.args[0].name, writable)
			managed.return_value = False
			for work, can_write in ((read_only, False), (writable, True)):
				candidate = frappe._dict(doctype="Work Order", name=work, stage="production_batch")
				task = fulfilment_tasks._task(candidate, self.company, "actionable")
				self.assertEqual(task["action"], "production_batch" if can_write else "open")

	def test_production_receipt_summary_lists_only_readable_stock_entries(self):
		from client_akivision.utils.work_order_completion import get_work_order_receipt_status

		p = self.prefix
		work = p+"WO0"
		visible, draft = p+"MFG-VISIBLE", p+"MFG-DRAFT"
		frappe.db.set_value("Work Order", work, {"production_item": p+"FIN", "qty": 8, "produced_qty": 3})
		record("Quality Inspection", p+"QI-RECEIPTS", company=self.company,
			inspection_type="In Process", reference_type="Work Order", reference_name=work, item_code=p+"FIN")
		for name, submitted, qty in ((visible, 1, 3), (draft, 0, 2)):
			record("Stock Entry", name, company=self.company, work_order=work, purpose="Manufacture",
				docstatus=submitted, posting_date=frappe.utils.today(), custom_aki_quarantine_receipt=1)
			record("Stock Entry Detail", name+"-FIN", parent=name, parenttype="Stock Entry", parentfield="items",
				item_code=p+"FIN", t_warehouse=p+"FG", is_finished_item=1, transfer_qty=qty)

		frappe.set_user(self.users[jobs.QUALITY])
		self.assertTrue(frappe.has_permission("Stock Entry", "read", doc=visible))
		self.assertFalse(frappe.has_permission("Stock Entry", "read", doc=draft))
		status = get_work_order_receipt_status(work)
		self.assertEqual([entry["name"] for entry in status["entries"]], [visible])
		self.assertEqual((status["submitted_qty"], status["draft_qty"], status["remaining_qty"]), (3, 2, 3))
		self.assertTrue(status["data_synced"])
		frappe.set_user("Administrator")
		self.assertEqual({entry["name"] for entry in get_work_order_receipt_status(work)["entries"]}, {visible, draft})

	def test_quality_work_order_install_order_and_missing_schema(self):
		install = frappe.get_hooks("after_install", app_name="client_akivision")
		layout = install.index("client_akivision.utils.quality_inspection_layout.ensure_layout")
		for schema in ("manufacture_quality_gate", "purchase_receiving_automation", "inspection_defects"):
			self.assertLess(install.index(f"client_akivision.utils.{schema}.ensure_schema"), layout)
		self.assertLess(layout, install.index("client_akivision.utils.quality_sidebar.sync_quality_sidebar_entries"))
		self.assertTrue(quality_work_orders._source_fields_ready())

		p = self.prefix
		work = p+"WO0"
		frappe.db.set_value("Work Order", work, "production_item", p+"FIN")
		inspection = record("Quality Inspection", p+"QI-INSTALL", company=self.company,
			inspection_type="In Process", reference_type="Work Order", reference_name=work, item_code=p+"FIN")
		self.check_scope(jobs.QUALITY, "Work Order", "WO0")
		with patch.object(quality_work_orders, "_source_fields_ready", return_value=False):
			self.check_scope(jobs.QUALITY, "Work Order")
			inspection.run_method("onload")
			self.assertNotIn("aki_quality_work_order", inspection.get_onload())
			self.assertTrue(frappe.has_permission("Work Order", "read", doc=work, user=self.users[jobs.PRODUCTION]))

	def test_quality_work_order_link_appears_with_the_job_sidebar(self):
		from frappe.boot import get_bootinfo

		from client_akivision.utils import inventory_navigation, quality_sidebar

		quality_sidebar.sync_quality_sidebar_entries()
		quality_sidebar.sync_quality_sidebar_entries()
		frappe.set_user(self.users[jobs.QUALITY])
		boot = get_bootinfo()
		inventory_navigation.configure(boot)
		self.assertIn("Work Order", boot.user.can_read)
		self.assertNotIn("Work Order", boot.user.can_write)
		self.assertNotIn("manufacturing", boot.workspace_sidebar_item)
		targets = [row["link_to"] for row in boot.workspace_sidebar_item["quality"]["items"]]
		self.assertEqual(targets.count("Work Order"), 1)
		self.assertLess(targets.index("Quality Inspection"), targets.index("Work Order"))

	def test_quality_cannot_use_unreadable_receipt_to_establish_work_order_access(self):
		p = self.prefix
		work = p+"WO0"
		frappe.db.set_value("Work Order", work, "production_item", p+"FIN")
		receipt = record("Stock Entry", p+"MFG", company=self.company, docstatus=0,
			purpose="Manufacture", work_order=work)
		record("Stock Entry Detail", p+"MFG-FIN", parent=receipt.name, parentfield="items",
			parenttype="Stock Entry", item_code=p+"FIN", is_finished_item=1)
		frappe.set_user(self.users[jobs.QUALITY])
		inspection = frappe.get_doc(doctype="Quality Inspection", inspection_type="In Process", company=self.company,
			item_code=p+"FIN", reference_type="Stock Entry", reference_name=receipt.name)
		with self.assertRaises(frappe.PermissionError):
			quality_work_orders.validate_receipt_reference(inspection)
		self.assertFalse(frappe.has_permission("Work Order", "read", doc=work))

	def test_quality_priority_keeps_company_collaboration(self):
		from client_akivision.utils.fulfilment_tasks import _candidates

		p = self.prefix
		for i in range(3):
			record("Quality Inspection", p+"QI"+str(i), company=self.company, docstatus=0,
				reference_type="Purchase Receipt", custom_aki_source_row=p+"SOURCE")
		for i, role in [(0, jobs.QUALITY), (2, jobs.GM)]:
			record("ToDo", p+"TODO"+str(i), reference_type="Quality Inspection",
				reference_name=p+"QI"+str(i), allocated_to=self.users[role], status="Open")
		self.check_scope(jobs.QUALITY, "Quality Inspection", "QI0", "QI1", "QI2")
		rows = _candidates(self.company, ["quality"], "actionable", "", 1, target="Quality Inspection")
		self.assertEqual([r.name for r in rows], [p+"QI0", p+"QI1", p+"QI2"])

	def test_warehouse_amount_filter_does_not_depend_on_legacy_switch(self):
		from client_akivision.utils.access_policy_output import before_print, export_fields

		frappe.set_user(self.users[jobs.WAREHOUSE])
		entry = frappe.get_doc({"doctype": "Stock Entry", "items": [{"item_code": self.prefix+"FIN",
			"qty": 2, "basic_rate": 7654, "set_basic_rate_manually": 1, "cost_center": "QA"}]})
		policy.protect_cost_inputs(entry)
		self.assertFalse(entry.items[0].set_basic_rate_manually)
		self.assertNotEqual(entry.items[0].basic_rate, 7654)
		entry.items[0].basic_rate = 9321
		before_print(entry)
		self.assertEqual(entry.items[0].cost_center, "QA")
		self.assertIsNone(entry.items[0].basic_rate)
		fields = export_fields({"Stock Entry Detail": ["basic_rate", "qty"]}, "Stock Entry")
		self.assertEqual(fields["Stock Entry Detail"], ["qty"])

	def test_inherited_roles_are_retired_without_removing_manual_grants(self):
		from client_akivision.utils import job_setup, user_form

		user = self.users[jobs.ENGINEERING]
		job_setup._add_role("User", user, "Manufacturing User", 90)
		job_setup._add_role("User", self.users[jobs.QUALITY], "AKI Stock Reader", 90,
			**{user_form.JOB_ROLE_FIELD: 1})
		result = job_setup._users()
		self.assertGreaterEqual(result["manual_conflicts"], 1)
		self.assertIn("Manufacturing User", frappe.get_roles(user))
		self.assertNotIn("AKI Stock Reader", frappe.get_roles(self.users[jobs.QUALITY]))
		self.assertFalse(job_setup._users()["retired"])

	def test_delegation(self):
		node = self.prefix+"NODE"
		frappe.set_user(self.users[jobs.BUY])
		with self.assertRaises(frappe.PermissionError):
			project_workbench.checked_node(node)
		frappe.set_user(self.users[jobs.GM])
		with self.assertRaises(frappe.ValidationError):
			project_workbench.act_on_node(node, "start", " ")
		project_workbench.act_on_node(node, "start", "delegate QA")
		comment = frappe.db.get_value("Comment", {"reference_doctype": "Project",
			"reference_name": self.prefix+"PJ", "content": ["like", "%delegate QA%"]}, "content")
		self.assertIn(self.users[jobs.SALES], comment)
		self.assertIn(self.users[jobs.GM], comment)
		self.assertIn("previous_status", comment)
