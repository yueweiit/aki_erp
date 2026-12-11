"""Keep ledger references and sample identities valid across native Item renames."""

import frappe
from frappe import _
from frappe.utils import escape_html

from client_akivision.utils import sample_loan_settings, sample_units


def backfill_keys(doctype, number_field, key_field):
	last = ""
	while rows := frappe.get_all(
		doctype,
		filters={number_field: ["is", "set"], key_field: ["is", "not set"], "name": [">", last]},
		fields=["name", number_field],
		order_by="name",
		limit_page_length=500,
	):
		frappe.db.bulk_update(
			doctype,
			{r.name: {key_field: sample_units.number_key(r[number_field])} for r in rows},
			update_modified=False,
		)
		last = rows[-1].name


def ensure_unique_index():
	if not frappe.db.has_index("tabAKI Sample Unit", "unique_sample_identity"):
		frappe.db.sql_ddl("""ALTER TABLE `tabAKI Sample Unit` ADD UNIQUE INDEX
			unique_sample_identity (company,item_code,number_key)""")


def backfill_identities():
	backfill_keys(sample_units.UNIT, "sample_number", "number_key")
	duplicate = frappe.db.sql("""SELECT company,item_code,MIN(sample_number) FROM `tabAKI Sample Unit`
		GROUP BY company,item_code,number_key HAVING COUNT(*) > 1 LIMIT 1""")
	if duplicate:
		frappe.throw(
			_(
				"Reconcile duplicate sample records for company {0}, item {1}, number {2} before migrating."
			).format(*(escape_html(value) for value in duplicate[0]))
		)
	backfill_keys("Stock Entry Detail", sample_units.BODY, sample_units.MOVEMENT_KEY)
	inconsistent = frappe.db.sql("""SELECT u.company,u.item_code,u.sample_number,u.stock_entry
		FROM `tabAKI Sample Unit` u WHERE NOT EXISTS (
			SELECT 1 FROM `tabStock Entry Detail` d JOIN `tabStock Entry` se ON se.name=d.parent
			WHERE se.name=u.stock_entry AND se.docstatus=1 AND se.company=u.company
				AND d.item_code=u.item_code AND d.custom_aki_sample_number_key=u.number_key
		) LIMIT 1""")
	if inconsistent:
		frappe.throw(
			_("Check the stock voucher {3} for company {0}, item {1}, sample {2} before migrating.").format(
				*(escape_html(value or "") for value in inconsistent[0])
			)
		)


def execute():
	frappe.reload_doc("client_akivision", "doctype", "aki_sample_unit", force=True)
	sample_loan_settings.ensure_schema()
	backfill_identities()
	ensure_unique_index()
