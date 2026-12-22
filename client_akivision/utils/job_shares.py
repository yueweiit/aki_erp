"""Keep native DocShare rows without letting them override AKI responsibility rules."""

from functools import wraps

import frappe
import frappe.share


def managed(doctype, user):
	"""The same boundary applies to direct and everyone shares, including pre-upgrade rows."""
	if not user or user in {"Administrator", "Guest"} or "client_akivision" not in frappe.get_installed_apps():
		return False
	from client_akivision.utils import access_policy as policy
	from client_akivision.utils import job_profiles as jobs
	from client_akivision.utils import job_scope

	if doctype in job_scope.SCOPED | policy.COST_DOCUMENTS and jobs.assigned(user):
		return True
	return doctype in policy.SCOPED | policy.COST_DOCUMENTS and policy.enabled()


def install():
	"""Frappe re-applies shares *after* permission hooks in document and both list engines.

	There is no DocShare read hook for this fallback (get_shared uses get_all). Only suppress
	the extra grant on a managed doctype. Native role access and the stored shares stay intact.
	"""
	original = frappe.share.get_shared
	if getattr(original, "_aki_job_scope", False):
		return

	@wraps(original)
	def scoped(doctype, user=None, rights=None, *, filters=None, limit=None):
		names = original(doctype, user, rights, filters=filters, limit=limit)
		if names and managed(doctype, user or frappe.session.user):
			return []
		return names

	scoped._aki_job_scope = True
	frappe.share.get_shared = scoped
