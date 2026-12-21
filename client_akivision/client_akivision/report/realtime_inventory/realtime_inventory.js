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
			get_query: () => ({filters: {company: frappe.query_report.get_filter_value("company")}}) },
		{ fieldname: "show_zero_finished_goods", label: __("Show Zero-stock Finished Goods"), fieldtype: "Check" },
	],
	formatter(value, row, column, data, format) {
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
