frappe.query_reports["Realtime Inventory"] = {
	filters: [
		{ fieldname: "company", label: __("Company"), fieldtype: "Link", options: "Company",
			default: frappe.defaults.get_user_default("Company"), reqd: 1 },
		{ fieldname: "from_date", label: __("From Date"), fieldtype: "Date", default: frappe.datetime.system_datetime().slice(0, 10), reqd: 1 },
		{ fieldname: "to_date", label: __("To Date"), fieldtype: "Date", default: frappe.datetime.system_datetime().slice(0, 10), reqd: 1 },
		{ fieldname: "item_code", label: __("Item Code"), fieldtype: "MultiSelectList", options: "Item",
			get_data: txt => frappe.db.get_link_options("Item", txt, {is_stock_item: 1}) },
		{ fieldname: "item_group", label: __("Item Group"), fieldtype: "Link", options: "Item Group" },
		{ fieldname: "warehouse", label: __("Warehouse"), fieldtype: "Link", options: "Warehouse",
			get_query: () => {
				const filters = {company: frappe.query_report.get_filter_value("company")};
				if (frappe.boot?.aki_inventory?.company_warehouse_scope) {
					return {query: "custom_filters.custom_filters.warehouse.search_inventory_warehouses", filters};
				}
				return {filters};
			} },
		{ fieldname: "show_zero_finished_goods", label: __("Show Zero-stock Finished Goods"), fieldtype: "Check" },
	],
	formatter(value, row, column, data, format) {
		if (column.fieldname === "internal_model") {
			return frappe.utils.escape_html(String(value ?? ""));
		}
		if (column.fieldname === "valuation_rate") {
			if (value == null || value === "" || data?.is_total_row) return "";
			return format(value, row, {...column, fieldtype: "Currency"}, data);
		}
		// Keep the server's Link metadata for permission filtering.
		if (frappe.boot?.aki_inventory?.reader && column.fieldname === "item_code") {
			return frappe.utils.escape_html(String(value ?? ""));
		}
		return format(value, row, column, data);
	},
	onload(report) {
		if (!report.get_filter_value("company")) {
			report.set_filter_value("company", frappe.defaults.get_user_default("Company"));
		}
		const show_zero = report.get_filter("show_zero_finished_goods", false);
		if (show_zero) {
			show_zero.df.depends_on = "eval:doc.to_date === frappe.datetime.system_datetime().slice(0, 10)";
			report.refresh_filters_dependency();
		}
	},
};

if (frappe.boot?.aki_inventory?.sales_summary) {
	const report = frappe.query_reports["Realtime Inventory"];
	// Preserve the exact scope of old Bin / item links without offering item codes as a sales filter.
	const scope = report.filters.filter(df => ["item_code", "item_group", "warehouse"].includes(df.fieldname))
		// QueryReport only omits these filters from print and export captions with both flags.
		.map(({ fieldname, label }) => ({ fieldname, label, fieldtype: "Data", hidden: 1, hidden_due_to_dependency: true }));
	report.filters = [
		report.filters.find(df => df.fieldname === "company"),
		{ fieldname: "internal_model", label: __("Internal Model", null, "Sales inventory"), fieldtype: "Data" },
		...scope,
	];
	report.onload = view => {
		// The native PDF filename is built from get_filter_values, including hidden filters.
		// Use a print-only view so an asynchronous PDF cannot change the live query.
		if (view.pdf_report && !view.aki_sales_pdf) {
			const native = view.pdf_report;
			view.aki_sales_pdf = true;
			view.pdf_report = function (settings) {
				if (this.report_settings !== report) return native.call(this, settings);
				const printable = Object.create(this);
				printable.get_filter_values = () => {
					const filters = { ...this.get_filter_values() };
					for (const df of scope) delete filters[df.fieldname];
					return filters;
				};
				return native.call(printable, settings);
			};
		}
		const active = scope.filter(df => view.get_filter_value(df.fieldname));
		if (active.length) {
			const button = view.page.add_inner_button(__("Clear Source Filters"), async () => {
				view._no_refresh = true;
				try {
					await Promise.all(active.map(df => view.get_filter(df.fieldname).set_value("")));
				} finally {
					view._no_refresh = false;
				}
				button.remove();
				view.refresh(true);
			});
		}
	};
}
