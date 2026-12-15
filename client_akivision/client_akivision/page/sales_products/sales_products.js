frappe.pages["sales-products"].on_page_load = function (wrapper) {
	const item_group = "成品";
	const product_scopes = {
		all: __("All Active Finished Goods"),
		sellable: __("Sellable Finished Goods"),
	};
	const product_filters = (scope) => [
		["Item", "item_group", "in", [item_group]],
		...(scope === "sellable" ? [["Item", "is_sales_item", "in", [1]]] : []),
		["Item", "disabled", "in", [0]],
	];
	const route_scope = () => {
		const scope = new URLSearchParams(window.location.search).get("product_scope")
			?? frappe.route_options?.product_scope;
		return Object.hasOwn(product_scopes, scope) ? scope : null;
	};

	class SalesProductListView extends frappe.views.ListView {
		setup_page_head() {
			super.setup_page_head();
			this.product_scope_buttons = Object.entries(product_scopes).map(([scope, label]) => [
				scope, this.page.add_inner_button(label, () => this.set_product_scope(scope)),
			]);
			this.update_product_scope_buttons();
		}

		update_product_scope_buttons() {
			for (const [scope, button] of this.product_scope_buttons || []) {
				const selected = scope === this.product_scope;
				button.toggleClass("active", selected).attr("aria-pressed", String(selected));
			}
		}

		async set_product_scope(scope) {
			if (scope === this.product_scope || this.switching_product_scope) return;
			const previous_scope = this.product_scope;
			this.switching_product_scope = true;
			for (const [, button] of this.product_scope_buttons) button.prop("disabled", true);
			try {
				if (this.aki_pager) {
					await this.aki_pager.load({
						filter_change: {
							filters: [...super.get_filters_for_args(), ...product_filters(scope)],
							apply: () => { this.product_scope = scope; },
						},
					});
				} else {
					this.product_scope = scope;
					this.start = 0;
					// The native throttle can return the previous refresh's promise.
					await super.refresh();
				}
			} catch {
				this.product_scope = previous_scope;
				this.last_args = null;
				frappe.show_alert({
					message: __("Could not load the list page. Please try again."),
					indicator: "red",
				});
			} finally {
				this.switching_product_scope = false;
				this.update_product_scope_buttons();
				for (const [, button] of this.product_scope_buttons) button.prop("disabled", false);
			}
		}

		async before_refresh() {
			if (!frappe.route_options || !this.filter_area) return;
			const scope = route_scope();
			const filters = super.parse_filters_from_route_options();
			frappe.route_options = null;
			if (!scope && !filters.length) return;

			// Skip the fixed filters added to the URL, including legacy equality filters.
			for (const [dt, field, , [value]] of product_filters(scope || "sellable")) {
				const index = filters.findLastIndex((filter) => filter[0] === dt && filter[1] === field
					&& ["=", "in"].includes(filter[2]) && String(filter[3]) === String(value));
				if (index >= 0) filters.splice(index, 1);
			}
			this.product_scope = scope || "all";
			this.start = 0;
			this.update_product_scope_buttons();
			this.filters = filters;
			await this.filter_area.clear(false);
			if (filters.length) await this.filter_area.set(filters);
		}

		get_filters_for_args() {
			return [...super.get_filters_for_args(), ...product_filters(this.product_scope)];
		}

		get_search_params() {
			const params = super.get_search_params();
			params.set("product_scope", this.product_scope);
			return params;
		}

		set_primary_action() {
			super.set_primary_action();
			if (this.can_create && !frappe.boot.read_only) {
				const label = __("添加产品");
				this.page.btn_primary.attr("data-label", label).find("span").text(label);
			}
		}

		make_new_doc() {
			if (this.can_create && !frappe.boot.read_only) {
				window.client_akivision_create_sales_product(this, item_group);
			}
		}
	}

	frappe.ui.make_app_page({ parent: wrapper, single_column: true, disable_sidebar_toggle: true });
	const listview = new SalesProductListView({
		doctype: "Item", parent: wrapper, _sales_product_view: true,
		product_scope: route_scope() || "all",
	});
	wrapper.addEventListener("click", (event) => {
		const row = event.target.closest(".list-row");
		if (!row || event.target.closest("input, button, .filterable, .list-row-like") || event.ctrlKey || event.metaKey || event.shiftKey) return;
		const link = row.querySelector(".list-subject a");
		if (!link || (event.target.closest("a") && event.target.closest("a") !== link)) return;
		event.preventDefault();
		event.stopPropagation();
		window.client_akivision_show_sales_product?.(
			decodeURIComponent(link.pathname.split("/").pop()), listview.product_scope,
		);
	}, true);
	listview.set_breadcrumbs = function () {
		frappe.breadcrumbs.add({ type: "Custom", label: __("销售") + " / " + __("产品表"), route: "/desk/sales-products" });
	};
	wrapper.sales_product_listview = listview;
	wrapper.sales_product_first_show = true;
};

frappe.pages["sales-products"].on_page_show = function (wrapper) {
	const listview = wrapper.sales_product_listview;
	if (!listview) return;
	window.cur_list = listview;
	if (wrapper.sales_product_first_show) {
		wrapper.sales_product_first_show = false;
		return;
	}
	listview.show();
};
