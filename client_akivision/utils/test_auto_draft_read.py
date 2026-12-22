"""Unread counts, pages and receipts use the same source and row permissions."""

import unittest
from unittest.mock import call, patch

import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import get_datetime_in_timezone, now_datetime
from werkzeug.wrappers import Request

from client_akivision.utils import auto_draft_read as service
from client_akivision.utils import finance_auto_draft_settings as finance_settings


def finance_enabled_since(start):
	get_setting = frappe.get_system_settings

	def setting_value(fieldname):
		if fieldname == finance_settings.FINANCE_ENABLED_AT:
			return start
		return get_setting(fieldname)

	return patch.object(frappe, "get_system_settings", side_effect=setting_value)


class TestAutoDraftRead(unittest.TestCase):
	def test_finance_settings_lifecycle_hooks(self):
		hooks = {
			"after_install": finance_settings.ensure_schema,
			"after_app_install": finance_settings.after_app_install,
			"after_migrate": finance_settings.ensure_schema,
			"setup_wizard_complete": finance_settings.initialize_on_setup,
		}
		for hook, handler in hooks.items():
			with self.subTest(hook=hook):
				path = f"{handler.__module__}.{handler.__name__}"
				self.assertIn(path, frappe.get_hooks(hook, app_name="client_akivision"))

	def test_finance_schema_handles_both_installation_orders(self):
		settings_meta = frappe.get_meta("System Settings")
		purchase_meta = frappe.get_meta("Purchase Follow Up")
		with (
			patch.object(settings_meta, "has_field", return_value=False) as has_enabled_at,
			patch.object(purchase_meta, "has_field", return_value=False),
			patch.object(frappe.db, "exists", return_value=False) as has_purchase_follow_up,
			patch.object(frappe, "is_setup_complete", return_value=False),
			patch.object(finance_settings, "create_custom_fields") as create_fields,
			patch.object(frappe.db, "set_single_value") as set_single_value,
		):
			finance_settings.ensure_schema()
			self.assertEqual(set(create_fields.call_args.args[0]), {"System Settings"})

			has_enabled_at.return_value = True
			has_purchase_follow_up.return_value = True
			finance_settings.after_app_install("china_finance")
			self.assertEqual(set(create_fields.call_args.args[0]), {"Purchase Follow Up"})

			has_enabled_at.return_value = False
			finance_settings.ensure_schema()
			self.assertEqual(set(create_fields.call_args.args[0]), {"System Settings", "Purchase Follow Up"})
			self.assertEqual(create_fields.call_count, 3)
			set_single_value.assert_not_called()

	def test_finance_schema_preserves_existing_activation(self):
		fieldname = finance_settings.FINANCE_ENABLED_AT
		self.assertTrue(frappe.get_meta("System Settings").has_field(fieldname))
		with (
			patch.object(frappe, "is_setup_complete", return_value=True),
			patch.object(finance_settings, "create_custom_fields"),
			patch.object(frappe.db, "set_single_value") as set_single_value,
		):
			for enabled_at in (None, now_datetime()):
				with self.subTest(enabled_at=enabled_at), finance_enabled_since(enabled_at):
					finance_settings.ensure_schema()
					set_single_value.assert_not_called()

	def test_finance_setup_replaces_pre_wizard_time_in_the_saved_timezone(self):
		previous_time = get_datetime_in_timezone("Asia/Kolkata").replace(tzinfo=None)
		with (
			patch("frappe.utils.data.get_system_timezone", return_value="UTC"),
			finance_enabled_since(previous_time),
			patch.object(frappe.db, "set_single_value") as set_single_value,
		):
			before = now_datetime()
			finance_settings.initialize_on_setup(frappe._dict(timezone="UTC"))
			after = now_datetime()

		set_single_value.assert_called_once()
		doctype, fieldname, enabled_at = set_single_value.call_args.args
		self.assertEqual((doctype, fieldname), ("System Settings", finance_settings.FINANCE_ENABLED_AT))
		self.assertLessEqual(before, enabled_at)
		self.assertLessEqual(enabled_at, after)

	def test_finance_badges_wait_for_settings_field(self):
		fieldname = finance_settings.FINANCE_ENABLED_AT
		doctype = "China Sales Settlement"
		self.assertTrue(frappe.get_meta(doctype).has_field(service.SOURCE_FIELDS[doctype]))
		settings_meta = frappe.get_meta("System Settings")
		has_field = settings_meta.has_field
		with (
			patch.object(settings_meta, "has_field", side_effect=lambda name: name != fieldname and has_field(name)),
			patch.object(frappe, "get_system_settings", wraps=frappe.get_system_settings) as read_setting,
		):
			self.assertIsNone(service._draft_query(doctype, ["name"]))
			self.assertNotIn(call(fieldname), read_setting.call_args_list)

	def test_finance_requires_activation(self):
		for blank in (None, ""):
			with self.subTest(blank=blank), finance_enabled_since(blank):
				self.assertIsNone(finance_settings.get_enabled_at())
				self.assertIsNone(service._draft_query("China Sales Settlement", ["name"]))

	def test_automatic_delivery_query_keeps_permissions_and_source_filter(self):
		with patch.object(frappe.qb, "get_query", wraps=frappe.qb.get_query) as build:
			query = service._draft_query("Delivery Note", ["name"], names=["DN-1"])
		self.assertIsNotNone(query)
		call = next(c for c in build.call_args_list if c.args == ("Delivery Note",))
		self.assertFalse(call.kwargs["ignore_permissions"])
		self.assertEqual(
			call.kwargs["filters"],
			{
				"docstatus": 0,
				"custom_auto_fulfilment": 1,
				"name": ["in", ["DN-1"]],
			},
		)

	def test_invalid_page_or_unlisted_type(self):
		for dt, page, size in [("Sales Order", 0, 20), ("Sales Order", 1, 21), ("User", 1, 20)]:
			with self.subTest(doctype=dt, page=page, size=size), self.assertRaises(frappe.ValidationError):
				service.get_unread_draft_page(dt, page, size)
		self.assertEqual(service.get_unread_auto_draft_names("Sales Order", {"name": "SO-1"}), [])

	def test_legacy_fulfilment_counts_use_the_personal_counts(self):
		from client_akivision.utils.sales_order_auto_fulfilment import get_auto_draft_badge_counts

		counts = service.get_unread_auto_draft_counts()
		self.assertEqual(
			get_auto_draft_badge_counts(), {key: counts[key] for key in ("delivery_note", "work_order")}
		)

	def test_only_draft_purchase_shortages_count_as_unread(self):
		doctype = "Material Request"
		frappe.db.savepoint("unread_purchase_requests")
		self.addCleanup(frappe.db.rollback, save_point="unread_purchase_requests")
		baseline = service.unread_count(doctype)
		prefix = frappe.generate_hash(length=12)
		created = now_datetime()
		shortage, manual, transfer, submitted = (
			f"{prefix}-{label}" for label in ("shortage", "manual", "transfer", "submitted")
		)
		cases = [
			(shortage, created, "Purchase", 1, 0),
			(manual, created, "Purchase", 0, 0),
			(transfer, created, "Material Transfer", 1, 0),
			(submitted, created, "Purchase", 1, 1),
		]
		names = [shortage, manual, transfer, submitted]
		frappe.db.bulk_insert(
			doctype,
			["name", "creation", "material_request_type", "custom_production_shortage_request", "docstatus"],
			cases,
		)

		self.assertEqual(service.get_unread_auto_draft_counts()["material_request"], baseline + 1)
		self.assertEqual(service.get_unread_draft_page(doctype)["total"], baseline + 1)
		self.assertEqual(service.get_unread_auto_draft_names(doctype, names), [shortage])
		for name in names[1:]:
			self.assertFalse(service.mark_auto_draft_read(doctype, name)["read"])
		self.assertTrue(service.mark_auto_draft_read(doctype, shortage)["read"])
		self.assertEqual(service.get_unread_auto_draft_names(doctype, names), [])
		self.assertEqual(service.unread_count(doctype), baseline)

	def test_four_automatic_sources_and_finance_activation_boundary(self):
		from frappe.utils import add_days

		frappe.db.savepoint("unread_sources")
		self.addCleanup(frappe.db.rollback, save_point="unread_sources")
		start = now_datetime()
		self.enterContext(finance_enabled_since(start))
		for doctype in ("Delivery Note", "Work Order", "China Sales Settlement", "Purchase Follow Up"):
			with self.subTest(doctype=doctype):
				prefix = frappe.generate_hash(length=12)
				field = service.SOURCE_FIELDS[doctype]
				finance = field == "auto_reconciliation_statement"
				source = prefix + "-statement" if finance else 1
				rows = [
					(prefix + "-auto", start, source),
					(prefix + "-manual", start, None if finance else 0),
				]
				if finance:
					rows.append((prefix + "-old", add_days(start, -1), prefix + "-old-statement"))
				frappe.db.bulk_insert(doctype, ["name", "creation", field], rows)
				names = [row[0] for row in rows]
				self.assertEqual(service.get_unread_auto_draft_names(doctype, names), [names[0]])
				for name in names[1:]:
					self.assertFalse(service.mark_auto_draft_read(doctype, name)["read"])
				self.assertTrue(service.mark_auto_draft_read(doctype, names[0])["read"])
				self.assertEqual(service.get_unread_auto_draft_names(doctype, names), [])


class TestOrderReminders(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.original_user = frappe.session.user
		frappe.set_user("Administrator")
		frappe.db.savepoint("unread_users")
		cls.addClassCleanup(frappe.set_user, cls.original_user)
		cls.addClassCleanup(frappe.db.rollback, save_point="unread_users")
		cls.prefix = "UNREAD-" + frappe.generate_hash(length=8)
		cls.customer = cls.prefix + "-CUSTOMER"
		cls.other_customer = cls.prefix + "-OTHER"
		for customer in (cls.customer, cls.other_customer):
			frappe.get_doc({"doctype": "Customer", "name": customer, "customer_name": customer}).db_insert()
		cls.users = {}
		for label, roles in {
			"owner": ["Sales User", "AKI Sales Order Reader"],
			"manager": ["Sales Manager", "AKI Sales Order Reader"],
			"other_manager": ["Sales Manager", "AKI Sales Order Reader"],
			"viewer": ["Sales User", "AKI Sales Order Reader"],
			"restricted": ["Sales Manager"],
		}.items():
			user = f"{cls.prefix}-{label}@example.invalid".lower()
			frappe.get_doc(
				{
					"doctype": "User",
					"email": user,
					"first_name": label,
					"enabled": 1,
					"send_welcome_email": 0,
					"user_type": "System User",
					"roles": [{"role": role} for role in roles],
				}
			).insert()
			frappe.get_doc(
				{
					"doctype": "User Permission",
					"user": user,
					"allow": "Customer",
					"for_value": cls.other_customer if label == "other_manager" else cls.customer,
					"apply_to_all_doctypes": 0,
					"applicable_for": "Sales Order",
				}
			).insert()
			cls.users[label] = user
			cls.addClassCleanup(frappe.cache.hdel, "user_permissions", user)

	def setUp(self):
		frappe.set_user("Administrator")
		frappe.db.savepoint("unread_docs")
		self.addCleanup(frappe.set_user, "Administrator")
		self.addCleanup(frappe.db.rollback, save_point="unread_docs")

	def orders(self, number, owner="owner"):
		names = [f"{self.prefix}-{n:04}" for n in range(number)]
		now = now_datetime()
		company = frappe.db.get_value("Sales Order", {}, "company")
		frappe.db.bulk_insert(
			"Sales Order",
			[
				"name",
				"creation",
				"modified",
				"owner",
				"customer",
				"company",
				"po_no",
				"docstatus",
				service.MANUAL_ENTRY,
			],
			[
				(name, now, now, self.users[owner], self.customer, company, "PO-" + name, 0, 1)
				for name in names
			],
		)
		return names

	def test_different_readers_scope_lifecycle_and_realtime(self):
		(name,) = self.orders(1)
		doc = frappe.get_doc("Sales Order", name)
		with patch("frappe.publish_realtime") as publish:
			service.draft_changed(doc)
		test_rooms = {"user:" + user for user in self.users.values()}
		self.assertEqual(
			{c.kwargs["room"] for c in publish.call_args_list} & test_rooms,
			{
				"user:" + self.users["owner"],
				"user:" + self.users["manager"],
			},
		)
		self.assertTrue(
			all(
				c.args == (service.CHANGED_EVENT, {}) and c.kwargs["after_commit"]
				for c in publish.call_args_list
			)
		)

		for label in ("owner", "manager", "viewer", "restricted"):
			frappe.set_user(self.users[label])
			self.assertEqual(frappe.has_permission("Sales Order", "read", doc=name), label != "restricted")
			expected = [name] if label in ("owner", "manager") else []
			self.assertEqual(service.get_unread_auto_draft_names("Sales Order", [name]), expected)
			self.assertEqual([r.name for r in service.get_unread_draft_page("Sales Order")["rows"]], expected)
			self.assertEqual(service.get_unread_auto_draft_counts()["sales_order"], len(expected))

		frappe.set_user(self.users["viewer"])
		self.assertFalse(service.mark_auto_draft_read("Sales Order", name)["read"])
		frappe.set_user(self.users["restricted"])
		with self.assertRaises(frappe.PermissionError):
			service.mark_auto_draft_read("Sales Order", name)

		frappe.set_user(self.users["owner"])
		with patch("frappe.publish_realtime") as publish:
			self.assertTrue(service.mark_auto_draft_read("Sales Order", name)["read"])
			self.assertTrue(service.mark_auto_draft_read("Sales Order", name)["read"])
			changes = [event for event in publish.call_args_list if event.args[0] == service.CHANGED_EVENT]
			self.assertEqual(
				changes,
				[call(service.CHANGED_EVENT, {}, room="user:" + self.users["owner"], after_commit=True)],
			)
		self.assertEqual(service.get_unread_auto_draft_counts()["sales_order"], 0)
		frappe.set_user(self.users["manager"])
		self.assertEqual(service.get_unread_draft_page("Sales Order")["total"], 1)
		self.assertTrue(service.mark_auto_draft_read("Sales Order", name)["read"])
		self.assertEqual(
			frappe.db.count(
				service.READ_RECORD, {"reference_name": name, "reference_doctype": "Sales Order"}
			),
			2,
		)
		self.assertEqual(service.get_unread_auto_draft_counts()["sales_order"], 0)

	def test_pagination_and_manager_who_also_created_the_orders(self):
		names = self.orders(501, "manager")
		frappe.set_user(self.users["manager"])
		for size in (20, 100, 500):
			with self.subTest(size=size):
				first = service.get_unread_draft_page("Sales Order", 1, size)
				last = service.get_unread_draft_page("Sales Order", 501 // size + 1, size)
				self.assertEqual(first["total"], 501)
				self.assertEqual([r.name for r in first["rows"]], list(reversed(names))[:size])
				self.assertEqual([r.name for r in last["rows"]], names[:1])
				self.assertEqual(last["rows"][0].po_no, "PO-" + names[0])
		self.assertTrue(service.mark_auto_draft_read("Sales Order", names[0])["read"])
		self.assertEqual(service.get_unread_draft_page("Sales Order", 2, 500), {"rows": [], "total": 500})
		for status in (1, 2):
			frappe.db.set_value("Sales Order", names[1], "docstatus", status)
			self.assertEqual(service.get_unread_auto_draft_counts()["sales_order"], 499)
			self.assertFalse(service.mark_auto_draft_read("Sales Order", names[1])["read"])
		frappe.db.delete("Sales Order", {"name": names[2]})
		self.assertEqual(service.get_unread_auto_draft_counts()["sales_order"], 498)

	def test_manager_with_customer_user_permission_only_sees_permitted_orders(self):
		allowed, other = self.orders(2)
		customer = frappe.db.get_value("Sales Order", {"customer": ["!=", self.customer]}, "customer")
		frappe.db.set_value("Sales Order", other, "customer", customer)
		frappe.set_user(self.users["manager"])
		self.assertEqual(service.get_unread_auto_draft_names("Sales Order", [allowed, other]), [allowed])
		self.assertEqual(service.get_unread_draft_page("Sales Order")["total"], 1)
		with self.assertRaises(frappe.PermissionError):
			service.mark_auto_draft_read("Sales Order", other)

	def test_warehouse_permissions_filter_mixed_rows_before_count_and_pagination(self):
		manager = self.users["manager"]
		warehouse, other = frappe.get_all("Warehouse", {"is_group": 0, "disabled": 0}, pluck="name", limit=2)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": manager,
				"allow": "Warehouse",
				"for_value": warehouse,
				"apply_to_all_doctypes": 0,
				"applicable_for": "Sales Order",
				"hide_descendants": 1,
			}
		).insert()
		self.addCleanup(frappe.cache.hdel, "user_permissions", manager)
		names = self.orders(23)
		frappe.db.set_value("Sales Order", {"name": ["in", names]}, "set_warehouse", warehouse)
		blank, mixed = names[-2:]
		rows = [(name + "-1", name, "Sales Order", "items", warehouse) for name in names if name != blank]
		rows += [
			(mixed + "-2", mixed, "Sales Order", "items", other),
			(blank + "-1", blank, "Sales Order", "items", None),
		]
		frappe.db.bulk_insert("Sales Order Item", ["name", "parent", "parenttype", "parentfield", "warehouse"], rows)
		frappe.set_user(manager)
		get_setting = frappe.get_system_settings
		for strict in (False, True):
			with (
				self.subTest(strict=strict),
				patch.object(frappe, "get_system_settings", side_effect=lambda key:
					strict if key == "apply_strict_user_permissions" else get_setting(key)
				),
			):
				expected = list(reversed(names[:-2] if strict else names[:-1]))
				self.assertFalse(frappe.has_permission("Sales Order", doc=mixed))
				self.assertEqual(frappe.has_permission("Sales Order", doc=blank), not strict)
				self.assertCountEqual(service.get_unread_auto_draft_names("Sales Order", names), expected)
				self.assertEqual(service.get_unread_auto_draft_counts()["sales_order"], len(expected))
				for page_no in (1, 2):
					page = service.get_unread_draft_page("Sales Order", page_no)
					self.assertEqual(page["total"], len(expected))
					start = 20 * (page_no - 1)
					self.assertEqual([row.name for row in page["rows"]], expected[start : start + 20])
				with self.assertRaises(frappe.PermissionError):
					service.mark_auto_draft_read("Sales Order", mixed)

	def test_customer_reassignment_refreshes_previous_and_current_readers(self):
		source = frappe.get_doc("Sales Order", frappe.db.get_value("Sales Order", {}, "name"))
		order = frappe.copy_doc(source)
		order.docstatus = 0
		order.naming_series = self.prefix + "-"
		order.po_no = self.prefix + "-REASSIGN"
		order.customer = self.customer
		with patch("frappe.enqueue"):
			order.insert()
			frappe.db.set_value("Sales Order", order.name, service.MANUAL_ENTRY, 1)
			order.reload()
			order.customer = self.other_customer
			with patch("frappe.publish_realtime") as publish:
				order.save()

		events = [event for event in publish.call_args_list if event.args[0] == service.CHANGED_EVENT]
		rooms = [event.kwargs["room"] for event in events]
		for label in ("manager", "other_manager"):
			self.assertEqual(rooms.count("user:" + self.users[label]), 1)
		self.assertNotIn("user:" + self.users["restricted"], rooms)
		self.assertTrue(all(event.args[1] == {} and event.kwargs["after_commit"] for event in events))
		for label, names in [("manager", []), ("other_manager", [order.name])]:
			frappe.set_user(self.users[label])
			self.assertEqual(service.get_unread_auto_draft_names("Sales Order", [order.name]), names)

	def test_reviewer_with_explicit_read_share_sees_only_that_draft(self):
		doctype = "Purchase Follow Up"
		user = self.users["other_manager"]
		shared, other = (self.prefix + suffix for suffix in ("-SHARED", "-OTHER-DRAFT"))
		start = now_datetime()
		frappe.db.bulk_insert(
			doctype, ["name", "creation", "auto_reconciliation_statement"],
			[(name, start, name + "-SOURCE") for name in (shared, other)],
		)
		frappe.share.add(doctype, shared, user=user)
		frappe.set_user(user)
		self.assertFalse(frappe.permissions.get_role_permissions(doctype, user=user).get("read"))
		self.assertTrue(frappe.has_permission(doctype, doc=shared))
		self.assertFalse(frappe.has_permission(doctype, doc=other))
		with finance_enabled_since(start):
			self.assertEqual(service.get_unread_auto_draft_names(doctype, [shared, other]), [shared])
			self.assertEqual(service.get_unread_draft_page(doctype)["total"], 1)

	def test_purchase_draft_permissions_and_personal_read_revision(self):
		doctype = "Purchase Order"
		viewer = self.users["viewer"]
		frappe.get_doc("User", viewer).add_roles("Purchase Manager")
		frappe.db.set_single_value("AKI Permission Settings", {"enabled": 1, "procurement_scope": "Creator"})
		company, other_company = frappe.get_all("Company", pluck="name", limit=2)
		frappe.get_doc(dict(
			doctype="User Permission", user=viewer, allow="Company", for_value=company,
			apply_to_all_doctypes=0, applicable_for=doctype, hide_descendants=1,
		)).insert()
		self.addCleanup(frappe.cache.hdel, "user_permissions", viewer)
		allowed, denied, other_buyer = (
			self.prefix + suffix for suffix in ("-PO-ALLOWED", "-PO-DENIED", "-PO-OTHER-BUYER")
		)
		revision = frappe.generate_hash(length=32)
		for name, company_name, owner in (
			(allowed, company, viewer), (denied, other_company, viewer), (other_buyer, company, "Administrator"),
		):
			frappe.get_doc(dict(
				doctype=doctype, name=name, company=company_name, owner=owner, creation=now_datetime(),
				**{service.DRAFT_REVISION: revision},
			)).db_insert()
		frappe.set_user(viewer)
		unread = service.get_unread_auto_draft_names
		names = [allowed, denied, other_buyer]
		self.assertEqual(unread(doctype, names), [allowed])
		for denied_name in (denied, other_buyer):
			with self.assertRaises(frappe.PermissionError):
				service.mark_auto_draft_read(doctype, denied_name, revision)
		self.assertTrue(service.mark_auto_draft_read(doctype, allowed, revision)["read"])
		self.assertEqual(unread(doctype, names), [])
		frappe.set_user("Administrator")
		self.assertCountEqual(unread(doctype, names), names)

	def test_only_native_first_save_sets_origin(self):
		initial = service.unread_count("Sales Order")
		source = frappe.get_doc("Sales Order", frappe.db.get_value("Sales Order", {}, "name"))
		for mode in ("desk", "import", "api"):
			doc = frappe.copy_doc(source)
			doc.docstatus = 0
			doc.naming_series = self.prefix + "-"
			doc.name = "new-sales-order-" + frappe.generate_hash(length=8)
			doc.po_no = self.prefix + "-" + mode
			doc.set(service.MANUAL_ENTRY, int(mode != "desk"))
			path = "/api/method/" + service.SAVEDOCS if mode != "api" else "/api/resource/Sales Order"
			request = Request.from_values(path=path, method="POST")
			with (
				patch.dict(frappe.form_dict, cmd=service.SAVEDOCS, action="Save"),
				patch.object(frappe.local, "request", request, create=True),
				# Local proxies store attributes outside __dict__. Preserve an existing RPC response.
				patch.object(frappe.local, "response", frappe._dict(docs=[]), create=not hasattr(frappe.local, "response")),
				patch.dict(frappe.flags, in_import=mode == "import"),
				patch("frappe.enqueue"),
			):
				if mode == "api":
					doc.insert()
					name = doc.name
				else:
					savedocs(frappe.as_json(doc.as_dict()), "Save")
					name = frappe.local.response.docs[0].name
				order = frappe.get_doc("Sales Order", name)
				self.assertEqual(order.get(service.MANUAL_ENTRY), int(mode == "desk"), mode)
				order.set(service.MANUAL_ENTRY, int(mode != "desk"))
				order.save()
				self.assertEqual(
					frappe.db.get_value("Sales Order", name, service.MANUAL_ENTRY), int(mode == "desk")
				)
		self.assertEqual(service.unread_count("Sales Order"), initial + 1)
		name = frappe.db.get_value("Sales Order", {"po_no": self.prefix + "-desk"}, "name")
		with patch("frappe.publish_realtime") as publish:
			frappe.get_doc("Sales Order", name).discard()
		self.assertTrue(any(event.args[0] == service.CHANGED_EVENT for event in publish.call_args_list))
		self.assertEqual(service.unread_count("Sales Order"), initial)
