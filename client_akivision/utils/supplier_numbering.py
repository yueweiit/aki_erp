"""Site-wide AKS sequence, independent of customer numbering."""

from frappe import _

from client_akivision.utils import party_numbering

SERIES = "AKI-SUPPLIER-AKS"
PREFIX = "AKS"


def numeric_code(value):
	return party_numbering.numeric_code(value, PREFIX)


def lock_sequence():
	return party_numbering.lock_sequence(SERIES)


def historical_maximum():
	return party_numbering.historical_maximum("Supplier", "custom_supplier_code", PREFIX)


def allocate():
	return party_numbering.allocate(
		SERIES,
		PREFIX,
		historical_maximum,
		_("No AKS numbering baseline exists. Verify and import the existing supplier codes first."),
	)


def observe(code):
	party_numbering.observe(SERIES, PREFIX, code)
