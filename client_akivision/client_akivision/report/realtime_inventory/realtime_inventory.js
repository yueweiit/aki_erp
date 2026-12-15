frappe.query_reports["Realtime Inventory"] = {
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
