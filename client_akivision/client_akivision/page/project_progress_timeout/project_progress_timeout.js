frappe.pages["project-progress-timeout"].on_page_load = function (wrapper) {
	new ProjectProgressTimeoutPage(wrapper);
};

class ProjectProgressTimeoutPage {
	constructor(wrapper) {
		this.page = frappe.ui.make_app_page({ parent: wrapper, title: __("项目节点超时表"), single_column: true });
		this.company = this.page.add_field({ fieldtype: "Link", fieldname: "company", label: __("公司"), options: "Company", default: frappe.defaults.get_user_default("Company"), change: () => this.reset() });
		this.from_date = this.page.add_field({ fieldtype: "Date", fieldname: "from_date", label: __("开始日期"), default: frappe.datetime.year_start(), change: () => this.reset() });
		this.to_date = this.page.add_field({ fieldtype: "Date", fieldname: "to_date", label: __("截止日期"), default: frappe.datetime.get_today(), change: () => this.reset() });
		this.page.set_primary_action(__("刷新"), () => this.pager.load(), "refresh");
		this.page.set_secondary_action(__("导出 Excel"), () => this.export_data(), "download");
		this.$body = $("<div class='project-timeout-page'></div>").appendTo(this.page.main);
		this.render();
		this.pager = new client_akivision.PagePager(this.$body.find(".pt-list"), {
			fetch: async (page, size) => {
				const filters = { ...this.filters(), project_timeout_page: page, project_timeout_page_length: size };
				const { message } = await frappe.call({
					method: "client_akivision.client_akivision.api.operations_kpi.get_project_progress_timeout_data",
					args: { filters },
				});
				return message;
			},
			render: ({ rows }) => this.render_rows(rows),
			clear: () => this.$body.find(".pt-rows").empty(),
		});
		this.pager.load();
	}

	filters() { return { company: this.company.get_value(), from_date: this.from_date.get_value(), to_date: this.to_date.get_value() }; }
	reset() { this.pager?.reset(); }

	render() {
		this.$body.html(`<style>${this.styles()}</style><div class='pt-filter-hint'>${__("仅显示已完成且实际完成日期晚于计划完成日期的项目节点")}</div><div class='pt-list'><div class='aki-page-results'><div class='pt-head'><div>${__("项目编号")}</div><div>${__("项目名称")}</div><div>${__("节点名称")}</div><div>${__("计划完成日期")}</div><div>${__("实际完成时间")}</div><div>${__("备注")}</div></div><div class='pt-rows'></div></div></div>`);
	}

	render_rows(rows) {
		const $rows = this.$body.find(".pt-rows").empty();
		if (!rows.length) { $rows.html(`<div class='pt-state'>${__("当前筛选范围内暂无超时节点")}</div>`); return; }
		rows.forEach((row) => { const $item = $("<div class='pt-row'></div>"); const $link = $("<a class='pt-link'></a>").text(row.project || "-").on("click", () => frappe.set_route("Form", "Project", row.project)); $item.append($("<div></div>").append($link)); [row.project_name, row.step_name, this.format_date(row.expected_end_date), this.format_datetime(row.actual_completed_on), row.remarks || "-"].forEach((value) => $item.append($("<div class='ellipsis'></div>").text(value || "-"))); $rows.append($item); });
	}

	format_date(value) { return value ? frappe.datetime.str_to_user(String(value).slice(0, 10)) : "-"; }
	format_datetime(value) { return value ? frappe.datetime.str_to_user(String(value).split(".")[0]) : "-"; }
	export_data() { open_url_post(frappe.request.url, { cmd: "client_akivision.client_akivision.api.operations_kpi_export.export_project_progress_timeouts", filters: this.filters() }); }
	styles() { return `.project-timeout-page{padding:18px 24px}.pt-filter-hint{margin:0 0 12px;color:var(--text-muted);font-size:12px}.pt-list{border:1px solid var(--border-color);background:var(--card-bg)}.pt-head,.pt-row{display:grid;grid-template-columns:1fr 1.4fr 1.4fr 1fr 1.4fr 2fr;gap:0}.pt-head{background:var(--control-bg);color:var(--text-muted);font-weight:600}.pt-head>div,.pt-row>div{padding:11px 14px;border-bottom:1px solid var(--border-color);min-width:0}.pt-row:hover>div{background:var(--highlight-color)}.pt-link{color:var(--text-color);font-weight:500}.pt-link:hover{color:var(--blue-500);text-decoration:underline}.pt-state{padding:72px 20px;text-align:center;color:var(--text-muted)}@media(max-width:900px){.pt-head,.pt-row{min-width:980px}}`; }
}
