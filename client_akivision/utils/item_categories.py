"""Business item categories, without reclassifying historical items."""

import frappe
from frappe import _


FINISHED_GOODS_ITEM_GROUP = "成品"
# Exact Item Group identifiers. Other purchasable groups require explicit confirmation.
PURCHASE_MATERIAL_GROUPS = frozenset(("五金", "镜片", "辅材"))
ITEM_CATEGORIES = (
	"电子", "定制品", "辅材", "光圈", "光圈组件", "光源", "接圈",
	"镜片", "镜头盖", "扩散板", "棱镜", "五金", FINISHED_GOODS_ITEM_GROUP,
)


def product_table_filters(product_scope=None):
	if product_scope not in (None, "", "sellable", "all"):
		frappe.throw(_("Invalid product scope."))
	# Frappe collates repeated equality filters on a field into one IN condition.
	filters = [["Item", "item_group", "in", [FINISHED_GOODS_ITEM_GROUP]]]
	if product_scope != "all":
		filters.append(["Item", "is_sales_item", "in", [1]])
	filters.append(["Item", "disabled", "in", [0]])
	return filters


def sync_item_categories():
	root = frappe.db.get_value("Item Group", {"is_group": 1, "parent_item_group": ["in", ["", None]]}, "name")
	if not root:
		root = frappe.db.get_value("Item Group", {"name": "All Item Groups"}, "name")
	if not root:
		frappe.throw("未找到物料分类根节点，请先建立物料分类根节点。")
	for category in ITEM_CATEGORIES:
		if not frappe.db.exists("Item Group", category):
			frappe.get_doc({"doctype": "Item Group", "item_group_name": category,
				"parent_item_group": root, "is_group": 0}).insert(ignore_permissions=True)
	frappe.clear_cache(doctype="Item Group")
	return {"categories": ITEM_CATEGORIES}
