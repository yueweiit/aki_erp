(function () {
	function download_item_information(listview) {
		const names = listview.get_checked_items(true);
		if (!names.length) return frappe.msgprint(__("请先选择需要导出的物料。"));
		open_url_post("/api/method/client_akivision.utils.item_information_export.download_item_information", {
			item_codes: JSON.stringify(names),
			product_table: listview._sales_product_view ? 1 : 0,
			...(listview.product_scope ? {product_scope: listview.product_scope} : {}),
		});
	}

	// Use the site export workspace when installed. The dedicated material button keeps its workbook.
	const prototype = frappe.views.ListView.prototype;
	if (!prototype._item_information_export_installed) {
		const original_actions = prototype.get_actions_menu_items;
		prototype.get_actions_menu_items = function () {
			const actions = original_actions.call(this);
			if (this.doctype !== "Item") return actions;
			const export_label = __("Export", null, "Button in list view actions menu");
			return actions.map((item) => item.label === export_label
				? { ...item, action: () => window.client_akivision?.open_list_export
					? window.client_akivision.open_list_export(this) : download_item_information(this) }
				: item);
		};
		prototype._item_information_export_installed = true;
	}
	const filter_fieldname = "item_group";
	const filter_wrapper_class = "custom-filters-item-group";
	let current_settings = wrap_item_list_settings(frappe.listview_settings["Item"] || {});

	Object.defineProperty(frappe.listview_settings, "Item", {
		configurable: true,
		get() {
			return current_settings;
		},
		set(settings) {
			current_settings = wrap_item_list_settings(settings || {});
		},
	});

	function wrap_item_list_settings(settings) {
		if (settings.__custom_filters_item_group_scope) {
			return settings;
		}

		const original_onload = settings.onload;
		settings.add_fields = [
			...new Set([...(settings.add_fields || []), ...master_fields()]),
		];
		settings.onload = function (listview) {
			if (original_onload) {
				original_onload(listview);
			}

			install_item_list_columns(listview);
			if (frappe.model.can_export("Item") && !listview._item_information_export_button) {
				listview._item_information_export_button = true;
				listview.page.add_inner_button(__("导出物料信息"), () => download_item_information(listview));
			}
			replace_item_group_filter(listview);
		};
		settings.__custom_filters_item_group_scope = true;

		return settings;
	}

	function master_fields() {
		return ["item_group", "stock_uom", "custom_version", "custom_product_category"]
			.filter(name => frappe.meta.get_docfield("Item", name));
	}

	function is_inventory_field(name) {
		return name?.startsWith("custom_live_stock_") || [
			"warehouse_stock_summary", "warehouse_safety_stock_summary",
			"total_projected_qty", "safety_stock",
		].includes(name);
	}

	function install_item_list_columns(listview) {
		listview.$result.css("overflow-x", "auto");
		if (!listview._custom_filters_setup_columns) {
			listview._custom_filters_setup_columns = listview.setup_columns.bind(listview);
			listview.setup_columns = function () {
				this._custom_filters_setup_columns();
				show_master_columns(this);
			};
		}
		show_master_columns(listview);
		listview.render_header(true);
		const inventory = frappe.boot?.aki_inventory;
		if ((inventory ? inventory.report : frappe.model.can_read("Bin")) && !listview._item_inventory_button) {
			listview._item_inventory_button = true;
			listview.page.add_inner_button(__("View Stock"), () => {
				const names = listview.get_checked_items(true);
				if (!names.length) return frappe.msgprint(__("Select at least one item to view stock."));
				if (inventory) return frappe.set_route("query-report", "Realtime Inventory", {item_code: names});
				frappe.set_route("List", "Bin", {
					item_code: names.length === 1 ? names[0] : ["in", names],
				});
			});
		}
	}

	function show_master_columns(listview) {
		if (listview.view !== "List" || !Array.isArray(listview.columns)) return;
		// Saved list-column choices may still include old snapshot/aggregate fields.
		// Keep those historical values in storage without presenting them as stock.
		listview.columns = listview.columns.filter(column => !is_inventory_field(column.df?.fieldname));
		for (const name of master_fields()) {
			const df = frappe.meta.get_docfield("Item", name);
			if (!listview.columns.some(column => column.df?.fieldname === name)
				&& frappe.perm.has_perm("Item", df.permlevel || 0, "read")) {
				listview.columns.push({type: "Field", df});
			}
		}
		listview.columns = listview.columns.map(column => {
			const labels = {item_name: __("Item Name"), name: __("Item Code")};
			return labels[column.df?.fieldname]
				? {...column, df: {...column.df, label: labels[column.df.fieldname]}}
				: column;
		});
	}

	function replace_item_group_filter(listview, attempts = 0) {
		if (listview.page.wrapper.find(`.${filter_wrapper_class}`).length) {
			return;
		}

		const native_control = listview.page.fields_dict[filter_fieldname];
		if (!native_control) {
			if (attempts < 10) {
				setTimeout(() => replace_item_group_filter(listview, attempts + 1), 100);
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
				label: __("物料组"),
				options: "Item Group",
				placeholder: __("物料组"),
				onchange() {
					apply_item_group_scope_filter(listview, this.get_value());
				},
			},
			render_input: true,
		});

		control.refresh();
		style_as_standard_filter($replacement, control);
	}

	function style_as_standard_filter($replacement, control) {
		$replacement
			.attr("data-fieldtype", "Link")
			.attr("data-fieldname", filter_fieldname)
			.attr("data-original-title", __("物料组"));

		control.$wrapper.find(".link-field").appendTo($replacement);
		$replacement.find(".form-control").addClass("input-xs");
		$replacement.append(`<span class="tooltip-content">${filter_fieldname}</span>`);
	}

	function apply_item_group_scope_filter(listview, item_group) {
		listview.filter_area.remove(filter_fieldname).then(() => {
			if (!item_group) {
				listview.refresh();
				return;
			}

			frappe.call({
				method: "custom_filters.custom_filters.item_group.get_leaf_item_groups",
				args: {
					item_group: item_group,
				},
				callback(r) {
					const leaf_groups = r.message || [];

					if (!leaf_groups.length) {
						listview.filter_area.add([["Item", filter_fieldname, "=", "__no_leaf_item_group__"]]);
						return;
					}

					listview.filter_area.add([["Item", filter_fieldname, "in", leaf_groups]]);
				},
			});
		});
	}
})();
