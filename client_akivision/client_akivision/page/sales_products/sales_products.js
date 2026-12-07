frappe.pages["sales-products"].on_page_load = function (wrapper) {
	const item_group = "成品";
	const product_filters = [
		["Item", "item_group", "=", item_group],
		["Item", "is_sales_item", "=", 1],
		["Item", "disabled", "=", 0],
	];

	class SalesProductListView extends frappe.views.ListView {
		get_filters_for_args() {
			return [...super.get_filters_for_args(), ...product_filters];
		}

		setup_columns() {
			super.setup_columns();
			const is_code_column = ({ df }) => ["name", "item_code"].includes(df?.fieldname);
			const code_columns = this.columns.filter(is_code_column);
			// Item uses its code as the document name. Preserve the subject link if it shows the code.
			const code_column = code_columns.find(column => column.type === "Subject")
				?? code_columns.find(column => column.df.fieldname === "item_code")
				?? code_columns[0];
			if (!code_column) return;
			code_column.df = { ...code_column.df, label: __("Item Code") };
			// Saved column settings can contain the same column object more than once.
			const code_index = this.columns.indexOf(code_column);
			this.columns = this.columns.filter((column, index) => index === code_index || !is_code_column(column));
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

		get_actions_menu_items() {
			const actions = super.get_actions_menu_items();
			if (this._item_information_export_installed) return actions;
			const export_label = __("Export", null, "Button in list view actions menu");
			const export_action = actions.find(item => item.standard && item.label === export_label);
			if (export_action) {
				export_action.action = () => export_products(this.get_checked_items(true));
			}
			return actions;
		}
	}

	function export_products(names) {
		frappe.require("data_import_tools.bundle.js", () => {
			class ProductTableExporter extends frappe.data_import.DataExporter {
				async update_record_count_message() {
					const mode = this.dialog?.get_value("export_records");
					if (!mode) return;
					const request = (this.count_request || 0) + 1;
					this.count_request = request;
					const filters = mode === "by_filter" ? this.get_filters() : [];
					const limit = mode === "5_records" ? 5 : undefined;
					const count = mode === "blank_template" ? 0 : await frappe.db.count("Item", {
						filters: [...product_filters, ...filters],
						limit,
					});
					if (request !== this.count_request || count == null) return;
					let message = __("No records will be exported");
					if (count === 1) message = __("1 record will be exported");
					if (count > 1) message = __("{0} records will be exported", [count]);
					this.dialog.set_df_property("export_records", "description", message);
					this.update_primary_action(count);
				}

				export_records(values) {
					const fields = this.dialog.fields.filter(df => df.fieldtype === "MultiCheck");
					open_url_post("/api/method/client_akivision.utils.access_policy_output.download_product_table_template", {
						file_type: values.file_type,
						export_records: values.export_records,
						export_fields: Object.fromEntries(fields.map(df => [df.fieldname, values[df.fieldname]])),
						export_filters: values.export_records === "by_filter" ? this.get_filters() : [],
					});
				}
			}

			const exporter = new ProductTableExporter("Item", "Insert New Records");
			exporter.dialog.set_value("export_records", "by_filter");
			exporter.filter_group.add_filters_to_filter_group([["Item", "name", "in", names, false]]);
		});
	}

	frappe.ui.make_app_page({ parent: wrapper, single_column: true, disable_sidebar_toggle: true });
	const listview = new SalesProductListView({ doctype: "Item", parent: wrapper, _sales_product_view: true });
	wrapper.addEventListener("click", (event) => {
		const row = event.target.closest(".list-row");
		if (!row || event.target.closest("input, button, .filterable, .list-row-like") || event.ctrlKey || event.metaKey || event.shiftKey) return;
		const link = row.querySelector(".list-subject a");
		if (!link || (event.target.closest("a") && event.target.closest("a") !== link)) return;
		event.preventDefault();
		event.stopPropagation();
		window.client_akivision_show_sales_product?.(decodeURIComponent(link.pathname.split("/").pop()));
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
