"""Keep native Customer entry points and opt into an independent AC sequence."""

import re

import frappe
from frappe import _

from client_akivision.utils import customer_numbering, party_numbering, temporary_customer


class CustomerNumberingMixin:
	def onload(self):
		super().onload()
		self.set_onload("aki_managed_customer_number", self.has_managed_number())
		if self.get(temporary_customer.TEMP) and customer_numbering.enabled():
			self.set_onload("aki_can_promote", temporary_customer.can_promote(self))

	def has_managed_number(self, name=None):
		return customer_numbering.has_managed_number(name or self.name, self.get(customer_numbering.CODE_FIELD))

	def autoname(self):
		if not customer_numbering.enabled():
			return super().autoname()
		self.customer_name = (self.customer_name or "").strip()
		self.name = customer_numbering.allocate()

	def before_rename(self, old, new, merge=False):
		temporary_customer.check_rename(self, new, merge)
		super().before_rename(old, new, merge)
		if not merge and self.has_managed_number(old):
			if not re.fullmatch(r"AC[0-9]{3,}", str(new or "").strip()):
				frappe.throw(_("Enter an AC number with at least three digits, for example AC001."))
			party_numbering.observe(customer_numbering.SERIES, customer_numbering.PREFIX, new)

	def after_rename(self, old, new, merge=False):
		if not merge and self.get(temporary_customer.TEMP) and self.get(temporary_customer.NUMBER) == old:
			# Native Customer Name naming would replace the confirmed full name with the AC ID.
			self.db_set({customer_numbering.CODE_FIELD: new, temporary_customer.TEMP: 0})
			return
		if merge and self.has_managed_number():
			return
		if not merge and self.has_managed_number(old):
			self.db_set(customer_numbering.CODE_FIELD, new, update_modified=False)
			return
		super().after_rename(old, new, merge)
