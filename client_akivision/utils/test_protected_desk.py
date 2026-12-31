"""Read-only regression checks for Desk while the temporary guard is active."""

import json
import unittest
from collections import defaultdict
from copy import deepcopy
from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import frappe
from werkzeug.wrappers import Request

from client_akivision.utils import amount_fields
from client_akivision.utils import amount_guard as guard
from client_akivision.utils import inventory_navigation as nav
from client_akivision.utils import job_scope, purchase_price_entry


class TestProtectedDesk(unittest.TestCase):
	def setUp(self):
		self.enterContext(patch.object(frappe.local, "session", frappe._dict(user="desk@example.test")))
		self.enterContext(patch.object(frappe.local, "flags", frappe._dict()))
		self.enterContext(patch.object(frappe.local, "request_cache", defaultdict(dict)))
		self.enterContext(patch.object(frappe.local, "message_log", []))
		self.protection = self.enterContext(patch.object(guard.policy, "enabled", return_value=True))
		self.enterContext(patch.object(nav.jobs, "assigned", return_value=set()))

	def test_login_notes_stay_unread_and_out_of_the_protected_response(self):
		notes = [
			{"title": "private", "content": "amount", "notify_on_every_login": every_login}
			for every_login in (False, True)
		]
		original = deepcopy(notes)
		for enabled in (True, False):
			boot = frappe._dict(notes=notes)
			with patch.object(guard.policy, "context", return_value={"enabled": enabled}):
				guard.policy.boot(boot)
			self.assertEqual(boot.notes, [] if enabled else original)
			self.assertEqual(notes, original)

	def test_access_checks_skip_pending_queries_and_share_company_permission_lookups(self):
		policy = guard.policy
		self.protection.return_value = False
		now = datetime(2026, 12, 31, 21, tzinfo=ZoneInfo("Asia/Shanghai"))
		grant = frappe._dict(company="Company A", expires_on="2026-12-31", purchase=1, review_purchase=1)
		with (
			patch.object(policy, "_site_now", return_value=now),
			patch.object(policy, "native_access_version", return_value="same-native-access"),
			patch.object(purchase_price_entry, "is_buyer", return_value=True),
			patch.object(job_scope, "companies", return_value={"Company A"}),
			patch.object(frappe, "has_permission", side_effect=lambda dt, action, **kw: dt != "Company" or action == "select") as permission,
			patch.object(frappe, "get_all", return_value=[grant]) as get_all,
			patch.object(frappe.db, "table_exists", return_value=True),
			patch.object(frappe.db, "get_value", return_value=1),
			patch.object(frappe.db, "exists", return_value=True) as exists,
		):
			checked = policy.current_access(check_only="1")
			exists.assert_not_called()
			self.assertNotIn("pending", checked)
			self.assertEqual(checked["review"]["Purchase Order"], ["Company A"])
			self.assertEqual(checked["purchase_entry"]["Purchase Order"], ["Company A"])
			self.assertEqual(checked["grants"], {})
			self.assertEqual(checked["next_expiry_at_ms"], int(datetime(2026, 12, 31, 16, tzinfo=UTC).timestamp() * 1000))
			get_all.assert_called_once()
			self.assertEqual(get_all.call_args.kwargs["filters"]["user"], frappe.session.user)
			self.assertEqual(
				[call.args for call in permission.call_args_list if call.args[0] == "Company"],
				[("Company", "read"), ("Company", "select")],
			)

			full = policy.current_access()
			self.assertEqual(full.pop("pending"), {"Sales Order": True, "Purchase Order": True})
			self.assertEqual(full, checked)
			self.assertEqual(exists.call_count, 2)

	def test_access_expiry_uses_the_sites_next_midnight_and_visible_nonempty_grants(self):
		policy = guard.policy
		zone = ZoneInfo("America/New_York")
		rows = [
			frappe._dict(company="Company A", expires_on="2026-03-08", purchase=1),
			frappe._dict(company="Company B", expires_on="2026-03-16", sales=1),
			frappe._dict(company="No grants", expires_on="2026-03-07"),
			frappe._dict(company="Outside scope", expires_on="2026-03-07", purchase=1),
		]
		with (
			patch.object(policy, "_site_now", return_value=datetime(2026, 3, 7, 12, tzinfo=zone)) as clock,
			patch.object(policy, "native_access_version", return_value="same-native-access"),
			patch.object(purchase_price_entry, "access", return_value={}),
			patch.object(job_scope, "can_read_or_select_company", side_effect=lambda user, co: co != "Outside scope"),
			patch("client_akivision.utils.kpi_page_permissions.protected_dashboard_grants", return_value={}),
			patch.object(frappe, "get_all", return_value=rows),
			patch.object(frappe.db, "table_exists", return_value=True),
			patch.object(frappe.db, "get_value", return_value=1),
		):
			before = policy.current_access(check_only=1)
			self.assertIn("Company A", before["grants"])
			self.assertNotIn("Outside scope", before["grants"])
			# Daylight saving starts on the grant's last day. The next midnight uses the new offset.
			self.assertEqual(before["next_expiry_at_ms"], int(datetime(2026, 3, 9, 4, tzinfo=UTC).timestamp() * 1000))
			clock.return_value = datetime(2026, 3, 9, 0, tzinfo=zone)
			policy.invalidate()
			after = policy.current_access(check_only=1)
			self.assertEqual(after["grants"], {"Company B": ["sales"]})
			self.assertEqual(after["server_now_ms"], before["next_expiry_at_ms"])
			self.assertGreater(after["next_expiry_at_ms"], after["server_now_ms"])

	def test_loaded_order_rejects_amount_permission_changes_before_saving(self):
		policy = guard.policy
		persisted = frappe.get_doc({
			"doctype": "Sales Order", "name": "QA-SO", "company": "Test",
			"items": [{"name": "QA-LINE", "item_code": "QA-ITEM", "uom": "Nos", "qty": 2, "rate": 100}],
		})
		with (
			patch.object(policy, "grants", return_value={}) as grants,
			patch.object(policy, "native_access_version", return_value="original-native-access") as native,
		):
			doc = amount_fields.sanitize_document(persisted.as_dict())
			self.assertNotIn("rate", doc["items"][0])
			self.assertIn(amount_fields.FORM_ACCESS_VERSION, doc["__onload"])
			draft = frappe.get_doc(frappe.parse_json(frappe.as_json(doc)))
			draft._doc_before_save = persisted
			draft.items[0].rate = 0
			frappe.flags.aki_protected_save = "Sales Order"
			amount_fields.protect_inputs(draft)
			self.assertEqual(draft.items[0].rate, 100)

			grants.return_value = {"Test": {"sales"}}
			draft.items[0].rate = 0
			with self.assertRaises(frappe.ValidationError):
				amount_fields.protect_inputs(draft)
			self.assertEqual(persisted.items[0].rate, 100)

			# A newly loaded, authorized form may still intentionally change its price.
			fresh = frappe.get_doc(amount_fields.sanitize_document(persisted.as_dict()))
			fresh._doc_before_save = persisted
			fresh.items[0].rate = 85
			amount_fields.protect_inputs(fresh)
			self.assertEqual(fresh.items[0].rate, 85)
			native.return_value = "changed-native-access"
			with self.assertRaises(frappe.ValidationError):
				amount_fields.protect_inputs(fresh)

			# Even with the guard off, an older protected form needs fresh data.
			self.protection.return_value = False
			frappe.flags.pop("aki_protected_save")
			with self.assertRaises(frappe.ValidationError):
				amount_fields.protect_inputs(draft)
			draft.get("__onload").pop(amount_fields.FORM_ACCESS_VERSION)
			with self.assertRaises(frappe.ValidationError):
				amount_fields.protect_inputs(draft)

	def test_native_access_version_tracks_fields_actions_and_user_scope(self):
		policy = guard.policy
		actions = {"read": 1, "write": 1, "submit": 1}
		scopes = {"Company": [
			{"doc": "Test", "is_default": 1}, {"doc": "Other", "is_default": 0},
		]}
		model_fields = ["qty", "rate"]
		with (
			patch.object(policy, "ORDER_ACCESS_FORMS", ("Purchase Order",)),
			patch("frappe.get_roles", return_value=["Purchase User", "Stock User"]) as roles,
			patch("frappe.permissions.get_role_permissions", return_value=actions),
			patch("frappe.permissions.get_user_permissions", return_value=scopes),
			patch("frappe.model.get_permitted_fields", return_value=model_fields),
		):
			# Read a fresh revision for each simulated request.
			def version():
				return policy.native_access_version.__wrapped__(frappe.session.user)

			original = version()
			roles.return_value.reverse()
			scopes["Company"].reverse()
			scopes["Company"][0]["is_default"] = 1
			self.assertEqual(original, version())

			model_fields.remove("rate")
			self.assertNotEqual(original, version())
			model_fields.append("rate")
			actions["submit"] = 0
			self.assertNotEqual(original, version())
			actions["submit"] = 1
			scopes["Company"].pop()
			self.assertNotEqual(original, version())

	def test_filter_both_public_and_personal_layouts_without_overwriting_cached_page(self):
		blocks = [
			{"type": kind, "data": {kind + "_name": kind}}
			for kind in (
				"card",
				"shortcut",
				"chart",
				"number_card",
				"quick_list",
				"custom_block",
				"onboarding",
			)
		]
		pages = [
			{"name": "Manufacturing", "public": 1, "content": json.dumps(blocks)},
			{"name": "Personal", "public": 0, "content": blocks},
			{"name": "Invalid", "content": "{invalid"},
			{
				"name": "Partial",
				"content": [None, {}, {"type": "card", "data": {"card_name": []}}, blocks[1]],
			},
		]
		cached = {"pages": pages, "has_access": True, "has_create_access": True}
		before = deepcopy(cached)
		boot = {"workspaces": cached, "dashboards": ["Manufacturing"]}
		nav._protect_workspaces(boot)
		self.assertEqual(cached, before)
		self.assertEqual(boot["dashboards"], [])
		layout = boot["workspaces"]
		self.assertFalse(layout["has_access"] or layout["has_create_access"])
		self.assertEqual([p["content"] for p in layout["pages"]], [blocks[:2], blocks[:2], [], [blocks[1]]])

	def test_sidebar_keeps_authorized_business_links_and_restores_dashboard_when_off(self):
		request = Request.from_values(base_url="https://desk.example.test", path="/desk")
		self.enterContext(
			patch.object(frappe.local, "request", request, create=not hasattr(frappe.local, "request"))
		)
		self.enterContext(patch.object(nav, "_apply_job_rules", return_value=set()))
		self.enterContext(patch.object(nav.policy, "roles", return_value={"Manufacturing User"}))
		self.enterContext(patch.object(nav.policy, "can_view_inventory_value", return_value=False))
		self.enterContext(patch.object(nav.policy, "protect_amounts", return_value=False))
		items = [
			{"type": "Link", "link_type": "DocType", "link_to": "Work Order"},
			{"type": "Link", "link_type": "Dashboard", "link_to": "Manufacturing"},
			{"type": "Link", "link_type": "URL", "link_to": "/desk/dashboard-view/Manufacturing"},
			{"type": "Link", "link_type": "URL", "url": "/desk/dashboard-view/Manufacturing"},
			{"type": "Link", "link_type": "URL", "url": "/app/dashboard-view/Stock", "link_to": "Stock"},
			{
				"type": "Link",
				"link_type": "URL",
				"url": "https://desk.example.test/desk/dashboard-view/Selling",
			},
			{"type": "Link", "link_type": "URL", "url": "/desk/work-order"},
		]
		icons = [
			*items[:2],
			{"link_type": "External", "link": "/desk/page/dashboard-view/Stock"},
			{"link_type": "External", "link": "https://external.example.test/desk/dashboard-view/Stock"},
		]
		for enabled in (True, False):
			self.protection.return_value = enabled
			boot = {
				"sysdefaults": {"setup_complete": True},
				"user": {"can_read": ["Work Order"]},
				"aki_permission_policy": {},
				"workspace_sidebar_item": {"manufacturing": {"items": deepcopy(items)}},
				"desktop_icons": deepcopy(icons),
				"page_info": {"dashboard-view": {}, "desktop": {}},
			}
			nav.configure(boot)
			expected = [items[0], items[-1]] if enabled else items
			self.assertEqual(
				boot["workspace_sidebar_item"]["manufacturing"]["items"],
				[dict(row, idx=idx) for idx, row in enumerate(expected, start=1)],
			)
			self.assertEqual(boot["desktop_icons"], [icons[0], icons[-1]] if enabled else icons)
			self.assertEqual("dashboard-view" in boot["aki_permission_policy"]["denied_pages"], enabled)
			self.assertIn("desktop", boot["page_info"])

	def test_page_response_keeps_permitted_links_only_and_never_requests_chart_settings(self):
		links = [
			{"type": "DocType", "link_to": "Work Order"},
			{"type": "DocType", "link_to": "Work Order", "doc_view": "New"},
			{"type": "DocType", "link_to": "Sales Invoice"},
			{"type": "Page", "link_to": "dashboard-view"},
			{"type": "Dashboard", "link_to": "Manufacturing"},
			{"type": "URL", "link_to": "Stock", "url": "/desk/dashboard-view/Stock"},
		]
		groups = ("charts", "number_cards", "quick_lists", "custom_blocks", "onboardings")
		data = {key: {"items": [{"label": "hidden"}]} for key in groups}
		data["cards"] = {"items": [{"links": links}, {"links": links[1:]}]}
		data["shortcuts"] = {"items": links}
		boot = {"user": {"can_read": ["Work Order"]}, "page_info": {nav.kpi.DASHBOARD_PAGE: {}}}
		self.enterContext(patch.object(nav, "_workspace_permissions", return_value=boot))
		original = self.enterContext(patch("frappe.desk.desktop.get_desktop_page"))
		builder = self.enterContext(patch("frappe.desk.desktop.Workspace"))
		self.enterContext(patch("frappe.desk.desktop.get_table_with_counts", return_value={}))
		workspace = builder.return_value
		workspace.doc = frappe._dict(public=1)
		workspace.workspace_manager = False
		workspace.is_permitted.return_value = True
		workspace.get_links.return_value = deepcopy(data["cards"]["items"])
		workspace.get_shortcuts.return_value = deepcopy(links)
		for enabled in (True, False):
			self.protection.return_value = enabled
			original.return_value = deepcopy(data)
			result = nav.get_desktop_page(json.dumps({"name": "Manufacturing"}))
			if enabled:
				original.assert_not_called()
				builder.assert_called_once_with({"name": "Manufacturing"}, minimal=True)
				workspace.build_workspace.assert_not_called()
				for key in groups:
					self.assertEqual(result[key], {"items": []})
				self.assertEqual(result["cards"]["items"], [{"links": links[:1]}])
				self.assertEqual(result["shortcuts"]["items"], links[:1])
			else:
				original.assert_called_once()
				self.assertEqual(result, data)

	def test_protected_page_does_not_parse_the_stored_layout_again(self):
		from frappe.desk.desk_views import DeskViews
		from frappe.desk.desktop import Workspace

		doc = frappe._dict(public=1, hide_custom=1, shortcuts=[], get_link_groups=lambda: [])
		self.enterContext(patch.object(frappe, "get_cached_doc", return_value=doc))
		self.enterContext(
			patch.object(frappe, "get_user", return_value=frappe._dict(name=frappe.session.user))
		)
		self.enterContext(patch.object(frappe, "get_roles", return_value=[]))
		self.enterContext(patch.object(Workspace, "get_cached", return_value=[]))
		self.enterContext(patch.object(Workspace, "is_permitted", return_value=True))
		self.enterContext(patch.object(DeskViews, "get_allowed_pages", return_value={}))
		self.enterContext(patch.object(DeskViews, "get_allowed_reports", return_value={}))
		self.enterContext(patch("frappe.desk.desktop.get_table_with_counts", return_value={}))
		self.enterContext(patch.object(nav, "_workspace_permissions", return_value={}))
		for content in ("{invalid", "[null]", '[{"type":"onboarding","data":{}}]'):
			with self.subTest(content=content):
				doc.content = content
				data = nav.get_desktop_page('{"name":"Personal"}')
				self.assertEqual(data["cards"], {"items": []})
				self.assertEqual(data["shortcuts"], {"items": []})
				self.assertEqual(doc.content, content)

	def test_minimal_workspace_checks_roles_and_private_ownership_before_listing_links(self):
		with patch("frappe.desk.desktop.Workspace") as builder:
			workspace = builder.return_value
			workspace.workspace_manager = False
			workspace.doc = frappe._dict(public=1)
			workspace.is_permitted.return_value = False
			with self.assertRaises(frappe.PermissionError):
				nav.get_desktop_page('{"name":"Restricted"}')
			workspace.workspace_manager = True
			workspace.doc = frappe._dict(public=0, for_user="other@example.test")
			with self.assertRaises(frappe.PermissionError):
				nav.get_desktop_page('{"name":"Private","public":1}')
			workspace.get_links.assert_not_called()
			workspace.get_shortcuts.assert_not_called()

	def test_missing_workspace_keeps_the_retry_response(self):
		with patch("frappe.desk.desktop.Workspace", side_effect=frappe.DoesNotExistError):
			self.assertEqual(nav.get_desktop_page('{"name":"Missing"}'), {})

	def authorize(self, endpoint, method="GET", path=None, **kwargs):
		request = Request.from_values(path=path or f"/api/method/{endpoint}", method=method)
		with (
			patch.object(frappe.local, "request", request, create=not hasattr(frappe.local, "request")),
			patch.object(frappe.local, "form_dict", frappe._dict(kwargs)),
		):
			guard.authorize()
			return frappe.flags.aki_amount_route

	def test_desktop_fallback_does_not_open_other_pages_or_unapproved_kpis(self):
		cmd = "frappe.desk.desk_page.getpage"
		self.assertEqual(self.authorize(cmd, name="desktop"), cmd)
		self.assertEqual(self.authorize("", path="/deeplinkerp-app-icon"), "desk")
		with self.assertRaises(frappe.PermissionError):
			self.authorize("", "POST", path="/deeplinkerp-app-icon")
		with patch.object(guard.kpi, "can_open_dashboard", return_value=False):
			for page in ("dashboard-view", guard.kpi.DASHBOARD_PAGE):
				with self.assertRaises(frappe.PermissionError):
					self.authorize(cmd, name=page)
		frappe.session.user = "Guest"
		with self.assertRaises(frappe.PermissionError):
			self.authorize(cmd, name="desktop")

	def test_native_history_flush_is_write_only_and_bound_to_session(self):
		cmd = guard.ROUTE_HISTORY
		row = {"route": "manufacturing", "creation": "2026-12-22 08:00:00"}
		self.assertEqual(self.authorize(cmd, "POST", routes=json.dumps([row])), cmd)
		self.assertEqual(guard.filter_payload({"message": [row]}, cmd), {})
		for invalid in (None, "{", row, [dict(row, user="other@example.test")], [dict(row, route=42)]):
			with self.assertRaises(frappe.PermissionError):
				self.authorize(cmd, "POST", routes=invalid)
		with self.assertRaises(frappe.PermissionError):
			self.authorize(cmd, routes=[row])
		with self.assertRaises(frappe.PermissionError):
			self.authorize(cmd, "POST", path="/", cmd=cmd, routes=[row])
		frappe.session.user = "Guest"
		with self.assertRaises(frappe.PermissionError):
			self.authorize(cmd, "POST", routes=[row])

	def test_notification_response_has_only_a_count_or_expiry_marker(self):
		cmd = guard.BADGE_STATE
		self.assertEqual(self.authorize(cmd), cmd)
		for key in ("message", "data"):
			payload = {
				key: {"unread_count": 3, "latest": {"subject": "private"}},
				"_server_messages": "private",
			}
			self.assertEqual(guard.filter_payload(payload, cmd), {key: {"unread_count": 3, "latest": None}})
			payload[key]["session_expired"] = True
			self.assertEqual(guard.filter_payload(payload, cmd), {key: {"session_expired": True}})
		for value in (-1, True, "private", None):
			with self.assertRaises(frappe.PermissionError):
				guard.filter_payload({"message": {"unread_count": value}}, cmd)

	def test_detail_and_statistics_endpoints_stay_blocked(self):
		access = "client_akivision.utils.amount_protection.current_access"
		self.assertEqual(self.authorize(access), access)
		for cmd in (
			"frappe.desk.doctype.note.note.mark_as_seen",
			"frappe.desk.doctype.note.note.reset_notes",
			"frappe.desk.doctype.notification_log.notification_log.get_notification_logs",
			"frappe.desk.doctype.event.event.get_events",
			"frappe.desk.doctype.route_history.route_history.frequently_visited_links",
			"frappe.desk.doctype.number_card.number_card.get_result",
			"frappe.desk.doctype.dashboard_chart.dashboard_chart.get",
		):
			with self.subTest(cmd=cmd), self.assertRaises(frappe.PermissionError):
				self.authorize(cmd)
		with self.assertRaises(frappe.PermissionError):
			self.authorize("frappe.client.get", doctype="Dashboard Settings")
