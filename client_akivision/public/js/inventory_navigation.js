// Resolve old Desk links before Frappe loads the Bin list or the Stock workspace.
(() => {
	const access = frappe.boot?.aki_inventory;
	if (!access) return;
	// Desk's "new" search reads can_create directly. Do not change the real
	// purchase permissions or the ability to open a linked document.
	const search = frappe.search?.utils;
	function visible(option) {
		const [kind, target] = Array.isArray(option.route) ? option.route : [];
		if (option.match === "Item Price" || target === "Item Price") return false;
		if (!access.details && target === "Bin") return false;
		if (kind === "query-report" && !frappe.boot.allowed_reports?.[target]) return false;
		if (!access.reader) return true;
		if (option.type === "New" || !kind) return false;
		if (kind === "query-report") return target === "Realtime Inventory" && access.report;
		if (["Form", "List"].includes(kind)) {
			return option.route[2] !== "Report" && frappe.boot.user.can_search.includes(target);
		}
		return Boolean(frappe.boot.page_info?.[kind]);
	}
	for (const key of ["get_creatables", "get_frequent_links", "get_recent_pages", "get_doctypes", "get_pages"]) {
		const original = search?.[key];
		if (original) search[key] = function (...args) {
			return original.apply(this, args).filter(visible);
		};
	}

	const ordersOnly = access.reader && frappe.boot.workspace_sidebar_item?.selling?.items?.some(
		item => item.link_type === "DocType" && item.link_to === "Sales Order"
	);
	const redirectStock = !access.details && access.report;
	if (!ordersOnly && !redirectStock) return;
	const router = frappe.router;
	const route = router.route;

	function exact(value) {
		if (typeof value === "string" && value.startsWith("[")) {
			try { value = JSON.parse(value); } catch { return value; }
		}
		if (!Array.isArray(value)) return value;
		if (value[0] === "=") return value[1];
		if (value[0] === "in") return typeof value[1] === "string" ? value[1].split(",") : value[1];
		if (["like", "not like", "!=", "not in", "is", "between"].includes(value[0])) return;
		return value;
	}

	router.route = function (...args) {
		const path = this.get_sub_path();
		if (ordersOnly && /^(?:workspace\/)?selling\/?$/i.test(path)) {
			frappe.route_options = null;
			history.replaceState(history.state, "", this.make_url(["sales-order"]));
		} else if (redirectStock && /^(?:bin(?:\/view\/.*)?|list\/bin(?:\/.*)?|stock|workspace\/stock)\/?$/i.test(path)) {
			this.set_route_options_from_url();
			const params = new URLSearchParams();
			for (const field of ["company", "warehouse", "item_group", "item_code", "from_date", "to_date"]) {
				const value = exact(frappe.route_options?.[field]);
				if (!value) continue;
				if (field === "item_code") {
					params.set(field, JSON.stringify(Array.isArray(value) ? value : [value]));
				} else if (typeof value === "string") {
					params.set(field, value);
				}
			}
			frappe.route_options = null;
			const url = this.make_url(["query-report", "Realtime Inventory"]);
			history.replaceState(history.state, "", url + (params.size ? "?" + params : ""));
		}
		return route.apply(this, args);
	};
})();
