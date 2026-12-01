(function () {
	const filter_fieldname = "warehouse";
	const filter_wrapper_class = "custom-filters-warehouse";
	let current_settings = wrap_bin_list_settings(frappe.listview_settings["Bin"] || {});

	Object.defineProperty(frappe.listview_settings, "Bin", {
		configurable: true,
		get() {
			return current_settings;
		},
		set(settings) {
			current_settings = wrap_bin_list_settings(settings || {});
		},
	});

	function wrap_bin_list_settings(settings) {
		if (settings.__custom_filters_warehouse_scope) {
			return settings;
		}

		const original_onload = settings.onload;
		const original_refresh = settings.refresh;
		settings.add_fields = [...new Set([...(settings.add_fields || []),
			"item_code", "warehouse", "actual_qty", "reserved_qty", "stock_uom", "stock_value", "company",
		])];
		settings.hide_name_column = true;
		settings.onload = function (listview) {
			if (original_onload) {
				original_onload(listview);
			}
			if (listview.view !== "List") return;

			install_inventory_columns(listview);
			install_company_filter(listview);
			replace_warehouse_filter(listview);
		};
		settings.refresh = function (listview) {
			if (original_refresh) original_refresh(listview);
			if (listview.view !== "List") return;
			sync_warehouse_control(listview);
			listview.page.set_title(__("Inventory Details"));
		};
		settings.__custom_filters_warehouse_scope = true;

		return settings;
	}

	function install_inventory_columns(listview) {
		if (listview._inventory_setup_columns) return;
		// Keep the header and rows in one horizontal viewport. The native result
		// wrapper otherwise clips the last stock/company columns on narrow screens.
		listview.$result.css("overflow-x", "auto");
		listview._inventory_setup_columns = listview.setup_columns.bind(listview);
		listview.setup_columns = function () {
			this.meta = {...this.meta, title_field: "item_code"};
			this._inventory_setup_columns();
			const fields = ["warehouse", "actual_qty", "reserved_qty", "stock_uom", "stock_value", "company"];
			const extra = this.columns.filter(column => column.type === "Field"
				&& !["name", "item_code", ...fields].includes(column.df?.fieldname));
			this.columns = [
				{type: "Subject", df: frappe.meta.get_docfield("Bin", "item_code")},
				{type: "Tag"},
				...fields.map(name => frappe.meta.get_docfield("Bin", name))
					.filter(df => df && frappe.perm.has_perm("Bin", df.permlevel || 0, "read"))
					.map(df => ({type: "Field", df})),
				...extra,
			];
		};
		listview.setup_columns();
		listview.render_header(true);
	}

	function company_value(listview) {
		return listview.filter_area.get().find(row => row[1] === "company" && row[2] === "=")?.[3] || "";
	}

	function install_company_filter(listview) {
		const control = listview.page.fields_dict.company || listview.page.add_field({
			fieldtype: "Link", fieldname: "company", options: "Company", label: __("Company"),
			default: company_value(listview), onchange: () => listview.refresh(),
		});
		if (control._inventory_company_filter_installed) return;
		control._inventory_company_filter_installed = true;
		const event = control.df.change ? "change" : "onchange";
		const original = control.df[event];
		let previous = control.get_value() || "";
		control.df[event] = async function (...args) {
			const company = this.get_value() || "";
			if (company !== previous) {
				previous = company;
				// Preserve the native Company filter while clearing dependent warehouse scope.
				listview._warehouse_scope_request = (listview._warehouse_scope_request || 0) + 1;
				await listview._inventory_warehouse_control?.set_value("");
				await listview.filter_area.remove("warehouse");
				const old_filter = listview.filter_area.filter_list.get_filter("company");
				if (old_filter) old_filter.remove();
			}
			return original ? original.apply(this, args) : listview.refresh();
		};
	}

	function replace_warehouse_filter(listview, attempts = 0) {
		if (listview.page.wrapper.find(`.${filter_wrapper_class}`).length) {
			return;
		}

		const native_control = listview.page.fields_dict[filter_fieldname];
		if (!native_control) {
			if (attempts < 10) {
				setTimeout(() => replace_warehouse_filter(listview, attempts + 1), 100);
			}
			return;
		}

		const $replacement = $("<div>")
			.addClass(`form-group frappe-control input-max-width col-md-2 ${filter_wrapper_class}`)
			.insertBefore(native_control.$wrapper || native_control.wrapper);

		$(native_control.$wrapper || native_control.wrapper).remove();
		delete listview.page.fields_dict[filter_fieldname];

		const $control_parent = $("<div>");
		const control = frappe.ui.form.make_control({
			parent: $control_parent,
			df: {
				fieldtype: "Link",
				fieldname: filter_fieldname,
				label: __("仓库"),
				options: "Warehouse",
				placeholder: __("仓库"),
				get_query: () => ({filters: company_value(listview) ? {company: company_value(listview)} : {}}),
				onchange() {
					return apply_warehouse_scope_filter(listview, this.get_value());
				},
			},
			render_input: true,
		});

		listview._inventory_warehouse_control = control;
		install_warehouse_filter_sync(listview);
		control.refresh();
		style_as_standard_filter($replacement, control);
		sync_warehouse_control(listview);
	}

	function reset_warehouse_control(listview) {
		listview._warehouse_scope_request = (listview._warehouse_scope_request || 0) + 1;
		listview._warehouse_scope_pending = null;
		listview._warehouse_scope_filter = null;
		// Update display and model without launching another warehouse lookup.
		listview._inventory_warehouse_control?.set_input("");
	}

	function sync_warehouse_control(listview) {
		const control = listview._inventory_warehouse_control;
		if (!control) return;
		const filters = listview.filter_area.get().filter(row => row[1] === filter_fieldname)
			.map(row => row.slice(0, 4));
		// Removing the old scope is part of a pending lookup; a newly added
		// warehouse filter, however, supersedes that lookup.
		if (listview._warehouse_scope_pending && !filters.length) return;
		const signature = JSON.stringify(filters);
		if (signature === listview._warehouse_scope_filter) return;
		reset_warehouse_control(listview);
		listview._warehouse_scope_filter = signature;
		const filter = filters.length === 1 ? filters[0] : null;
		if (filter?.[2] === "=") control.set_input(filter[3]);
		else if (filter?.[2] === "in" && Array.isArray(filter[3]) && filter[3].length === 1) {
			control.set_input(filter[3][0]);
		}
	}

	function install_warehouse_filter_sync(listview) {
		const area = listview.filter_area;
		const remove = area.remove.bind(area);
		const clear = area.clear.bind(area);
		const on_change = area.filter_list.on_change;
		listview._inventory_remove_warehouse_filter = () => remove(filter_fieldname);
		area.remove = function (fieldname) {
			if (fieldname === filter_fieldname) reset_warehouse_control(listview);
			return remove(fieldname);
		};
		area.clear = function (...args) {
			reset_warehouse_control(listview);
			return clear(...args);
		};
		area.filter_list.on_change = function (...args) {
			sync_warehouse_control(listview);
			return on_change.apply(this, args);
		};
	}

	function style_as_standard_filter($replacement, control) {
		$replacement
			.attr("data-fieldtype", "Link")
			.attr("data-fieldname", filter_fieldname)
			.attr("data-original-title", __("仓库"));

		control.$wrapper.find(".link-field").appendTo($replacement);
		$replacement.find(".form-control").addClass("input-xs");
		$replacement.append(`<span class="tooltip-content">${filter_fieldname}</span>`);
	}

	function apply_warehouse_scope_filter(listview, warehouse) {
		const request = (listview._warehouse_scope_request || 0) + 1;
		listview._warehouse_scope_request = request;
		listview._warehouse_scope_pending = request;
		return listview._inventory_remove_warehouse_filter().then(() => {
			if (request !== listview._warehouse_scope_request) return;
			if (!warehouse) {
				listview._warehouse_scope_pending = null;
				sync_warehouse_control(listview);
				listview.refresh();
				return;
			}

			return frappe.call({
				method: "custom_filters.custom_filters.warehouse.get_leaf_warehouses",
				args: {
					warehouse: warehouse,
				},
				callback(r) {
					if (request !== listview._warehouse_scope_request) return;
					const leaf_warehouses = r.message || [];
					const filter = ["Bin", filter_fieldname, leaf_warehouses.length ? "in" : "=",
						leaf_warehouses.length ? leaf_warehouses : "__no_leaf_warehouse__"];
					listview._warehouse_scope_pending = null;
					listview._warehouse_scope_filter = JSON.stringify([filter]);
					return listview.filter_area.add([filter]);
				},
				error() {
					if (request === listview._warehouse_scope_request) reset_warehouse_control(listview);
				},
			});
		});
	}
})();
