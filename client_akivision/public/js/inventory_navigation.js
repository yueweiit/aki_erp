// Resolve old Desk links before Frappe loads the Bin list or the Stock workspace.
(() => {
	const access = frappe.boot?.aki_inventory;
	if (!access) return;
	const policy = frappe.boot.aki_permission_policy;
	const denied = new Set(policy?.denied_pages || []);
	const hidden = new Set(policy?.hidden_doctypes || []);
	const user = frappe.boot.user;
	const readOnly = new Set(policy?.read_only_doctypes || []);
	if (policy?.can_maintain_items === false) {
		readOnly.add("Item");
		readOnly.add("Product List");
	}
	if (readOnly.size) {
		// Native form permissions merge shares and the System Manager import shortcut
		// after boot. Keep those overrides from reintroducing maintenance actions.
		const getPerm = frappe.perm.get_perm;
		frappe.perm.get_perm = function (doctype, ...args) {
			const result = getPerm.call(this, doctype, ...args);
			if (!readOnly.has(doctype) || !result?.[0]) return result;
			return result.map(row => row && ({...row, create: 0, write: 0, delete: 0, import: 0, submit: 0, cancel: 0, amend: 0}));
		};
	}
	if (frappe.boot.aki_amount_protection?.enabled) {
		// Skip the session-defaults editor, not the user's actual business defaults.
		// The notification entry remains available with the protected count-only view.
		if (frappe.ui?.toolbar?.fetch_session_defaults) {
			frappe.ui.toolbar.fetch_session_defaults = () => {
				frappe.boot.session_defaults = [];
			};
		}
		// Use Frappe's document cache for the permitted report's limited metadata only.
		const report = access.report_meta;
		if (access.report && report?.name === "Realtime Inventory" && frappe.boot.allowed_reports?.[report.name]) {
			frappe.model.sync({
				docs: [{...report, doctype: "Report"}],
				docinfo: {doctype: "Report", name: report.name},
			});
		}
		// Native System Manager shortcuts ignore the boot lists. The controlled
		// output buttons use the form's own document permissions instead.
		frappe.model.can_import = () => false;
		frappe.model.can_export = () => false;
	} else if (readOnly.size) {
		const canImport = frappe.model.can_import;
		frappe.model.can_import = function (doctype, ...args) {
			return !readOnly.has(doctype) && canImport.call(this, doctype, ...args);
		};
	}
	function blockedDoc(doctype, creating) {
		if (!doctype) return false;
		if (hidden.has(doctype)) return true;
		const allowed = creating ? user?.can_create : user?.can_read;
		return Array.isArray(allowed) && !allowed.includes(doctype);
	}

	function creatingDoc(doctype, name) {
		if (!doctype || !name) return false;
		const doc = frappe.get_doc?.(doctype, name);
		if (doc) return !!doc.__islocal;
		// create_new.js uses the DocType slug and ten letters. Older IDs used a counter.
		const prefix = "new-" + doctype.toLowerCase().replace(/ /g, "-") + "-";
		return name === "new" || (name.startsWith(prefix) && /^(?:[a-z]{10}|\d+)$/.test(name.slice(prefix.length)));
	}

	function blockedRoute(path) {
		const [first, second, ...rest] = path.replace(/^\/?(?:app|desk)\//, "").split("/");
		if (denied.has(first) || (first === "page" && denied.has(second))) return true;
		if (first === "query-report" && second && frappe.boot.allowed_reports) {
			return !Object.hasOwn(frappe.boot.allowed_reports, second);
		}
		if (["Form", "List", "Tree"].includes(first)) return blockedDoc(second, first === "Form" && creatingDoc(second, rest.join("/")));
		const doctype = frappe.router.routes?.[first]?.doctype || policy?.restricted_routes?.[first];
		return blockedDoc(doctype, creatingDoc(doctype, [second, ...rest].join("/")));
	}
	// Desk's "new" search reads can_create directly. Do not change the real
	// purchase permissions or the ability to open a linked document.
	const search = frappe.search?.utils;
	function visible(option) {
		const [kind, target] = Array.isArray(option.route) ? option.route : [];
		if (denied.has(kind) || denied.has(option.match) || hidden.has(option.match)) return false;
		if (typeof option.route === "string" && blockedRoute(option.route)) return false;
		if (["Form", "List", "Tree"].includes(kind) &&
			blockedDoc(target, kind === "Form" && creatingDoc(target, option.route.slice(2).join("/")))) return false;
		if (option.type === "New" && blockedDoc(option.match, true)) return false;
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
	if (!ordersOnly && !redirectStock && !policy) return;
	const toOrders = path => ordersOnly && /^(?:workspaces?\/)?selling\/?$/i.test(path);
	const toInventory = path => redirectStock && /^(?:bin(?:\/view\/.*)?|list\/bin(?:\/.*)?|stock|workspaces?\/stock)\/?$/i.test(path);

	// Restoring a tab must not consume URL filters, change the landing job or
	// navigate. Resolve permitted redirects before checking the old destination.
	window.custom_filters_resolve_desk_tab_route = function (parts) {
		const path = parts.join("/");
		if (toOrders(path)) parts = ["List", "Sales Order", "List"];
		else if (toInventory(path)) parts = ["query-report", "Realtime Inventory"];
		if (policy && blockedRoute(parts.join("/"))) return null;
		const pages = frappe.boot.workspaces?.pages;
		if (parts[0] === "Workspaces" && parts[1] && Array.isArray(pages) &&
			!pages.some(page => page.name === parts.at(-1))) return null;
		return parts;
	};

	const router = frappe.router;
	const route = router.route;
	let notified = false;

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
		if (toOrders(path)) {
			frappe.route_options = null;
			history.replaceState(history.state, "", this.make_url(["sales-order"]));
		} else if (toInventory(path)) {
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
		} else if (policy && blockedRoute(path)) {
			frappe.route_options = null;
			const home = window.client_akivision?.job_home?.fallback_route?.() || ["desktop"];
			const fallback = blockedRoute(home.join("/")) ? ["desktop"] : home;
			history.replaceState(history.state, "", this.make_url(fallback));
			if (!notified) {
				notified = true;
				frappe.show_alert({message: __("This page is unavailable for your role. Your home page has been opened."), indicator: "blue"});
			}
		}
		return route.apply(this, args);
	};
})();
