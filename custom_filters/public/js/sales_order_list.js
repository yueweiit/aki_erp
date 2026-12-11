(function () {
	const filter_fieldname = "custom_process_status";
	const anchor_fieldname = "advance_payment_status";
	const filter_wrapper_class = "custom-filters-process-status";
	let current_settings = wrap_sales_order_list_settings(frappe.listview_settings["Sales Order"] || {});

	Object.defineProperty(frappe.listview_settings, "Sales Order", {
		configurable: true,
		get() {
			return current_settings;
		},
		set(settings) {
			current_settings = wrap_sales_order_list_settings(settings || {});
		},
	});

	function wrap_sales_order_list_settings(settings) {
		if (settings.__custom_filters_process_status) {
			return settings;
		}

		settings.custom_filter_configs = extend_custom_filter_configs(settings.custom_filter_configs);

		const original_onload = settings.onload;
		settings.onload = function (listview) {
			guard_process_status_filters(listview);
			return original_onload?.call(this, listview);
		};

		const original_refresh = settings.refresh;
		settings.refresh = function (listview) {
			const result = original_refresh?.call(this, listview);
			position_process_status_filter(listview);
			return result;
		};
		settings.__custom_filters_process_status = true;

		return settings;
	}

	function extend_custom_filter_configs(existing_configs) {
		return async function (...args) {
			const configs = (typeof existing_configs === "function"
				? await existing_configs.apply(this, args) : existing_configs) || [];
			await frappe.model.with_doctype("Sales Order");
			const field = get_process_status_field();
			const native_filter = field && (field.in_standard_filter ||
				frappe.get_meta("Sales Order").title_field === filter_fieldname ||
				frappe.get_user_settings("Sales Order")?.group_by_fields?.includes(filter_fieldname));
			if (!field || native_filter) {
				return configs.filter(config => config.fieldname !== filter_fieldname);
			}

			const label = __(field.label || "Process Status", null, "Sales Order");
			const filter = {
				fieldname: filter_fieldname, fieldtype: "Select", label, placeholder: label,
				options: ["", ...field.options.split(/\r?\n/).filter(option => option.trim())].join("\n"),
				condition: "=", is_filter: 1,
			};
			if (configs.some(config => config.fieldname === filter_fieldname)) {
				return configs.map(config => config.fieldname === filter_fieldname ? {...config, ...filter} : config);
			}
			return [...configs, filter];
		};
	}

	function get_process_status_field() {
		const field = frappe.get_meta("Sales Order")?.fields.find(df => df.fieldname === filter_fieldname);
		if (field?.fieldtype === "Select" && !field.hidden && field.options?.trim() &&
			frappe.perm.has_perm("Sales Order", field.permlevel, "read")) return field;
	}

	function is_process_status_filter(filter) {
		return filter[0] === "Sales Order" && filter[1] === filter_fieldname;
	}

	function available_filters(filters) {
		return get_process_status_field() ? filters : filters.filter(filter => !is_process_status_filter(filter));
	}

	function guard_process_status_filters(listview) {
		const area = listview.filter_area;
		if (!area || area.__custom_filters_process_status) return;
		area.__custom_filters_process_status = true;
		// Frappe restores saved filters before onload and applies route filters afterwards.
		const get = area.get;
		area.get = function () { return available_filters(get.call(this)); };
		const set_standard_filter = area.set_standard_filter;
		area.set_standard_filter = function (filters) {
			return set_standard_filter.call(this, available_filters(filters));
		};
		if (get_process_status_field()) return;
		const group = area.filter_list;
		const stale = group.filters.filter(filter => filter.field && is_process_status_filter(filter.get_value()));
		if (stale.length) {
			for (const filter of stale) filter.remove();
			group.filters = group.filters.filter(filter => !stale.includes(filter));
			group.update_filter_button();
			group.toggle_empty_filters(!group.filters.length);
		}
		position_process_status_filter(listview);
	}

	function position_process_status_filter(listview) {
		const controls = listview.page.fields_dict;
		const control = controls[filter_fieldname];
		if (!control) return;
		const wrapper = $(control.$wrapper || control.wrapper);
		const field = get_process_status_field();
		if (!field) {
			// A site can independently mark an empty or hidden field as a standard filter.
			wrapper.hide();
			if (control.get_value()) control.set_value("");
			return;
		}
		wrapper.addClass(filter_wrapper_class).attr("data-original-title", __(field.label || "Process Status", null, "Sales Order"));
		const anchor = controls[anchor_fieldname];
		if (anchor) {
			const target = $(anchor.$wrapper || anchor.wrapper);
			if (wrapper.prev()[0] !== target[0]) wrapper.insertAfter(target);
		}
	}
})();
