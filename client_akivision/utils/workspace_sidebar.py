import json
from copy import deepcopy

import frappe
from frappe import _


def hide_selling_pos_and_non_delivery_reports(bootinfo):
    """Limit selected sidebar reports without changing saved sidebar records."""
    # Ensure the Desk route exists even when this site has not run migrate
    # after the page was added to the app filesystem.
    from client_akivision.utils.operations_management import (
        ensure_business_form_overview_page,
        ensure_restricted_page_roles,
    )
    from client_akivision.utils.sales_order_entry import configure_boot_entry
    ensure_restricted_page_roles()
    ensure_business_form_overview_page()
    sidebars = bootinfo.get("workspace_sidebar_item", {})

    add_users_to_build_sidebar(sidebars)
    ensure_operations_management_sidebar(sidebars)

    from client_akivision.utils.master_data_sidebar import configure_boot_entries
    configure_boot_entries(bootinfo)

    from client_akivision.utils.item_module_view import configure_entries
    configure_entries(bootinfo)

    manufacturing = sidebars.get("manufacturing")
    if manufacturing:
        manufacturing["items"] = [item for item in manufacturing.get("items", [])
            if not (item.get("link_type") == "DocType" and item.get("link_to") == "BOM")]

    ensure_stock_entry_creation_links(sidebars)

    hide_sidebar_links_in_sections(
        sidebars.get("subcontracting"),
        {"Setup", "Master", "Masters", "主数据", "设置"},
        {"Item", "BOM"},
    )
    from client_akivision.utils.subcontracting_view import configure_sidebar
    configure_sidebar(sidebars.get("subcontracting"))

    filter_sidebar_reports(
        sidebars.get("selling"),
        {"Delivery List", "Sales Order List", "Finished Goods Inventory", "Sales Commission Management"},
        hide_pos=True,
    )
    hide_sidebar_links_in_sections(
        sidebars.get("selling"),
        {"Items & Pricing", "Items and Pricing", "物料与价格"},
        {"Pricing Rule", "Promotional Scheme", "Coupon Code", "Blanket Order"},
    )
    hide_sidebar_links_in_sections(
        sidebars.get("selling"),
        {"Setup", "Master", "Masters", "主数据", "设置"},
        {"Campaign", "Monthly Distribution", "Terms and Conditions", "UTM Source"},
    )
    configure_boot_entry(bootinfo)
    group_selling_sidebar(sidebars.get("selling"))
    hide_sidebar_links_in_sections(
        sidebars.get("erpnext settings"),
        {"Setup", "Master", "Masters", "主数据", "设置"},
        {"Terms and Conditions"},
    )
    filter_sidebar_reports(
        sidebars.get("buying"),
        {
            "Purchase List",
            "Supplier Performance Evaluation",
            "Purchase Delay Analysis",
            "Purchase Order Delivery Details",
        },
    )
    filter_sidebar_reports(
        sidebars.get("stock"),
        {
            "Safety Stock Status",
            "Sample Loan Out List",
            "Sample Loan In List",
            "Receipt List",
            "Outbound List",
            "Summary Calculation",
            "Realtime Inventory",
            "Stock Ledger",
            "Stock Projected Qty",
            "Finished Goods Status",
        },
    )
    from client_akivision.utils.stock_sidebar import configure_inventory_entries
    configure_inventory_entries(sidebars.get("stock"))
    filter_sidebar_reports(
        sidebars.get("manufacturing"),
        {"Workshop Virtual Warehouse Inventory"},
    )
    hide_sidebar_links_in_sections(
        sidebars.get("stock"),
        {"Setup", "Master", "Masters", "主数据", "设置"},
        {"Item Alternative", "Inventory Dimension", "Quality Inspection Template"},
    )


def _sidebar_link_route_key(row):
    """Compare navigation destinations without merging distinct filtered views."""
    key = []
    for field in ("link_type", "link_to", "url", "route", "filters", "route_options", "tab"):
        value = row.get(field)
        if field == "tab":
            value = value or row.get("navigate_to_tab")
        if value is None or value == "":
            value = ""
        elif field in ("filters", "route_options"):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    pass
            value = "" if value in ({}, [], None, "") else json.dumps(value, sort_keys=True, separators=(",", ":"))
        key.append(value)
    return tuple(key)


SIDEBAR_ROUTE_FIELDS = ["link_type", "link_to", "url", "filters", "route_options", "navigate_to_tab"]


def is_plain_link(row, link_type, link_to):
    return row.get("type") == "Link" and _sidebar_link_route_key(row) == _sidebar_link_route_key(
        {"link_type": link_type, "link_to": link_to}
    )


def reindex_sidebar_items(items):
    for idx, item in enumerate(items, start=1):
        frappe.db.set_value("Workspace Sidebar Item", item.name, "idx", idx, update_modified=False)


def place_sidebar_items_after(items, item_names, anchor_name):
    by_name = {item.name: item for item in items}
    ordered = [item for item in items if item.name not in item_names]
    anchor_index = next(index for index, item in enumerate(ordered) if item.name == anchor_name)
    ordered[anchor_index + 1 : anchor_index + 1] = [by_name[name] for name in item_names]
    return ordered


def add_users_to_build_sidebar(sidebars):
    """Reuse the current user's permitted user-management links in Build."""
    build = sidebars.get("build")
    users = sidebars.get("users")
    if not build or not users:
        return

    items = build.setdefault("items", [])
    existing = {_sidebar_link_route_key(row) for row in items if row.get("type") == "Link"}
    sections = {}
    for row in items:
        if row.get("type") == "Section Break":
            sections.setdefault(row.get("label"), row)
    section = None
    for row in users.get("items", []):
        if row.get("type") == "Section Break":
            section = row
            continue
        if row.get("type") != "Link":
            continue
        if not row.get("child"):
            section = None
        target = _sidebar_link_route_key(row)
        if (row.get("link_type"), row.get("link_to")) == ("Workspace", "Users") or target in existing:
            continue
        item = deepcopy(row)
        if item.get("child") and section:
            label = section.get("label")
            if label not in sections:
                sections[label] = deepcopy(section)
                items.append(sections[label])
            # Keep missing children inside the existing group, before its next root item.
            position = next(i + 1 for i, entry in enumerate(items) if entry is sections[label])
            while position < len(items) and items[position].get("child") and items[position].get("type") != "Section Break":
                position += 1
            items.insert(position, item)
        else:
            item["child"] = 0
            items.append(item)
        existing.add(target)


def configure_user_role_sidebar(bootinfo):
    """Publish the authorized shortcuts after filtering module visibility."""
    from client_akivision.utils.master_data_sidebar import SIDEBAR_NAME

    sidebars = bootinfo.get("workspace_sidebar_item", {})
    master_data = sidebars.get(SIDEBAR_NAME.lower())
    if not master_data or not any(
        icon.get("link_type") == "Workspace Sidebar" and icon.get("link_to") == SIDEBAR_NAME
        for icon in bootinfo.get("desktop_icons", [])
    ):
        return

    source_sidebars = ("users", "build", "organization")
    old_items = [
        item
        for key in source_sidebars
        for item in sidebars.get(key, {}).get("items", [])
    ]
    links = []
    for doctype, icon in (("User", "user"), ("Role", "users")):
        # Frappe shares each User record with its owner for personal settings.
        if not any(is_plain_link(item, "DocType", doctype) for item in old_items) or not frappe.has_permission(
            doctype, "read", ignore_share_permissions=True
        ):
            continue
        links.append({
            "type": "Link", "link_type": "DocType", "link_to": doctype,
            "label": _(doctype), "icon": icon, "child": 1,
        })

    if links:
        bootinfo["aki_user_role_sidebar"] = {
            "title": master_data.get("label") or SIDEBAR_NAME,
            "section_label": _("Users and Roles"),
            "links": links,
            "source_sidebars": list(source_sidebars),
        }


def ensure_stock_entry_creation_links(sidebars):
    """Reuse the standard stock form from each operational module."""
    if not frappe.has_permission("Stock Entry", "create"):
        return
    route = "/app/stock-entry/new"
    for key in ("manufacturing", "buying", "quality"):
        sidebar = sidebars.get(key)
        if not sidebar:
            continue
        items = sidebar.setdefault("items", [])
        if any(item.get("link_to") == route for item in items):
            continue
        # Keep this action outside collapsible master-data/report groups.
        position = next((i for i, item in enumerate(items)
            if item.get("type") in {"Section Break", "Card Break", "Sidebar Item Group"}), len(items))
        items.insert(position, frappe._dict(
            label="新建物料出入库", type="Link", link_type="URL",
            link_to=route, icon="add", child=0,
        ))
        for index, item in enumerate(items, start=1):
            item["idx"] = index


def group_selling_sidebar(sidebar):
    """Keep the requested flat sales menu, with utility groups at the end."""
    if not sidebar or not sidebar.get("items"):
        return
    items = sidebar["items"]
    ordered = []
    used = set()

    def add_links(targets, child):
        for target in targets:
            for index, item in enumerate(items):
                if index not in used and item.get("type") == "Link" and item.get("link_to") == target:
                    item["child"] = child
                    ordered.append(item)
                    used.add(index)

    add_links([
        "Selling", "sales-order-dashboard", "Customer", "Sales Order", "sales-order-entry", "Sample Loan Out", "Sample Loan In", "Delivery Note", "Sales Invoice", "sales-commission-orders",
        "China Reconciliation Statement",
    ], 0)
    section_types = {"Section Break", "Card Break", "Sidebar Item Group"}
    for label, labels, report in (
        ("其他表单", {"其他表单", "Other Forms"}, False),
        ("报表", {"报表", "Reports"}, True),
    ):
        links = [item for index, item in enumerate(items) if index not in used
            and item.get("type") == "Link"
            and (item.get("link_type") == "Report") == report]
        if not links:
            continue
        section = next((item for item in items if item.get("type") in section_types
            and item.get("label") in labels), None)
        if section is None:
            section = frappe._dict(name="selling-group-" + ("reports" if report else "other"),
                type="Section Break", label=label)
        section.update({"child": 0, "collapsible": 1, "keep_closed": 1})
        ordered.append(section)
        for item in links:
            item["child"] = 1
            ordered.append(item)
    for index, item in enumerate(ordered, start=1):
        item["idx"] = index
    sidebar["items"] = ordered


def ensure_operations_management_sidebar(sidebars):
    """Expose a stable internal Page route for the Operations desktop icon."""
    from client_akivision.utils.kpi_page_permissions import (
        can_view_business_form_overview,
        can_view_project_timeout,
        has_dashboard_roles,
    )
    from client_akivision.utils.operations_management import (
        DASHBOARD_SIDEBAR_NAME,
        ICON_LABEL,
        ICON_ROLES,
        RESTRICTED_PAGE_ROLES,
    )

    user_roles = set(frappe.get_roles())
    # Boot is cached across grant changes. Apply current grants in inventory_navigation.configure.
    has_base_access = has_dashboard_roles()
    if not has_base_access and not (user_roles & set((*ICON_ROLES, *RESTRICTED_PAGE_ROLES))):
        return
    key = DASHBOARD_SIDEBAR_NAME.lower()
    if sidebars.get(key, {}).get("items"):
        # Existing sidebar payloads may come from the database and predate
        # the business-form overview page; append the link in-place so a
        # migration is not required just to expose the new route.
        items = sidebars[key]["items"]
        if not any(item.get("link_to") == "business-form-overview" for item in items):
            items.insert(1, frappe._dict({
                "label": "业务表单总表",
                "type": "Link",
                "link_type": "Page",
                "link_to": "business-form-overview",
            }))
        if not any(item.get("link_to") == "project-progress-timeout" for item in items):
            items.insert(1, frappe._dict({
                "label": "项目节点超时表",
                "type": "Link",
                "link_type": "Page",
                "link_to": "project-progress-timeout",
            }))
        _filter_restricted_kpi_links(
            items, can_view_project_timeout(), can_view_business_form_overview(), has_base_access
        )
        return
    sidebars[key] = frappe._dict(
        {
            "label": ICON_LABEL,
            "title": ICON_LABEL,
            "module": "",
            "app": "client_akivision",
            "items": [
                frappe._dict(
                    {
                        "label": "运营指标看板",
                        "type": "Link",
                        "link_type": "Page",
                        "link_to": "operations-kpi-dashboard",
                    }
                ),
                frappe._dict(
                    {
                        "label": "项目节点超时表",
                        "type": "Link",
                        "link_type": "Page",
                        "link_to": "project-progress-timeout",
                    }
                ),
                frappe._dict(
                    {
                        "label": "业务表单总表",
                        "type": "Link",
                        "link_type": "Page",
                        "link_to": "business-form-overview",
                    }
                )
            ],
        }
    )
    _filter_restricted_kpi_links(
        sidebars[key]["items"],
        can_view_project_timeout(),
        can_view_business_form_overview(),
        has_base_access,
    )


def _filter_restricted_kpi_links(items, allow_timeout, allow_overview, has_base_access=True):
    """Filter only this user's boot payload; persisted sidebar rows stay intact."""
    if not has_base_access:
        allowed_links = set()
        if allow_timeout:
            allowed_links.add("project-progress-timeout")
        if allow_overview:
            allowed_links.add("business-form-overview")
        items[:] = [item for item in items if item.get("link_to") in allowed_links]
        return
    items[:] = [
        item for item in items
        if not (
            (item.get("link_to") == "project-progress-timeout" and not allow_timeout)
            or (item.get("link_to") == "business-form-overview" and not allow_overview)
        )
    ]


def hide_sidebar_sections(sidebar, section_labels):
    """Hide selected sections from boot data while preserving saved records."""
    if not sidebar or not sidebar.get("items"):
        return

    visible_items = []
    hide_current_section = False
    section_types = {"Section Break", "Card Break", "Sidebar Item Group"}
    for item in sidebar.get("items", []):
        if item.get("type") in section_types:
            hide_current_section = item.get("label") in section_labels
        if not hide_current_section:
            visible_items.append(item)

    sidebar["items"] = visible_items


def hide_sidebar_links_in_sections(sidebar, section_labels, hidden_links):
    """Hide selected links inside named sections using stable link targets."""
    if not sidebar or not sidebar.get("items"):
        return

    visible_items = []
    in_target_section = False
    section_types = {"Section Break", "Card Break", "Sidebar Item Group"}
    for item in sidebar.get("items", []):
        if item.get("type") in section_types:
            in_target_section = item.get("label") in section_labels
        if in_target_section and item.get("type") == "Link" and item.get("link_to") in hidden_links:
            continue
        visible_items.append(item)

    sidebar["items"] = visible_items


def filter_sidebar_reports(sidebar, visible_report_links, hide_pos=False):
    """Filter only the client-side sidebar payload; database records stay intact."""
    if not sidebar or not sidebar.get("items"):
        return

    visible_items = []
    in_pos_section = False
    in_report_section = False
    for item in sidebar.get("items", []):
        # Some sidebars represent a section heading as a grouped item rather
        # than a Section Break. Treat Master/Setup as an explicit boundary too.
        if item.get("label") in {"设置", "Setup", "主数据", "Master", "Masters"}:
            in_report_section = False

        if item.get("type") in {"Section Break", "Card Break", "Sidebar Item Group"}:
            in_pos_section = hide_pos and item.get("label") in {"POS", "Point of Sale"}
            in_report_section = item.get("label") in {"报表", "Reports"}

        if in_pos_section:
            continue

        # Keep the Reports section itself and only configured links visible.
        # Other records remain unchanged in Workspace Sidebar and can be
        # restored simply by removing this display rule.
        if in_report_section and item.get("type") == "Link":
            if item.get("link_to") not in visible_report_links:
                continue

        visible_items.append(item)

    sidebar["items"] = visible_items
