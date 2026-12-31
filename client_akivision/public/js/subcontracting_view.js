(() => {
	const titles = {
		"Purchase Order": "Subcontracting Purchase Orders",
		"Stock Entry": "Subcontracting Stock Movements",
	};
	const isScopedList = ([type, doctype, view, scope] = []) =>
		type === "List" && view === "List" && scope === "subcontracting" && Object.hasOwn(titles, doctype);

	function queryFilters(rows, doctype) {
		const fields = new Map();
		for (const [table, field, operator, value] of rows) {
			const key = table === doctype ? field : `${table}.${field}`;
			if (!fields.has(key)) fields.set(key, []);
			fields.get(key).push([operator, value]);
		}
		const params = new URLSearchParams();
		for (const [field, filters] of fields) {
			const [[operator, value]] = filters;
			const simple = filters.length === 1 && operator === "=" &&
				(typeof value === "number" || (typeof value === "string" && !value.startsWith("[")));
			// Desk's route parser accepts groups of [operator, value] pairs.
			params.set(field, simple ? value : JSON.stringify(filters));
		}
		return params;
	}

	function scopedPath(item) {
		const url = new URL(item.aki_subcontracting_route, window.location.origin);
		const filters = JSON.parse(item.filters || "[]") || [];
		const params = queryFilters(filters, item.link_to);
		if (!filters.length && item.route_options) {
			for (const [field, value] of Object.entries(JSON.parse(item.route_options) || {})) {
				// The scoped route already selects the workspace sidebar.
				if (field === "sidebar") continue;
				params.set(field, Array.isArray(value)
					? JSON.stringify(Array.isArray(value[0]) ? value : [value])
					: value);
			}
		}
		url.search = params.toString();
		if (item.tab) url.hash = item.tab;
		return url.pathname + url.search + url.hash;
	}
	(window.client_akivision ||= {}).subcontracting_path = scopedPath;

	// Scoped lists have their own route so saved filters, open tabs and the
	// browser history cannot turn a Subcontracting link into the general list.
	const sidebar = frappe.ui.Sidebar.prototype;
	const resolveSidebar = sidebar.resolve_sidebar;
	const generalSidebars = {"Purchase Order": "Buying", "Stock Entry": "Stock"};
	sidebar.resolve_sidebar = function (entity, module) {
		if (isScopedList(frappe.get_route() || []) && this.all_sidebar_items.subcontracting) {
			this.preferred_sidebars = ["Subcontracting"];
			return "Subcontracting";
		}
		const resolved = resolveSidebar.call(this, entity, module);
		// A previously remembered sidebar can point at Subcontracting even
		// when the current route is the general purchase or stock list.
		const general = generalSidebars[entity];
		if (resolved?.toLowerCase() === "subcontracting" && general
			&& this.all_sidebar_items[general.toLowerCase()]) return general;
		return resolved;
	};
	const link = frappe.ui.sidebar_item.TypeLink.prototype;
	const getPath = link.get_path;
	link.get_path = function () {
		return this.item.aki_subcontracting_route ? scopedPath(this.item) : getPath.call(this);
	};

	const links = frappe.widget.widget_factory.links.prototype;
	const setBody = links.set_body;
	links.set_body = function () {
		setBody.call(this);
		this.links.forEach((link, index) => {
			if (link.aki_subcontracting_route) {
				this.link_list[index].attr("href", scopedPath(link));
			}
		});
	};

	const list = frappe.views.ListView.prototype;
	const setup = list.setup_view;
	list.setup_view = function () {
		if (this.parent.label && isScopedList(this.parent.label.split("/"))) configure(this);
		return setup.call(this);
	};

	function configure(view) {
		view.akiSubcontracting = true;
		view.page.set_title(__(titles[view.doctype]));
		// A switch to Report Builder or Calendar would drop this list's scope.
		view.setup_view_menu = () => {};
		view.save_view_user_settings = () => {};
		view.get_url_with_filters = () => {
			const url = new URL(window.location.href);
			url.search = queryFilters(view.get_filters_for_args(), view.doctype).toString();
			return url.href;
		};
		const beforeRefresh = view.before_refresh.bind(view);
		let firstOpen = true;
		view.before_refresh = async function () {
			// Desk supplies an empty options object when navigating to a plain list link.
			// Clear the previous preset when the same scoped ListView is reused.
			if (firstOpen || (frappe.route_options && !Object.keys(frappe.route_options).length)) {
				await view.filter_area.clear(false);
				firstOpen = false;
			}
			return beforeRefresh();
		};

		const callArgs = view.get_call_args.bind(view);
		view.get_call_args = () => {
			const request = callArgs();
			request.args.aki_subcontracting = 1;
			return request;
		};
		view.aki_get_record_count = ({filters, or_filters}, limit) => frappe.xcall(
			"frappe.desk.reportview.get_count", {
				doctype: view.doctype, filters, fields: [], limit,
				distinct: filters.some(row => row[0] !== view.doctype), aki_subcontracting: 1,
				...(or_filters ? {or_filters} : {}),
			}, "GET"
		);
		view.get_count_str = () => count(view);
		const afterRender = view.after_render.bind(view);
		view.after_render = () => {
			afterRender();
			if (!view.data.length) {
				view.$no_result.find(".msg-box p").first().text(__("No matching subcontracting records."));
			}
		};
		if (view.doctype === "Purchase Order") {
			view.make_new_doc = () => {
				const defaults = {};
				for (const [doctype, field, operator, value] of view.get_filters_for_args()) {
					if (doctype === view.doctype && operator === "=" && frappe.model.is_non_std_field(field)
						&& view.meta.fields.some(df => df.fieldname === field && !df.read_only)) {
						defaults[field] = value;
					}
				}
				frappe.new_doc(view.doctype, {...defaults, is_subcontracted: 1});
			};
		}
	}

	async function count(view) {
		const filters = view.get_filters_for_args();
		const total = await view.aki_get_record_count({filters}, view.count_upper_bound);
		view.total_count = total;
		const loaded = view.data.length;
		const unique = new Set(view.data.map(row => row.name)).size;
		view.count_without_children = unique === loaded ? undefined : unique;
		const format = number => format_number(number, null, 0);
		let totalLabel = total == null ? "??" : format(total);
		if (total != null && loaded > total) totalLabel = format(loaded) + "+";
		else if (total === view.count_upper_bound) totalLabel = format(total - 1) + "+";
		return unique === loaded
			? __("{0} of {1}", [format(loaded), totalLabel])
			: __("{0} of {1} ({2} rows with children)", [format(unique), totalLabel, format(loaded)]);
	}
})();
