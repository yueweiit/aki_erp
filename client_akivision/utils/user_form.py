"""User form and Desk module defaults for the AKI job profiles."""

import frappe
from frappe import STANDARD_USERS, _
from frappe.utils import cint
from frappe.utils.caching import request_cache

from client_akivision.utils import job_home, user_staff
from client_akivision.utils.master_data_sidebar import SIDEBAR_NAME as MASTER_DATA

MODE_FIELD = "custom_aki_module_selection"
JOB_ROLE_FIELD = "custom_aki_from_job_profile"
BY_PROFILE = "By Role Profile"
MANUAL = "Choose Modules Manually"
COMMON_MODULES = {"Desk", "Communication", "Printing", "Draft Notifications", "Client Akivision", "Workflow"}
SALES = {"Selling", "CRM", "Stock", "Projects", "Contacts"}
MANAGEMENT = SALES | {
	"Accounts", "Assets", "Buying", "China Finance", "Manufacturing", "Quality Management",
	"Setup", "Subcontracting", "KPI Dashboard", MASTER_DATA,
}
PROFILE_MODULES = {
	"AKI Sales": SALES,
	"AKI Sales Lead": SALES,
	"AKI Purchasing": {"Buying", "Stock", "Projects", "Contacts", MASTER_DATA},
	"AKI Warehouse": {"Stock", "Buying", MASTER_DATA},
	"AKI Production": {"Manufacturing", "Stock", "Projects"},
	"AKI Engineering": {"Projects", "Manufacturing", "Stock", MASTER_DATA},
	"AKI Quality": {"Quality Management", "Stock"},
	"AKI Master Data": {MASTER_DATA, "Stock", "Contacts"},
	"AKI Finance": MANAGEMENT,
	"AKI General Management": MANAGEMENT,
}


def ensure_schema():
	from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
	from frappe.custom.doctype.property_setter.property_setter import make_property_setter

	create_custom_fields({"User": [{
		"fieldname": job_home.DEFAULT_JOB_FIELD,
		"label": "Default Login Job",
		"fieldtype": "Link",
		"options": "Role Profile",
		"insert_after": "role_profiles",
		"permlevel": 1,
		"description": "Leave blank to use the job last selected by this user. Dashboard access takes priority.",
		"no_copy": 1,
	}, {
		"fieldname": MODE_FIELD,
		"label": "Module Selection",
		"fieldtype": "Select",
		"options": f"\n{BY_PROFILE}\n{MANUAL}",
		"insert_after": "module_profile",
		"permlevel": 1,
		"description": "Job profiles select the visible modules. A Module Profile takes precedence. Document access follows the user's permissions.",
		"no_copy": 0,
	}], "Has Role": [{
		"fieldname": JOB_ROLE_FIELD,
		"label": "Assigned by Job Profile",
		"fieldtype": "Check",
		"insert_after": "role",
		"default": "0",
		"hidden": 1,
		"read_only": 1,
		"print_hide": 1,
	}]}, update=True)
	meta = frappe.get_meta("User")
	if meta.get_field("module_profile").permlevel < 1:
		make_property_setter("User", "module_profile", "permlevel", 1, "Int")
	if meta.quick_entry:
		make_property_setter("User", None, "quick_entry", 0, "Check", for_doctype=True)
	frappe.clear_cache(doctype="User")


def _profiles(doc):
	return {row.role_profile for row in doc.get("role_profiles", []) if row.role_profile}


def _job_modules(profiles):
	jobs = profiles.intersection(PROFILE_MODULES)
	if jobs:
		return COMMON_MODULES.union(*(PROFILE_MODULES[name] for name in jobs))
	return set()


def _has_job_profiles(doc):
	profiles = _profiles(doc)
	return bool(profiles and (profiles.intersection(PROFILE_MODULES) or doc.get(MODE_FIELD) == BY_PROFILE))


def managed_modules(doc):
	if (
		doc.get(MODE_FIELD) == BY_PROFILE and not doc.module_profile and doc.enabled
		and doc.user_type == "System User" and doc.name not in STANDARD_USERS
	):
		return _job_modules(_profiles(doc)) or COMMON_MODULES
	return set()


class JobModuleUserMixin:
	def on_update(self):
		if user_staff.is_employee_writeback(self):
			return
		# Process the one-shot Desk request before native password notifications.
		user_staff.apply_setup(self)
		super().on_update()

	def get_blocked_modules(self):
		blocked = super().get_blocked_modules()
		allowed = managed_modules(self)
		if allowed:
			# Stored rows are a snapshot. Apply both additions and removals in today's policy.
			return sorted(set(blocked).union(_module_context().all_modules) - allowed)
		return blocked


def prepare_job_roles(doc, method=None):
	"""Reconcile template grants before native User.validate determines Desk access."""
	if doc.name in STANDARD_USERS or not doc.meta.has_field(MODE_FIELD):
		return
	old = doc.get_doc_before_save()
	profiles = _profiles(doc)
	mirror = doc.role_profile_name
	if mirror and mirror not in profiles:
		# A duplicate carries the source's deprecated primary profile. An existing
		# user may also carry the old primary after editing the modern child table.
		stale = not old or (mirror == old.role_profile_name and mirror in _profiles(old))
		if stale and (mirror in PROFILE_MODULES or _has_job_profiles(doc) or (old and _has_job_profiles(old))):
			doc.role_profile_name = None
	if profiles:
		return

	# Old releases did not mark native profile grants. While profiles were active
	# the native editor saved exactly their roles. Match old rows by identity so
	# an explicit new manual grant, even of the same role, can be distinguished.
	inherited = {}
	if old and _has_job_profiles(old):
		tagged = [row for row in old.roles if cint(row.get(JOB_ROLE_FIELD))]
		inherited = {row.name: row.role for row in (tagged or old.roles)}
	legacy_copy_roles = set()
	if not old and mirror in PROFILE_MODULES and not any(cint(row.get(JOB_ROLE_FIELD)) for row in doc.roles):
		legacy_copy_roles = {r.role for r in frappe.get_cached_doc("Role Profile", mirror).roles}
		# A raw copy from before provenance was recorded can carry several jobs'
		# grants but only the primary job's name. Discard that copied snapshot.
		if doc.get(MODE_FIELD) == BY_PROFILE or (
			legacy_copy_roles and legacy_copy_roles.issubset(row.role for row in doc.roles)
		):
			doc.set("roles", [])
			return
	for row in list(doc.roles):
		if cint(row.get(JOB_ROLE_FIELD)) or inherited.get(row.name) == row.role or row.role in legacy_copy_roles:
			doc.remove(row)


def load_module_defaults(doc, method=None):
	if not doc.is_new() and (options := user_staff.form_options(doc)):
		doc.set_onload("aki_staff", options)
	if not doc.meta.has_field(MODE_FIELD) or not all(
		doc.has_permlevel_access_to(field) for field in ("role_profiles", "block_modules", "module_profile", MODE_FIELD)
	):
		return
	doc.set_onload("aki_profile_modules", {
		name: sorted(COMMON_MODULES | modules) for name, modules in PROFILE_MODULES.items()
	})
	doc.set_onload("aki_common_modules", sorted(COMMON_MODULES))
	doc.set_onload("aki_home_profiles", list(job_home.JOB_HOMES))
	doc.set_onload("aki_original_role_profiles", sorted(_profiles(doc)))
	doc.set_onload("aki_had_module_selection", bool(doc.module_profile or doc.block_modules))
	doc.set_onload("aki_was_enabled", cint(doc.enabled))
	load_job_role_preview(doc)


def load_job_role_preview(doc, method=None):
	if not doc.meta.has_field(MODE_FIELD) or not _has_job_profiles(doc):
		return
	if not all(doc.has_permlevel_access_to(field) for field in ("role_profiles", "roles")):
		return
	# The authorized form (and a Desk duplicate) can remove legacy grants before
	# first saving the updated user. Reading a user does not write the markers.
	if method == "populate_role_profile_roles" or not any(cint(row.get(JOB_ROLE_FIELD)) for row in doc.roles):
		for row in doc.roles:
			row.set(JOB_ROLE_FIELD, 1)
	# The native picker already fetched the selected profiles. Keep the preview
	# accurate on chip removal / Backspace without submitting or mutating a draft.
	if doc.has_permlevel_access_to("roles", permission_type="write"):
		memberships = {}
		for name in _profiles(doc):
			profile = frappe.get_cached_doc("Role Profile", name)
			if profile.has_permission("read") and profile.has_permlevel_access_to("roles"):
				memberships[name] = [row.role for row in profile.roles]
		doc.set_onload("aki_job_profile_roles", memberships)


def apply_module_defaults(doc, method=None):
	"""Materialize the same menu in native Block Module rows for Desk and API saves."""
	job_home.validate_default(doc, _profiles(doc))
	if doc.name in STANDARD_USERS or not doc.meta.has_field(MODE_FIELD):
		return
	if doc.role_profiles:
		# Native User.validate has just replaced the role table with the profile union.
		from_job = int(_has_job_profiles(doc))
		for row in doc.roles:
			row.set(JOB_ROLE_FIELD, from_job)
	if doc.module_profile or doc.get(MODE_FIELD) == MANUAL:
		return
	# Removing the last Desk role may already have converted this user to Website User.
	# Keep the common-only snapshot consistent for managed accounts in that transition.
	if doc.user_type != "System User" and not (doc.user_type == "Website User" and doc.get(MODE_FIELD) == BY_PROFILE):
		return
	profiles = _profiles(doc)
	allowed = _job_modules(profiles)
	if not allowed:
		if doc.get(MODE_FIELD) != BY_PROFILE:
			return
		allowed = COMMON_MODULES
	if not doc.get(MODE_FIELD):
		old = doc.get_doc_before_save()
		# Preserve legacy choices on an ordinary save and explicit selections on insert.
		if doc.block_modules or (old and (old.module_profile or old.block_modules)):
			return
		if old and _profiles(old) == profiles and (old.enabled or not doc.enabled):
			return
		doc.set(MODE_FIELD, BY_PROFILE)

	# Use the authoritative catalog, including extensions, even on an API save.
	options = _module_context().all_modules
	existing = {row.module for row in doc.block_modules}
	for row in list(doc.block_modules):
		if row.module in allowed:
			doc.remove(row)
	for module in options:
		if module not in allowed and module not in existing:
			doc.append("block_modules", {"module": module})


@request_cache
def _module_context():
	doc = frappe.new_doc("User")
	doc.run_method("onload")
	return doc.get_onload()


@frappe.whitelist()
def get_module_options(with_profile_defaults=0):
	"""Load native User module options before the first save, without inserting."""
	frappe.has_permission("User", "create", throw=True)
	if 1 not in frappe.get_meta("User").get_permlevel_access("write"):
		frappe.throw(_("Not permitted"), frappe.PermissionError)
	context = _module_context()
	if cint(with_profile_defaults):
		return {
			"all_modules": context.all_modules,
			"aki_staff": user_staff.form_options(frappe.new_doc("User")),
			"aki_profile_modules": context.get("aki_profile_modules", {}),
			"aki_common_modules": context.get("aki_common_modules", []),
			"aki_home_profiles": context.get("aki_home_profiles", []),
		}
	return context.all_modules
