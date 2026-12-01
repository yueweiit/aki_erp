import frappe


@frappe.whitelist()
def get_leaf_warehouses(warehouse):
	"""Return leaf Warehouses under the selected Warehouse.

	If a leaf warehouse is selected directly, return that warehouse so the filter
	still behaves naturally.
	"""
	if not warehouse:
		return []

	group = frappe.get_doc("Warehouse", warehouse)
	group.check_permission("read")

	if not group.is_group:
		return [group.name]

	return frappe.get_list(
		"Warehouse",
		filters={
			"company": group.company,
			"lft": [">=", group.lft],
			"rgt": ["<=", group.rgt],
			"is_group": 0,
		},
		pluck="name",
		order_by="lft asc",
		limit_page_length=0,
	)
