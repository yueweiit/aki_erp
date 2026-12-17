"""SQL for counters serialized by row locks."""

import frappe


@frappe.request_cache
def _supports_snapshot_isolation():
	return frappe.db.db_type == "mariadb" and bool(
		frappe.db.sql("SHOW SESSION VARIABLES LIKE 'innodb_snapshot_isolation'")
	)


def current_numbering_sql(statement, values):
	# Counter reads and writes are serialized by locks, even after the caller has started a snapshot.
	if _supports_snapshot_isolation():
		statement = "SET STATEMENT innodb_snapshot_isolation=OFF FOR " + statement
	return frappe.db.sql(statement, values)
