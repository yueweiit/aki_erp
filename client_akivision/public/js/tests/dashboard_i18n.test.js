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
