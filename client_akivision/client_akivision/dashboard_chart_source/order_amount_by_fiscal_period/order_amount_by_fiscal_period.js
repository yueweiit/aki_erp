frappe.provide("frappe.dashboards.chart_sources");

frappe.dashboards.chart_sources["Order Amount by Fiscal Period"] = {
	method: "client_akivision.utils.order_dashboard_metrics.get_order_trend",
	filters: [
		...erpnext.sales_trends_filters.filters
			.filter(({ fieldname }) => ["company", "fiscal_year", "period"].includes(fieldname))
			.map((filter) => (filter.fieldname === "fiscal_year" ? { ...filter, default: "" } : filter)),
		{
			fieldname: "include_closed_orders",
			label: __("Include Closed Orders"),
			fieldtype: "Check",
			default: 0,
		},
	],
};
