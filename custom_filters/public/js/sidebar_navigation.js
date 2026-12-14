(function () {
	const MAX_ROUTES = 128;
	const embedded_desk = window.frameElement?.hasAttribute("data-frappe-embedded-desk");

	function route_identity() {
		const route = frappe.get_route?.() || [];
		if (["List", "Form", "Tree"].includes(route[0]) && route[1]) {
			return {key: JSON.stringify(["DocType", route[1]]), entity: route[1], type: "DocType"};
		}
		if (route[0] === "query-report" && route[1]) {
			return {key: JSON.stringify(["Report", route[1]]), entity: route[1], type: "Report"};
		}
		if (route.length === 1 && route[0]) {
			return {key: JSON.stringify(["Page", route[0]]), entity: route[0], type: "Page"};
		}
		return null;
	}

	function storage_key() {
		return `custom_filters:sidebar_routes:v1:${frappe.boot.sitename || location.host}:${frappe.session.user}`;
	}

	function read_map(key) {
		try {
			const value = JSON.parse(localStorage.getItem(key) || "{}");
			return value && typeof value === "object" && !Array.isArray(value) ? value : {};
		} catch {
			// Storage can be unavailable or contain an older invalid value.
			return {};
		}
	}

	function link_matches(item, identity) {
		if (item.type !== "Link") return false;
		if (item.link_type === identity.type && item.link_to === identity.entity) return true;
		if (item.link_type !== "URL") return false;
		try {
			const target = new URL(item.url || item.link_to, location.href);
			const current = new URL(location.href);
			const path = url => url.pathname.replace(/^\/app\//, "/desk/").replace(/\/$/, "");
			const form = identity.type === "DocType" && frappe.get_route()[0] === "Form";
			const same_path = path(target) === path(current)
				|| (form && path(target).split("/").filter(Boolean).length === 2
					&& path(current).startsWith(path(target) + "/"));
			return target.origin === current.origin && same_path
				// Native lists can replace the URL with their data filters. Missing
				// navigation-only parameters must not discard a remembered module.
				&& (form || [...target.searchParams].every(([key, value]) =>
					!current.searchParams.has(key) || current.searchParams.get(key) === value));
		} catch {
			return false;
		}
	}

	function candidates_for(identity, sidebars = frappe.boot.workspace_sidebar_item || {}) {
		return Object.entries(sidebars)
			.filter(([, sidebar]) => sidebar.items?.some(item => link_matches(item, identity)))
			.map(([name, sidebar]) => sidebar.label || name)
			.filter(name => sidebars[name.toLowerCase()]);
	}

	function remember(identity, title, candidates) {
		if (embedded_desk || !identity || !candidates.includes(title)) return;
		try {
			const key = storage_key();
			const choices = read_map(key);
			if (choices[identity.key] === title) return;
			delete choices[identity.key];
			choices[identity.key] = title;
			const entries = Object.entries(choices).slice(-MAX_ROUTES);
			localStorage.setItem(key, JSON.stringify(Object.fromEntries(entries)));
		} catch {
			// Failing to persist a UI preference must not interrupt navigation.
		}
	}

	function install() {
		const Sidebar = window.frappe?.ui?.Sidebar;
		if (!Sidebar) return false;
		if (Sidebar.prototype.__custom_filters_navigation) return true;
		const original_resolve = Sidebar.prototype.resolve_sidebar;
		Sidebar.prototype.resolve_sidebar = function (entity, module) {
			const identity = route_identity();
			if (!identity) return original_resolve.call(this, entity, module);
			// Another app can expose its rendered links without changing the saved sidebar.
			const view = this.get_sidebar_route_view?.(identity);
			const candidates = candidates_for(identity, view?.sidebars);
			this.preferred_sidebars = candidates;
			const saved = embedded_desk ? undefined : read_map(storage_key())[identity.key];
			let target = candidates.includes(this.sidebar_title) ? this.sidebar_title : null;
			if (!target && candidates.includes(saved)) target = saved;
			if (!target && candidates.includes(view?.preferred)) target = view.preferred;
			// The legacy sidebar_item_map has no owner, so it cannot be migrated
			// safely into a preference scoped to the current site and user.
			if (!target) {
				const defaults = this.get_workspace_sidebars(identity.entity)
					.filter(title => candidates.includes(title));
				const app = module && frappe.boot.module_app[module.toLowerCase().replace(/[ -]/g, "_")];
				const in_app = module ? this.filter_sidebars_from_app(defaults, app) : defaults;
				target = in_app.find(title => title.toLowerCase() === module?.toLowerCase()) || in_app[0];
				if (!target && !in_app.length && module) target = this.resolve_module_sidebar(module);
			}
			remember(identity, target, candidates);
			return target;
		};
		Sidebar.prototype.store_last_show_sidebar_for_item = function () {
			const identity = route_identity();
			if (!identity) return;
			const view = this.get_sidebar_route_view?.(identity);
			remember(identity, this.sidebar_title, candidates_for(identity, view?.sidebars));
		};
		Sidebar.prototype.__custom_filters_navigation = true;
		return true;
	}

	if (!install()) {
		const timer = window.setInterval(() => {
			if (install()) window.clearInterval(timer);
		}, 50);
		window.setTimeout(() => window.clearInterval(timer), 10000);
	}
})();
