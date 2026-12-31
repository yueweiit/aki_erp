const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(require.resolve(
	"../../../client_akivision/page/operations_kpi_dashboard/operations_kpi_dashboard.js"
), "utf8");
const protectedMethod = "client_akivision.client_akivision.api.operations_kpi_protected.get_dashboard_data";

function dashboard() {
	const calls = [];
	const frappe = {pages: {"operations-kpi-dashboard": {}}, call: options => calls.push(options)};
	const Dashboard = vm.runInNewContext(source + "\nOperationsKPIDashboard", {
		frappe, __: text => text, $: node => node,
		format_currency: (amount, currency = "DEFAULT") => currency + " " + amount,
	});
	const tabs = ["overview", "sales", "receivable", "operations", "cost", "high_tech"]
		.map(key => ({data: () => key}));
	const view = Object.assign(Object.create(Dashboard.prototype), {
		restricted: true, active_tab: "overview", request_sequence: 0, cost_request_sequence: 0,
		company: {get_value: () => view.selected}, selected: "A",
		from_date: {get_value: () => "2026-12-01"}, to_date: {get_value: () => "2026-12-22"},
		salesperson_limit: {get_value: () => "All", wrapper: {toggle: show => {view.showLimit = show;}}},
		$tabs: {find: () => ({each: callback => tabs.forEach((node, i) => callback(i, node))})},
		$body: {empty: () => {view.content = null;}},
		render(data) {this.content = data;},
		render_cost(data) {this.content = data;},
		render_error() {this.content = "error";},
		render_loading() {this.$body.empty();},
		update_cost_tabs() {},
	});
	return {view, calls, visible: () => tabs.filter(tab => !tab.hidden).map(tab => tab.data())};
}

test("dashboard charts keep their SVG mounted during quick navigation home", () => {
	const charts = [];
	const node = {0: {}, append() {}, appendTo() {return this;}, html() {return this;}};
	const frappe = {
		pages: {"operations-kpi-dashboard": {}}, utils: {escape_html: text => text},
		Chart: class {constructor(parent, options) {charts.push(options);}},
	};
	const Dashboard = vm.runInNewContext(source + "\nOperationsKPIDashboard", {
		frappe, __: text => text, $: () => node, format_number: value => value,
	});
	const view = Object.create(Dashboard.prototype);
	view.donut_chart(node, {title: "Count", labels: ["A"], values: [1], colors: ["#fff"]});
	view.chart(node, "Trend", [{label: "A"}], "label", [{values: [1]}], "line");
	assert.deepEqual(charts.map(chart => chart.type), ["donut", "line"]);
	assert.ok(charts.every(chart => chart.disableEntryAnimation));
});

test("protected KPI shows only granted sections and never links reports or exports", () => {
	const {view, visible} = dashboard();
	view.limit_sections({sales: {}, delivery: {}});
	assert.deepEqual(visible(), ["overview", "sales"]);
	assert.equal(view.showLimit, false);
	assert.equal(view.card("unauthorized", undefined), null);
	view.data = {drilldown_permissions: {sales_order_list: true}};
	assert.equal(view.can_open_report("Sales Order List"), false);
	view.export_excel(); // No open_url_post in this context. Even direct calls must not export.
	view.limit_sections({sales: {}, salesperson: [], receivable: {}, show_cost: true});
	assert.deepEqual(visible(), ["overview", "sales", "receivable", "cost"]);
	assert.equal(view.showLimit, true);
});

test("switching company discards late cost and overview responses, including same-company retries", () => {
	const {view, calls, visible} = dashboard();
	view.refresh();
	view.active_tab = "cost";
	view.refresh_cost();
	assert.equal(calls[1].args.section, "cost");
	view.selected = "B";
	view.active_tab = "overview";
	view.refresh();
	view.refresh();
	assert.ok(calls.every(call => call.method === protectedMethod));
	const data = {filters: {company: "B"}, operations: {}};
	calls[3].callback({message: data});
	calls[0].callback({message: {filters: {company: "A"}, sales: {}}});
	calls[1].callback({message: {filters: {company: "A"}, metrics: {}}});
	calls[2].callback({message: {filters: {company: "B"}, sales: {}}});
	assert.equal(view.content, data);
	assert.deepEqual(visible(), ["overview", "operations"]);
	view.selected = "A";
	view.refresh();
	assert.equal(view.content, null);
	assert.deepEqual(visible(), ["overview"]);
	calls[4].callback({message: data});
	assert.equal(view.content, "error");
});

test("an invalid date cancels pending results and unprotected mode retains the original endpoints", () => {
	const {view, calls} = dashboard();
	view.refresh();
	view.from_date.get_value = () => "";
	view.refresh();
	calls[0].callback({message: {filters: {company: "A"}, sales: {}}});
	assert.equal(view.content, "error");
	view.from_date.get_value = () => "2026-12-10";
	view.restricted = false;
	view.refresh();
	assert.match(calls[1].method, /\.operations_kpi\.get_kpi_dashboard_data$/);
	view.active_tab = "cost";
	view.refresh_cost();
	assert.match(calls[2].method, /\.operations_kpi_cost\.get_cost_dashboard_data$/);
});

test("currency follows the selected company for tiles, targets and table rows", () => {
	const {view} = dashboard();
	view.data = {filters: {company: "A", currency: "USD"}};
	assert.equal(view.format({value: 1700, datatype: "Currency"}), "USD 1700");
	assert.equal(view.table_value(700, "delivery_amount"), "USD 700");
	assert.equal(view.table_value(500, "personal_received"), "USD 500");
	view.data = {filters: {company: "B", currency: "CNY"}};
	assert.equal(view.format({value: 0, datatype: "Currency"}), "CNY 0");
	assert.equal(view.table_value(300, "high_tech_revenue"), "CNY 300");
	assert.equal(view.format({value: 9, datatype: "Currency", currency: "EUR"}), "EUR 9");
});

test("a successful settings save rechecks the saving tab without relying on realtime", () => {
	const formScript = readFileSync(require.resolve(
		"../../../client_akivision/doctype/aki_temporary_amount_protection/aki_temporary_amount_protection.js"
	), "utf8");
	let handlers;
	const events = [];
	const frappe = {ui: {form: {on: (dt, opts) => {handlers = opts;}}}};
	vm.runInNewContext(formScript, {
		frappe, __: text => text,
		document: {dispatchEvent: event => events.push(event.type)},
		Event,
	});
	for (const enabled of [1, 1, 0]) {
		const doc = {enabled, __confirm_amount_exit: 1};
		handlers.after_save({doc});
		assert.equal(doc.__confirm_amount_exit, undefined);
	}
	assert.deepEqual(events, Array(3).fill("aki_amount_protection_saved"));
});
