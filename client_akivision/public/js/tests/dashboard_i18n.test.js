const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../desk_amount_format.js"), "utf8");

function widget(lang, type = "Count", field) {
	const factory = {number_card: class {}, chart: class {
		async fetch() { return this.response; }
	}};
	const elements = [];
	const translate = (key, args, context) => {
		if (key === "Produced Quantity" && lang === "zh") return "生产的产品数量";
		if (key === "Received" && lang === "zh" && context === "Material Request") return "已收货";
		if (context === "Dashboard period" && lang === "zh") return args[1] + "年第" + args[0] + "季度";
		return args ? key.replace(/\{(\d+)\}/g, (_, i) => args[i]) : (key === "Long full title" ? "完整标题".repeat(15) : key);
	};
	let loaded;
	vm.runInNewContext(script, {
		frappe: {widget: {widget_factory: factory}, Chart: class {}, utils: {}, boot: {lang},
			model: {async with_doctype(dt) { loaded = dt; }},
			meta: {get_docfield(dt, fn) { assert.equal(loaded, dt); assert.equal(fn, "category"); return field; }},
			ellipsis: (s, n) => s.length > n ? s.slice(0, n - 3) + "..." : s},
		__: translate, $: (_, attrs) => ({appendTo: () => elements.push(attrs)}),
	});
	const chart = new factory.chart();
	chart.chart_doc = {timeseries: 1, time_interval: "Monthly", chart_type: type};
	chart.widget = {width: () => 300};
	chart.title_field = {empty() { return this; }, attr(_, title) { this.tooltip = title; }};
	return {chart, elements};
}

test("initial and refreshed time series localize only canonical periods and keep shared input intact", async () => {
	const datasets = [{values: [2, 5]}];
	const monthly = {labels: ["Dec 2025", "Jan 2026"], datasets};
	const quarterly = {labels: ["Quarter 4 2025", "Quarter 1 2026"], datasets};
	for (const lang of ["zh", "en"]) {
		const {chart} = widget(lang);
		chart.response = monthly;
		let result = await chart.fetch();
		assert.deepEqual(Array.from(result.labels), lang === "zh" ? ["2025年12月", "2026年1月"] : monthly.labels);
		assert.equal(result.datasets, datasets);
		chart.response = quarterly;
		result = await chart.fetch({}, true, {time_interval: "Quarterly"});
		assert.deepEqual(Array.from(result.labels), lang === "zh" ? ["2025年第4季度", "2026年第1季度"] : quarterly.labels);
		assert.equal(result.datasets, datasets);
	}
	assert.equal(monthly.labels[0], "Dec 2025");
	assert.equal(quarterly.labels[0], "Quarter 4 2025");
});

test("customer names, report data and empty responses pass through", async () => {
	for (const type of ["Group By", "Report", "Custom"]) {
		const {chart} = widget("zh", type);
		chart.response = {labels: ["Dec 2026", "May"]};
		assert.equal((await chart.fetch()).labels, chart.response.labels);
	}
	const {chart} = widget("zh");
	chart.response = {};
	assert.equal(await chart.fetch(), chart.response);
});

test("only Select options are localized on first load and refresh", async () => {
	for (const lang of ["zh", "en"]) {
		for (const fieldtype of ["Select", "Link", "Data"]) {
			const {chart} = widget(lang, "Group By", {fieldtype, options: "Open\r\nReceived"});
			Object.assign(chart.chart_doc, {document_type: "Material Request", group_by_based_on: "category"});
			const labels = Object.freeze(["Received", "Legacy status", null]);
			const datasets = [{values: [3, 1, 0]}];
			chart.response = Object.freeze({labels, datasets});
			for (const refresh of [false, true]) {
				const display = await chart.fetch({}, refresh);
				const first = lang === "zh" && fieldtype === "Select" ? "已收货" : "Received";
				assert.deepEqual(Array.from(display.labels), [first, "Legacy status", null]);
				assert.equal(display.datasets, datasets);
				assert.equal(chart.response.labels[0], "Received");
			}
		}
	}
});

test("the tooltip uses the full translated title when the chart is narrow", () => {
	const {chart, elements} = widget("zh");
	chart.label = "Long full title";
	chart.set_chart_title();
	assert.equal(chart.title_field.tooltip, "完整标题".repeat(15));
	assert.equal(elements[0].title, chart.title_field.tooltip);
	assert.equal(elements[0].text, chart.title_field.tooltip.slice(0, 37) + "...");
	chart.set_chart_title("Delivery Note Trends");
	assert.equal(elements[1].title, "Delivery Note Trends");
});

test("localizes the native metric name in the tooltip and leaves category names untouched", async () => {
	const {chart} = widget("zh", "Group By");
	chart.chart_doc.name = "Produced Quantity";
	const values = [2, 5];
	chart.response = {labels: ["May", "Dec 2026"], datasets: [{name: "Produced Quantity", values}]};
	const result = await chart.fetch();
	assert.equal(result.labels, chart.response.labels);
	assert.equal(result.datasets[0].name, "生产的产品数量");
	assert.equal(result.datasets[0].values, values);
	assert.equal(chart.response.datasets[0].name, "Produced Quantity");
});

function salesWidgets({
	getScope = () => undefined, xcall, workspace = "Selling", withTrend = true, Dialog, createElement,
	floatPrecision = 3, numberFormat = "#,###.##",
}) {
	const factory = {number_card: class {}, chart: class {}, custom_block: class {}};
	const publisher = {data: () => withTrend ? getScope() : undefined};
	const data = new Map();
	const events = [];
	const page = {
		data(key, value) {
			if (value !== undefined) data.set(key, value);
			return data.get(key) ?? (key === "aki-sales-scope" ? getScope() : undefined);
		},
		find(selector) {
			return {
				length: withTrend && selector.includes(".aki-sales-trend-scope") ? 1 : 0,
				first: () => publisher,
				trigger: event => events.push(event),
			};
		},
	};
	vm.runInNewContext(script, {
		frappe: {
			widget: {widget_factory: factory}, Chart: class {}, utils: {}, workspace: {_page: {name: workspace}},
			get_route: () => ["Workspaces", workspace],
			boot: {sysdefaults: {float_precision: floatPrecision}},
			defaults: {get_user_default: () => "QA Company", get_default: () => null},
			ui: {Dialog}, xcall, format: String,
		},
		cint: value => Number(value) || 0,
		get_number_format: () => numberFormat,
		get_number_format_info: format => ({decimal_str: format.includes(".") ? "." : ""}),
		format_number: (value, _format, precision) => value.toFixed(precision),
		__: (key, args) => args ? key.replace(/\{(\d+)\}/g, (_, index) => args[index]) : key,
		$: createElement ?? (() => ({
			appendTo() { return this; },
			on(_, handler) { this.click = handler; return this; },
			toggle(visible) { this.visible = visible; return this; },
		})),
	});
	const element = {0: {isConnected: true}, closest: () => page};
	Object.assign(element, {addClass: () => element, off: () => element, on: () => element});
	return {factory, element, events};
}

function createRankingElement(tag, attrs = {}) {
	return {
		tag, attrs, children: [],
		empty() { this.children.length = 0; },
		appendTo(parent) { parent.children.push(this); return this; },
		text(value) { this.attrs.text = value; return this; },
		prop(name, value) { this.attrs[name] = value; return this; },
		off() { return this; },
		on(event, handler) { if (event === "click") this.click = handler; return this; },
	};
}

test("sales details display company archive rows as text and preserve the archive warning", async () => {
	let panel;
	class Dialog {
		constructor() {
			panel = createRankingElement("<div>");
			this.fields_dict = {details: {$wrapper: panel}};
		}
		get_value() { return "all"; }
		show() {}
	}
	const formal = {source: "formal", number: "SO-1", name: "SO-1"};
	let response = {doctype: "Sales Order", page_size: 30, total: 3, rows: [
		{source: "archive", number: "HIST-1", row: 2, task: null},
		{source: "archive", number: "HIST-2", row: 3, task: "Sales Archive"},
		formal,
	]};
	const {factory} = salesWidgets({Dialog, createElement: createRankingElement, xcall: async () => response});
	const card = new factory.number_card();
	card.card_doc = {name: "Sales Orders Count"};
	card.sales_summary = {};
	card.sales_detail_scope = {company: "Company", fiscal_year: "2026"};
	const displayedRows = () => panel.children[1].children[0].children[1].children;

	card.set_route();
	await Promise.resolve();
	const [companyRow, taskRow, submittedRow] = displayedRows();
	assert.equal(companyRow.children[1].attrs.text, "HIST-1");
	assert.equal(companyRow.children[1].children.length, 0);
	assert.equal(taskRow.children[1].children[0].tag, "<a>");
	assert.equal(submittedRow.children[1].children[0].tag, "<a>");

	response = {...response, rows: [formal], total: 1, history_unavailable: true};
	card.set_route();
	await Promise.resolve();
	assert.equal(displayedRows().length, 1);
	assert.match(panel.children[0].attrs.text, /Sales archive could not be read/);
});

test("sales columns show quantities above internal models and distinguish duplicate labels", () => {
	const {factory} = salesWidgets({createElement: createRankingElement});
	const rank = new factory.custom_block();
	rank.body = createRankingElement("<div>");
	rank.render_ranking({rows: [
		{item_code: "SKU-A", item_name: "Product A", internal_model: " MD-512 ", quantity: 12, uom: "Pcs"},
		{item_code: "SKU-B", item_name: "Product B", internal_model: "MD-512", quantity: 6, uom: "Pcs"},
		{item_code: "SKU-C", item_name: "Product C", internal_model: null, quantity: 3, uom: "Box"},
	]});
	const chart = rank.body.children[0];
	assert.equal(chart.attrs.style, "--aki-sales-ranking-columns: 3");
	const rows = chart.children;
	assert.deepEqual(rows.map(row => row.children[0].children.map(element => element.attrs.text)),
		[["MD-512", "SKU-A"], ["MD-512", "SKU-B"], ["Item Code SKU-C"]]);
	assert.deepEqual(rows.map(row => row.attrs.style),
		["--aki-sales-ranking-share: 1", "--aki-sales-ranking-share: 0.5", "--aki-sales-ranking-share: 0.25"]);
	const tracks = rows.map(row => row.children[1]);
	assert.deepEqual(tracks.map(track => track.children[0].attrs.text), ["12 Pcs", "6 Pcs", "3 Box"]);
	assert.ok(tracks.every(track => track.children[1].attrs["aria-hidden"] === "true"));
});

test("the ranking preserves small positive quantities or identifies the display threshold", () => {
	const cases = [
		{quantity: 9e-7, floatPrecision: 9, label: "0.000000900 Kg"},
		{quantity: 1e-9, floatPrecision: 9, label: "0.000000001 Kg"},
		{quantity: 0.0004, label: "Less than 0.001 Kg"},
		{quantity: 0.4, numberFormat: "#,###", label: "Less than 1 Kg"},
	];
	for (const {quantity, floatPrecision, numberFormat, label} of cases) {
		const {factory} = salesWidgets({createElement: createRankingElement, floatPrecision, numberFormat});
		const rank = new factory.custom_block();
		rank.body = createRankingElement("<div>");
		rank.render_ranking({rows: [{item_code: "SKU", quantity, uom: "Kg"}]});
		const [chart] = rank.body.children;
		const [column] = chart.children;
		const [, track] = column.children;
		assert.equal(track.children[0].attrs.text, label);
		assert.equal(column.attrs.style, "--aki-sales-ranking-share: 1");
	}
});

test("the ranking reviews show source cells as text and page within the displayed scope", async () => {
	const calls = [];
	const scope = {company: "QA Company", fiscal_year: "2026", include_closed_orders: 1};
	const source = "<img src=x onerror=alert(1)>";
	const reviewReasons = {quantity_conflict: 1, ambiguous_product: 30};
	const reasonsText = "Archived rows disagree on quantity (1) · Several finished goods match (30)";
	let dialog;
	class Dialog {
		constructor(options) {
			dialog = this;
			this.options = options;
			this.panel = createRankingElement("<div>");
			this.fields_dict = {details: {$wrapper: this.panel}};
		}
		show() {}
		hide() { this.options.onhide(); }
	}
	const {factory} = salesWidgets({
		Dialog, createElement: createRankingElement,
		xcall: async (method, {filters, start}, type) => {
			calls.push(start);
			assert.match(method, /get_sales_product_ranking_reviews$/);
			assert.equal(type, "GET");
			assert.deepEqual(filters, scope);
			const rows = Array.from({length: start === 0 ? 30 : 1}, (_, i) => ({
				row: start + i + 2, product_code: source, quantity: "1", uom: "Pcs", reason: "ambiguous_product",
			}));
			if (start === 0) Object.assign(rows[0], {source_rows: [2, 34], quantity: "4 / 9", reason: "quantity_conflict"});
			return {total: 31, page_size: 30, reasons: reviewReasons, rows};
		},
	});
	const rank = new factory.custom_block();
	rank.body = createRankingElement("<div>");
	rank.render_ranking({
		rows: [], history_incomplete: true, history_included_count: 0, history_review_count: 31,
		history_review_reasons: reviewReasons,
	}, scope);
	const button = rank.body.children[1].children[1];
	assert.equal(button.attrs.text, "31 archived order lines to review");
	assert.equal(button.attrs.title, reasonsText);
	button.click();
	await new Promise(resolve => setImmediate(resolve));
	const [status, reasons, grid, pager] = dialog.panel.children;
	const [previous, next] = pager.children;
	assert.equal(status.attrs.text, "Rows 1–30 of 31");
	assert.equal(reasons.attrs.text, reasonsText);
	assert.equal(previous.attrs.disabled, true);
	assert.equal(next.attrs.disabled, false);
	const rows = grid.children[0].children[1].children;
	assert.deepEqual(rows[0].children.map(cell => cell.attrs.text),
		["2 / 34", source, "4 / 9", "Pcs", "Archived rows disagree on quantity"]);
	assert.deepEqual(rows[1].children.map(cell => cell.attrs.text), ["3", source, "1", "Pcs", "Several finished goods match"]);
	next.click();
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(status.attrs.text, "Rows 31–31 of 31");
	assert.equal(next.attrs.disabled, true);
	assert.deepEqual(calls, [0, 30]);
});

test("the Selling total uses the chosen fiscal year and the detail uses the same scope", async () => {
	for (const workspace of ["Selling", "Other Workspace"]) {
		const scope = {company: "QA Company", fiscal_year: "2025-26", include_closed_orders: 1};
		const {factory, element} = salesWidgets({
			getScope: () => scope, workspace,
			xcall: async (_method, args) => ({
				value: 12, filters: [], sales_summary: {
					company: args.company, fiscal_year: args.fiscal_year, amounts: [{currency: "CNY", value: 12}],
				},
			}),
		});
		const card = new factory.number_card();
		card.options = {for_workspace: true};
		card.card_doc = {
			type: "Document Type", name: "Total Sales Amount", document_type: "Sales Order",
			method: "client_akivision.utils.order_dashboard_metrics.get_order_card",
		};
		card.widget = element;
		await card.get_data();
		assert.equal(card.sales_detail_scope.company, scope.company);
		assert.equal(card.sales_detail_scope.include_closed_orders, 1);
		assert.equal(card.sales_detail_scope.fiscal_year, workspace === "Selling" ? "2025-26" : "");
		assert.equal(card.sales_detail_scope.all_years, workspace === "Selling" ? 0 : 1);
	}
});

test("the ranking ignores results from a previous year after the filter changes", async () => {
	let year = "2025";
	const requests = [];
	const {factory, element} = salesWidgets({
		getScope: () => ({fiscal_year: year, company: "QA Company"}),
		xcall: (_method, {filters}) => new Promise(resolve => requests.push({year: filters.fiscal_year, resolve})),
	});
	const rank = new factory.custom_block();
	rank.widget = element;
	rank.subtitle_field = {text() {}};
	rank.body = {empty() { return this; }, attr() { return this; }, removeAttr() {}};
	const rendered = [];
	rank.render_ranking = result => rendered.push(result);
	const old = rank.load_ranking();
	year = "2026";
	const current = rank.load_ranking();
	assert.deepEqual(requests.map(request => request.year), ["2025", "2026"]);
	requests[1].resolve("2026");
	requests[0].resolve("2025");
	await Promise.all([old, current]);
	assert.deepEqual(rendered, ["2026"]);
});

test("the ranking filter supplies company and fiscal year to the order count when the amount chart is hidden", async () => {
	let dialog;
	class Dialog {
		constructor(options) { this.options = options; dialog = this; }
		show() {}
		hide() { this.closed = true; }
		set_values(values) { this.values = values; }
	}
	const requests = [];
	const {factory, element, events} = salesWidgets({
		withTrend: false,
		Dialog,
		xcall: async (_method, args) => {
			requests.push({...(args.filters ?? args)});
			return {value: null, filters: [], rows: []};
		},
	});
	const rank = new factory.custom_block();
	rank.widget = element;
	rank.subtitle_field = {text() {}};
	rank.body = {empty() { return this; }, attr() { return this; }, removeAttr() {}};
	rank.render_ranking = () => {};
	rank.update_ranking_filter_button();
	assert.equal(rank.ranking_filter_button.visible, true);
	rank.ranking_filter_button.click();
	assert.equal(dialog.values.company, "QA Company");
	dialog.options.primary_action({company: "Other Company", fiscal_year: "2025", include_closed_orders: 1});
	assert.ok(dialog.closed);
	assert.deepEqual(events, ["akiSalesScopeChange"]);
	await rank.load_ranking();

	const card = new factory.number_card();
	card.widget = element;
	card.options = {for_workspace: true};
	card.card_doc = {
		type: "Document Type", name: "Sales Orders Count", document_type: "Sales Order",
		method: "client_akivision.utils.order_dashboard_metrics.get_order_card",
	};
	await card.get_data();

	const scope = {company: "Other Company", fiscal_year: "2025", all_years: 0, include_closed_orders: 1};
	assert.deepEqual(requests, [scope, {name: "Sales Orders Count", ...scope}]);
});
