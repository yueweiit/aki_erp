(function () {
	const visible_field = name => frappe.boot?.aki_inventory?.values !== false
		|| !["stock_value", "valuation_rate"].includes(name);
	const filter_fieldname = "warehouse";
	const filter_wrapper_class = "custom-filters-warehouse";
	const stock_location_fieldname = "inventory_stock_location";
	const in_transit_qty_fieldname = "ordered_qty";
	const total_stock_qty_fieldname = "inventory_total_qty";
	const projected_available_qty_fieldname = "inventory_projected_available_qty";
	const empty_cell = '<span class="text-muted">—</span>';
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

	install_in_transit_filter_label();

	function wrap_bin_list_settings(settings) {
		if (settings.__custom_filters_warehouse_scope) {
			return settings;
		}

		const original_onload = settings.onload;
		const original_refresh = settings.refresh;
		settings.add_fields = [...new Set([...(settings.add_fields || []),
			"item_code", "warehouse", "actual_qty", "reserved_qty", "stock_uom", "stock_value", "company",
		])].filter(visible_field);
		settings.hide_name_column = true;
		settings.hide_name_filter = true;
		settings.onload = function (listview) {
			if (original_onload) {
				original_onload(listview);
			}
			if (listview.view !== "List") return;

			install_inventory_columns(listview);
			replace_item_code_filter(listview);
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

	function replace_item_code_filter(listview, attempts = 0) {
		const page = listview.page;
		const original = page.fields_dict.item_code;
		if (!original) {
			if (attempts < 10) setTimeout(() => replace_item_code_filter(listview, attempts + 1), 100);
			return;
		}
		if (original.df.fieldtype !== "Link") return;

		const value = original.get_value();
		const parent = original.$wrapper.parent();
		const control = page.add_field({
			fieldtype: "Data",
			fieldname: "item_code",
			label: __("Item Code Prefix"),
			condition: "like",
			onchange: original.df.onchange,
		}, parent);
		// Existing exact item selections from routes and saved filters keep their operator.
		control.df.match_type = original.df.match_type || (value ? "=" : "like");
		original.$wrapper.remove();
		control.$wrapper.prependTo(parent);

		const area = listview.filter_area;
		const filter_list = area.filter_list;
		const restored_id_filter = filter_list.get_filter("name");
		const restored_id = restored_id_filter?.get_value();
		const saved_filters = listview.view_user_settings?.filters;
		const is_legacy_id_search = restored_id?.[0] === "Bin" && restored_id[2] === "like"
			&& /^%[^%]+%$/.test(restored_id[3]) && Array.isArray(saved_filters)
			&& saved_filters.some(filter => restored_id.every((part, index) => part === filter[index]));
		const remove_restored_id = () => {
			// The hidden ID search may have been restored into the advanced filters.
			if (is_legacy_id_search && restored_id_filter.field
				&& restored_id_filter.get_value().every((part, index) => part === restored_id[index])) {
				restored_id_filter.remove();
				return true;
			}
		};

		const restored_filter = filter_list.get_filter("item_code");
		const prefix = !value && read_item_code_prefix(restored_filter?.get_value());
		control.set_input(prefix || value || "");
		if (prefix) {
			control.df.match_type = "like";
			restored_filter.remove();
			remove_restored_id();
			filter_list.update_filters();
		}

		const set_standard_filter = area.set_standard_filter.bind(area);
		area.set_standard_filter = function (filters) {
			// Normalize prefixes from routes and saved filter presets before they enter the input.
			return set_standard_filter(filters.map(filter => {
				const restored_prefix = read_item_code_prefix(filter);
				return restored_prefix ? [...filter.slice(0, 3), restored_prefix, ...filter.slice(4)] : filter;
			}));
		};

		control.$input.on("input", () => {
			control.df.match_type = "like";
			if (control.get_input_value().trim() && remove_restored_id()) filter_list.update_filters();
		});

		const get_standard_filters = area.get_standard_filters.bind(area);
		area.get_standard_filters = function () {
			const filters = get_standard_filters();
			const prefix = (control.get_value() || "").trim();
			const item_filter = filters.find(row => row[0] === "Bin" && row[1] === "item_code" && row[2] === "like");
			if (item_filter && prefix && !prefix.includes("%")) {
				item_filter[3] = prefix.replace(/[\\_]/g, "\\$&") + "%";
			}
			return filters;
		};
	}

	function read_item_code_prefix(filter = []) {
		const [doctype, field, condition, pattern] = filter;
		if (doctype !== "Bin" || field !== "item_code" || condition !== "like") return;
		if (typeof pattern === "string" && /^(?:[^%_\\]|\\[\\_])+%$/.test(pattern)) {
			const prefix = pattern.slice(0, -1).replace(/\\([\\_])/g, "$1");
			if (prefix === prefix.trim()) return prefix;
		}
	}

	function install_inventory_columns(listview) {
		if (listview._inventory_setup_columns) return;
		// Keep the header and rows in one horizontal viewport. The native result
		// wrapper otherwise clips the last stock columns on narrow screens.
		listview.$result.css("overflow-x", "auto");
		listview._inventory_setup_columns = listview.setup_columns.bind(listview);
		listview.setup_columns = function () {
			this.meta = {...this.meta, title_field: "item_code"};
			this._inventory_setup_columns();
			const fields = ["warehouse", "actual_qty", "reserved_qty", "stock_uom", "stock_value"].filter(visible_field);
			const extra = this.columns
				.filter(column => column.type === "Field" && visible_field(column.df?.fieldname)
					&& !["name", "item_code", "company", ...fields].includes(column.df?.fieldname))
				.map(column => ({...column, df: label_inventory_field(column.df)}));
			const stock_columns = fields.map(readable_inventory_field)
				.filter(Boolean)
				.map(df => ({type: "Field", df}));
			const warehouse_column = stock_columns.findIndex(column => column.df.fieldname === "warehouse");
			if (warehouse_column !== -1) {
				stock_columns.splice(warehouse_column + 1, 0, {
					type: "Field",
					df: {fieldname: stock_location_fieldname, label: __("Stock Location"), fieldtype: "Data"},
				});
			}
			const actual_stock_column = stock_columns.findIndex(column => column.df.fieldname === "actual_qty");
			if (actual_stock_column !== -1 && readable_inventory_field(in_transit_qty_fieldname)) {
				const quantity_field = {
					fieldtype: "Float",
					precision: stock_columns[actual_stock_column].df.precision,
				};
				stock_columns.splice(actual_stock_column + 1, 0, {
					type: "Field",
					df: {
						...quantity_field,
						fieldname: total_stock_qty_fieldname,
						label: __("Total Stock Qty"),
					},
				});
				const sales_reserved_column = stock_columns.findIndex(column => column.df.fieldname === "reserved_qty");
				if (sales_reserved_column !== -1) {
					stock_columns.splice(sales_reserved_column + 1, 0, {
						type: "Field",
						df: {
							...quantity_field,
							fieldname: projected_available_qty_fieldname,
							label: __("Projected Available Qty"),
						},
					});
				}
			}
			this.columns = [
				{type: "Subject", df: frappe.meta.get_docfield("Bin", "item_code")},
				{type: "Tag"},
				...stock_columns,
				...extra,
			];
		};
		install_stock_location_display(listview);
		install_inventory_count(listview);
		install_read_only_inventory_details(listview);
		install_inventory_list_settings(listview);
		update_in_transit_sort_label(listview.sort_selector);
		listview.setup_columns();
		listview.render_header(true);
	}

	function readable_inventory_field(fieldname) {
		const field = frappe.meta.get_docfield("Bin", fieldname);
		if (field && frappe.perm.has_perm("Bin", field.permlevel || 0, "read")) return field;
	}

	function label_inventory_field(field) {
		if (field?.fieldname === in_transit_qty_fieldname) {
			return {...field, label: __("In-transit Qty")};
		}
		return field;
	}

	function install_in_transit_filter_label() {
		const filter = frappe.ui?.Filter?.prototype;
		if (!filter?.make_select || filter._inventory_in_transit_label) return;
		const make_select = filter.make_select;
		filter.make_select = function (...args) {
			const result = make_select.apply(this, args);
			if (this.filter_list?.doctype !== "Bin" || this.filter_list.view !== "List") return result;

			const select = this.fieldselect;
			const option = select.options.find(field =>
				field.doctype === "Bin" && field.fieldname === in_transit_qty_fieldname);
			if (!option) return result;

			const fields = select.fields_by_name.Bin;
			const field = label_inventory_field(fields[in_transit_qty_fieldname]);
			fields[in_transit_qty_fieldname] = field;
			option.label = field.label;
			select.awesomplete.list = select.options;
			if (select.selected_doctype === "Bin" && select.selected_fieldname === in_transit_qty_fieldname) {
				select.set_value("Bin", in_transit_qty_fieldname);
			}
			return result;
		};
		filter._inventory_in_transit_label = true;
	}

	function update_in_transit_sort_label(sort_selector) {
		if (!sort_selector) return;
		const label = __("In-transit Qty");
		sort_selector.labels[in_transit_qty_fieldname] = label;
		sort_selector.wrapper.find(`.option[data-value="${in_transit_qty_fieldname}"]`).text(label);
		if (sort_selector.sort_by === in_transit_qty_fieldname) {
			sort_selector.wrapper.find(".dropdown-text").text(label);
		}
	}

	function install_stock_location_display(listview) {
		const get_call_args = listview.get_call_args.bind(listview);
		listview.get_call_args = function () {
			const call = get_call_args();
			if (call.method === "frappe.desk.reportview.get") {
				call.method = "custom_filters.custom_filters.warehouse.get_inventory_detail_rows";
				if (Array.isArray(call.args.fields) && frappe.boot?.aki_inventory?.values === false) {
					call.args.fields = call.args.fields.filter(field =>
						visible_field(String(field).replaceAll("`", "").split(".").pop()));
				}
				const fields = call.args.fields;
				if (Array.isArray(fields) && readable_inventory_field("actual_qty")
					&& readable_inventory_field(in_transit_qty_fieldname)) {
					const transit = frappe.model.get_full_column_name(in_transit_qty_fieldname, "Bin");
					if (!fields.includes(transit) && !fields.includes(in_transit_qty_fieldname)) {
						call.args.fields = [...fields, transit];
					}
				}
			}
			return call;
		};

		let show_warehouse_number = !company_value(listview);
		const render_header = listview.render_header.bind(listview);
		listview.render_header = function (...args) {
			show_warehouse_number = !company_value(this);
			render_header(...args);
			// The location is derived from the warehouse tree and has no Bin sort field.
			this.$result.find(`[data-sort-by="${stock_location_fieldname}"]`).removeAttr("data-sort-by title");
			this.$result.find(`[data-sort-by="${in_transit_qty_fieldname}"]`).attr("title", __(
				"Pending receipts from submitted purchase and subcontracting orders, including quantities awaiting supplier shipment."
			));
			this.$result.find(`[data-sort-by="${total_stock_qty_fieldname}"]`)
				.removeAttr("data-sort-by")
				.attr("title", __("Actual stock plus the quantity in transit."));
			this.$result.find(`[data-sort-by="${projected_available_qty_fieldname}"]`)
				.removeAttr("data-sort-by")
				.attr("title", __("Actual stock plus the quantity in transit minus the sales reserved quantity."));
		};

		const formatters = listview.settings.formatters;
		listview.settings = {
			...listview.settings,
			formatters: {
				...formatters,
				warehouse(value, df, row) {
					const group = row.inventory_warehouse_group;
					if (!group && row.inventory_stock_location) return empty_cell;
					const warehouse = group || value;
					let label = row.inventory_warehouse_label;
					if (show_warehouse_number && warehouse && label && label !== warehouse) {
						label = warehouse.startsWith(`${label} - `) ? warehouse : `${label} · ${warehouse}`;
					}
					if (group) {
						const text = frappe.utils.escape_html(label || group);
						return `<span class="ellipsis" title="${text}">${text}</span>`;
					}
					if (label) return warehouse_link(value, label);
					return formatters?.warehouse ? formatters.warehouse(value, df, row) : warehouse_link(value);
				},
				[stock_location_fieldname](value, df, row) {
					return value ? warehouse_link(row.warehouse, value) : empty_cell;
				},
				[total_stock_qty_fieldname](_value, df, row) {
					return format_stock_total(df, row);
				},
				[projected_available_qty_fieldname](_value, df, row) {
					return format_stock_total(df, row, Number(row.reserved_qty));
				},
			},
		};
	}

	function install_inventory_count(listview) {
		listview.get_count_str = async function () {
			const loaded = this.data.length;
			const unique = new Set(this.data.map(row => row.name)).size;
			const filters = this.get_filters_for_args();
			const limit = this.count_upper_bound;
			const distinct = Array.isArray(filters) && filters.some(filter => filter[0] !== "Bin");
			const total = await frappe.xcall(
				"custom_filters.custom_filters.warehouse.get_inventory_detail_count",
				{doctype: "Bin", filters, limit, distinct},
				limit ? "GET" : "POST",
				{cache: Boolean(limit)}
			);
			this.total_count = total;
			this.count_without_children = unique !== loaded ? unique : undefined;

			const number = value => format_number(value, null, 0);
			let count = "??";
			if (loaded > total) {
				count = number(loaded) + "+";
			} else if (limit && total === limit) {
				count = number(limit - 1) + "+";
			} else if (total != null) {
				count = number(total);
			}
			if (this.count_without_children) {
				return __("{0} of {1} ({2} rows with children)", [number(unique), count, number(loaded)]);
			}
			return __("{0} of {1}", [number(loaded), count]);
		};
	}

	function install_read_only_inventory_details(listview) {
		const get_subject_element = listview.get_subject_element.bind(listview);
		listview.get_subject_element = function (doc, title) {
			const subject = get_subject_element(doc, title);
			if (doc.inventory_read_only) {
				const link = subject.querySelector("a[data-name]");
				link.href = "#";
				link.removeAttribute("data-doctype");
				link.setAttribute("aria-haspopup", "dialog");
				link.dataset.inventoryDetails = "";
			}
			return subject;
		};

		// Delegate inside the row so the standard List View click handler keeps ordinary form links.
		listview.$result.on("click", ".list-row > .level-left, .list-row > .level-right", event => {
			const link = event.currentTarget.closest(".list-row").querySelector("a[data-inventory-details]");
			if (!link) return;
			const control = event.target.closest("a, button, input, .select-like, .filterable, [data-toggle]");
			if (control ? control !== link : event.ctrlKey || event.metaKey) return;

			event.preventDefault();
			event.stopPropagation();
			const row = listview.data.find(row => row.name === link.dataset.name);
			if (row) show_inventory_details(row);
		});
	}

	function show_inventory_details(row) {
		const escape = frappe.utils.escape_html;
		const fields = [
			[__("Item Code"), row.item_code],
			[__("Company"), row.company],
			[__("Warehouse"), row.inventory_warehouse_label || row.warehouse],
			[__("Stock Location"), row.inventory_stock_location],
			[__("Stock UOM"), row.stock_uom],
		];
		for (const fieldname of ["actual_qty", "reserved_qty", in_transit_qty_fieldname]) {
			const field = readable_inventory_field(fieldname);
			if (field && row[fieldname] != null) {
				fields.push([__(label_inventory_field(field).label), frappe.format(row[fieldname], field, {}, row)]);
			}
		}
		const rows = fields
			.filter(([, value]) => value != null && value !== "")
			.map(([label, value]) => `<dt class="col-6 text-muted">${escape(label)}</dt><dd class="col-6">${escape(String(value))}</dd>`)
			.join("");
		frappe.msgprint({title: __("Inventory Details"), message: `<dl class="row mb-0">${rows}</dl>`});
	}

	function format_stock_total(df, row, sales_reserved_qty = 0) {
		const qty = Number(row.actual_qty) + Number(row[in_transit_qty_fieldname]) - sales_reserved_qty;
		if (!Number.isFinite(qty)) return empty_cell;

		// Preserve the configured precision for fractions written in scientific notation.
		return frappe.format(qty, df, {always_show_decimals: !Number.isInteger(qty)}, row);
	}

	function warehouse_link(warehouse, label = warehouse) {
		if (!warehouse) return empty_cell;
		const escape = frappe.utils.escape_html;
		const text = escape(label);
		return `<a class="filterable ellipsis" title="${text}" data-filter="${escape(`warehouse,=,${warehouse}`)}">${text}</a>`;
	}

	function install_inventory_list_settings(listview) {
		const show_list_settings = listview.show_list_settings?.bind(listview);
		if (!show_list_settings) return;

		listview.show_list_settings = function () {
			return frappe.model.with_doctype("Bin", () => {
				const without_company = field => field.fieldname !== "company" && visible_field(field.fieldname);
				const get_meta = frappe.get_meta;
				const settings = this.list_view_settings;
				const fields = (JSON.parse(settings?.fields || "null") || [])
					.filter(without_company).map(label_inventory_field);
				const list_meta = {...this.meta, fields: this.meta.fields.filter(without_company).map(label_inventory_field)};

				// The native dialog reads the shared metadata when it is constructed.
				frappe.get_meta = function (doctype, ...args) {
					return doctype === "Bin" ? list_meta : get_meta.call(this, doctype, ...args);
				};
				this.list_view_settings = {...settings, fields: fields.length ? JSON.stringify(fields) : null};
				try {
					show_list_settings();
				} finally {
					this.list_view_settings = settings;
					frappe.get_meta = get_meta;
				}
			});
		};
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
				get_query: () => {
					const company = company_value(listview);
					return {
						query: "custom_filters.custom_filters.warehouse.search_inventory_warehouses",
						filters: company ? {company} : {},
					};
				},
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
