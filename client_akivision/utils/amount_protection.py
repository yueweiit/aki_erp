"""Temporary monetary authorization. This layer can only narrow existing permissions."""

from hashlib import sha256

import frappe
from frappe import _
from frappe.utils import cint, getdate, nowdate
from frappe.utils.caching import request_cache

SETTINGS = "AKI Temporary Amount Protection"
GRANT = "AKI Amount Grant"
REVIEW = "AKI Price Review"
INTERNAL = {SETTINGS, GRANT, REVIEW}
CATEGORIES = ("sales", "purchase", "cost", "finance", "profit")
ORDERS = {"Sales Order": "sales", "Purchase Order": "purchase"}
ORDER_ACCESS_FORMS = (
	"Sales Order", "Delivery Note", "Quotation", "Sales Invoice",
	"Purchase Order", "Purchase Receipt", "Supplier Quotation", "Purchase Invoice",
)
RIGHTS = (*CATEGORIES, "review_sales", "review_purchase", "allow_output")
CHANGED = "aki_amount_protection_changed"
ADMIN = "Administrator"


def reject(message, exc=frappe.ValidationError):
	# Only policy messages without business values may pass the response guard.
	frappe.flags.aki_amount_notice = message
	frappe.throw(message, exc)


def require_admin():
	if frappe.session.user != ADMIN:
		reject(_("Only Administrator may manage temporary amount protection."), frappe.PermissionError)


def settings_permission(doc, user=None, **kwargs):
	if (user or frappe.session.user) != ADMIN:
		return False


def settings_condition(user=None, **kwargs):
	return "" if (user or frappe.session.user) == ADMIN else "1=0"


def enabled(*, lock=False):
	# Settings are never cached across requests. A deployment awaiting schema sync
	# has no Single yet. Never interpret a database exception as an opt-out.
	if lock:
		if not frappe.db.exists("DocType", SETTINGS):
			return False
		if lock == "shared" and frappe.db.db_type == "mariadb":
			# Reviewing different orders can proceed together. A settings save
			# still acquires an exclusive lock on the same row.
			rows = frappe.db.sql(
				"SELECT value FROM tabSingles WHERE doctype=%s AND field='enabled' LOCK IN SHARE MODE",
				SETTINGS,
			)
			return bool(rows and cint(rows[0][0]))
		return bool(cint(frappe.db.get_single_value(SETTINGS, "enabled", for_update=True)))
	if frappe.flags.get("aki_amount_enabled") is None:
		value = frappe.db.get_value(
			"Singles", {"doctype": SETTINGS, "field": "enabled"}, "value", order_by=None
		)
		frappe.flags.aki_amount_enabled = bool(cint(value))
	return frappe.flags.aki_amount_enabled


def invalidate():
	for key in ("aki_amount_enabled", "aki_amount_grants"):
		frappe.flags.pop(key, None)


def grants(user=None):
	user = user or frappe.session.user
	cache = frappe.flags.setdefault("aki_amount_grants", {})
	if user not in cache:
		cache[user] = {}
		if user != "Guest" and frappe.db.table_exists(GRANT) and frappe.db.get_value("User", user, "enabled"):
			rows = frappe.get_all(
				GRANT,
				filters={"parent": SETTINGS, "parenttype": SETTINGS, "parentfield": "grants", "user": user},
				fields=["company", "expires_on", *RIGHTS],
			)
			for row in rows:
				if not row.expires_on or getdate(row.expires_on) >= getdate(nowdate()):
					cache[user][row.company] = frozenset(k for k in RIGHTS if cint(row.get(k)))
	return cache[user]


def allowed(company, *required, user=None, output=False):
	"""Unknown companies and unscoped requests never borrow the default company's grant."""
	if not enabled():
		return True
	rights = grants(user).get(company, ())
	return bool(
		company
		and required
		and all(k in rights for k in required)
		and (not output or "allow_output" in rights)
	)


def require(company, *required, output=False):
	if not allowed(company, *required, output=output):
		reject(_("Temporary amount protection does not allow this action."), frappe.PermissionError)


def reviewer(doctype, company, user=None):
	category = ORDERS[doctype]
	rights = grants(user).get(company, ())
	return category in rights and f"review_{category}" in rights


def validate_grants(rows):
	seen = set()
	for row in rows:
		key = (row.user, row.company)
		if not all(key) or key in seen:
			reject(_("Enter one grant per user and company."))
		seen.add(key)
		if row.user == "Guest" or not frappe.db.exists(
			"User", {"name": row.user, "user_type": "System User"}
		):
			reject(_("Choose an internal user for amount access."))
		if (row.review_sales and not row.sales) or (row.review_purchase and not row.purchase):
			reject(_("Reviewing prices requires the corresponding price access."))
		if row.allow_output and not any(row.get(k) for k in CATEGORIES):
			reject(_("Choose at least one amount category before allowing output."))


def pending_names(doctype):
	"""Internal lookup used only as an additional filter on permission-aware order lists."""
	if not frappe.db.table_exists(REVIEW):
		return []
	return frappe.get_all(
		REVIEW, filters={"voucher_type": doctype, "reviewed_by": ["is", "not set"]}, pluck="voucher_no"
	)


def access_version(parts):
	"""An equality check for a loaded view. It never authorizes a request."""
	return sha256(frappe.as_json(parts, indent=None).encode()).hexdigest()


def _native_order_access(doctype, user):
	from frappe.model import get_permitted_fields
	from frappe.permissions import get_role_permissions

	meta = frappe.get_meta(doctype)
	permissions = get_role_permissions(meta, user=user, is_owner=True)
	owner = permissions.get("if_owner", {})
	actions = [
		(bool(permissions.get(action)), bool(owner.get(action)))
		for action in ("read", "create", "write", "submit", "cancel")
	]
	table = meta.get_field("items")
	if not any(allowed or owner_allowed for allowed, owner_allowed in actions):
		return actions, []

	field_access = []
	for action in ("read", "write"):
		table_allowed = not table.permlevel or table.permlevel in meta.get_permlevel_access(action, user=user)
		for target, parenttype in ((doctype, None), (table.options, doctype)):
			fields = set()
			if not parenttype or table_allowed:
				fields.update(get_permitted_fields(target, parenttype=parenttype, user=user, permission_type=action))
				if action == "read":
					fields.difference_update(df.fieldname for df in frappe.get_meta(target).get_masked_fields())
			field_access.append(sorted(fields))
	return actions, field_access


@request_cache
def native_access_version(user):
	from frappe.permissions import get_user_permissions

	from client_akivision.utils import access_policy, job_profiles

	if user == ADMIN:
		return access_version([user])
	scopes = {
		(doctype, row.get("doc") or "", row.get("applicable_for") or "", cint(row.get("hide_descendants")))
		for doctype, rows in get_user_permissions(user).items()
		for row in rows
	}
	return access_version([
		user,
		sorted(frappe.get_roles(user)),
		sorted(job_profiles.assigned(user)),
		access_policy.enabled(),
		sorted(scopes),
		bool(scopes and cint(frappe.get_system_settings("apply_strict_user_permissions"))),
		[_native_order_access(doctype, user) for doctype in ORDER_ACCESS_FORMS],
	])


def context():
	from client_akivision.utils import purchase_price_entry
	from client_akivision.utils.kpi_page_permissions import protected_dashboard_grants

	active = enabled()
	current = grants() if active or frappe.db.table_exists(REVIEW) else {}
	visible = {
		company: sorted(rights)
		for company, rights in current.items()
		if frappe.has_permission("Company", "read", doc=company)
		or frappe.has_permission("Company", "select", doc=company)
	}
	return {
		"enabled": active,
		"native_access_version": native_access_version(frappe.session.user),
		"purchase_entry": purchase_price_entry.access(),
		"grants": visible if active else {},
		"dashboard_companies": list(protected_dashboard_grants()) if active else [],
		"review": {dt: [company for company in visible if reviewer(dt, company)] for dt in ORDERS},
		"pending": {
			dt: active
			or bool(
				frappe.db.table_exists(REVIEW)
				and frappe.db.exists(REVIEW, {"voucher_type": dt, "reviewed_by": ["is", "not set"]})
			)
			for dt in ORDERS
		},
	}


def boot(bootinfo):
	bootinfo.aki_amount_protection = context()
	if bootinfo.aki_amount_protection["enabled"]:
		# Frappe appends unseen login notes before extend_bootinfo. Keep the
		# user's unread cache intact and send neither titles nor bodies to Desk.
		bootinfo.notes = []


@frappe.whitelist(methods=["GET"])
def current_access():
	return context()


def publish_change():
	from frappe.realtime import get_site_room

	invalidate()
	frappe.publish_realtime(CHANGED, {}, room=get_site_room(), after_commit=True)


@frappe.whitelist(methods=["GET"])
def inspect_access(user=None, start=0):
	"""Show the role ceiling separately from time-limited grants. Never return record amounts."""
	require_admin()
	filters = {"enabled": 1, "user_type": "System User"}
	if user:
		filters["name"] = user
	users = frappe.get_all(
		"User",
		filters=filters,
		fields=["name", "full_name"],
		order_by="name asc",
		start=max(cint(start), 0),
		page_length=51,
	)
	names = [r.name for r in users[:50]]
	employees = (
		{
			r.user_id: r.department
			for r in frappe.get_all(
				"Employee",
				filters={"user_id": ["in", names], "status": "Active"},
				fields=["user_id", "department"],
			)
		}
		if names
		else {}
	)
	rows = []
	for u in users[:50]:
		roles = sorted(set(frappe.get_roles(u.name)) - {"All", "Guest", "Desk User"})
		access = {
			dt: [
				action
				for action in ("read", "create", "write", "submit", "print", "export", "email")
				if frappe.has_permission(dt, action, user=u.name)
			]
			for dt in (
				*ORDERS,
				"Delivery Note",
				"Purchase Receipt",
				"Stock Entry",
				"Work Order",
				"Quality Inspection",
				"BOM",
				"Project",
				"Sales Invoice",
				"Purchase Invoice",
				"Payment Entry",
			)
		}
		rules = frappe.get_all(
			GRANT,
			filters={"user": u.name, "parent": SETTINGS, "parenttype": SETTINGS},
			fields=["company", "expires_on", *RIGHTS],
		)
		scope = frappe.get_all(
			"User Permission", filters={"user": u.name}, fields=["allow", "for_value", "applicable_for"]
		)
		warnings = []
		if set(roles) & {
			"System Manager",
			"AKI Business Administrator",
			"AKI Cost Viewer",
			"Accounts Manager",
			"BOM Cost Viewer",
		}:
			warnings.append(_("Elevated business roles"))
		if any(r.expires_on and getdate(r.expires_on) < getdate() for r in rules):
			warnings.append(_("Expired amount grants"))
		if any(r.sales and r.purchase for r in rules):
			warnings.append(_("Sales and purchasing overlap"))
		if any(
			r.get("review_" + key) and "submit" not in access[dt] for r in rules for dt, key in ORDERS.items()
		):
			warnings.append(_("Review grant without order submission permission"))
		rows.append(
			dict(
				user=u.name,
				full_name=u.full_name,
				department=employees.get(u.name),
				roles=roles,
				grants=rules,
				scope=scope,
				actions=access,
				warnings=warnings,
			)
		)
	return dict(
		rows=rows,
		more=len(users) > 50,
		enabled=enabled(),
		pending=pending_summary(),
		drafts={dt: frappe.db.count(dt, {"docstatus": 0}) for dt in ORDERS},
		missing_reviewers=missing_reviewers(),
		public_files=frappe.db.count(
			"File",
			{
				"attached_to_doctype": [
					"in",
					[
						*ORDERS,
						"Sales Invoice",
						"Purchase Invoice",
						"BOM",
						"Delivery Note",
						"Purchase Receipt",
						"Stock Entry",
						"Project",
					],
				],
				"is_private": 0,
			},
		),
		queued_mail=frappe.db.count(
			"Email Queue", {"status": ["in", ["Not Sent", "Partially Sent", "Sending"]]}
		),
	)


def missing_reviewers():
	from frappe.model import get_permitted_fields

	required = {company: set(ORDERS) for company in frappe.get_all("Company", pluck="name")}
	for row in frappe.get_all(
		GRANT,
		filters={"parent": SETTINGS, "parenttype": SETTINGS},
		fields=["user", "company", "expires_on", *RIGHTS],
	):
		if row.company not in required or (row.expires_on and getdate(row.expires_on) < getdate()):
			continue
		if not frappe.db.get_value("User", row.user, "enabled"):
			continue
		for dt, cat in ORDERS.items():
			if not (row.get(cat) and row.get("review_" + cat)):
				continue
			if all(
				frappe.has_permission(dt, action, user=row.user) for action in ("read", "write", "submit")
			) and all(
				"rate"
				in get_permitted_fields(dt + " Item", parenttype=dt, user=row.user, permission_type=action)
				for action in ("read", "write")
			):
				required[row.company].discard(dt)
	return {company: sorted(dts) for company, dts in required.items() if dts}


def pending_summary():
	return {
		dt: frappe.db.count(dt, {"docstatus": 0})
		if enabled()
		else frappe.db.count(REVIEW, {"voucher_type": dt, "reviewed_by": ["is", "not set"]})
		for dt in ORDERS
	}


@frappe.whitelist(methods=["GET"])
def get_field_map(doctype: str):
	from client_akivision.utils.amount_fields import field_map
	from client_akivision.utils.amount_guard import TYPES

	if not enabled() or doctype not in TYPES:
		return {}
	if not frappe.has_permission(doctype, "create"):
		frappe.has_permission(doctype, "read", throw=True)
	return field_map(doctype)
