const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(
	__dirname, "../../../client_akivision/report/realtime_inventory/realtime_inventory.js",
), "utf8");

test("Realtime Inventory uses the site date for zero-stock finished goods", () => {
	const context = vm.createContext({
		__: text => text,
		frappe: {
			defaults: {get_user_default: () => "AKI"},
			query_reports: {},
			datetime: {
				get_today: () => "2026-12-14",
				system_datetime: () => "2026-12-15 00:30:00",
			},
		},
	});
	vm.runInContext(source, context);
	const filters = context.frappe.query_reports["Realtime Inventory"].filters;
	assert.equal(filters.find(f => f.fieldname === "item_code").fieldtype, "MultiSelectList");
	assert.equal(filters.find(f => f.fieldname === "to_date").default, "2026-12-15");
	const checkbox = {df: {}};
	let refreshed = false;
	context.frappe.query_reports["Realtime Inventory"].onload({
		get_filter_value: () => "AKI",
		get_filter(name) {
			assert.equal(name, "show_zero_finished_goods");
			return checkbox;
		},
		refresh_filters_dependency() {refreshed = true;},
	});

	assert.equal(refreshed, true);
	const dependency = new vm.Script(checkbox.df.depends_on.slice(5));
	context.doc = {to_date: "2026-12-15"};
	assert.equal(dependency.runInContext(context), true);
	context.doc.to_date = "2026-12-14";
	assert.equal(dependency.runInContext(context), false);
});

test("inventory readers see item codes as escaped text while warehouse staff keep links", () => {
	const frappe = {
		boot: {aki_inventory: {reader: true}}, query_reports: {},
		utils: {escape_html: value => value.replaceAll("<", "&lt;")},
		defaults: {get_user_default: () => "AKI"}, datetime: {system_datetime: () => "2026-12-15"},
	};
	vm.runInNewContext(source, {frappe, __: text => text});
	const format = frappe.query_reports["Realtime Inventory"].formatter;
	const render = name => format("<X>", {}, {fieldname: name}, {}, () => "native");
	assert.equal(render("item_code"), "&lt;X>");
	assert.equal(render("actual_qty"), "native");
	frappe.boot.aki_inventory.reader = false;
	assert.equal(render("item_code"), "native");
});

test("the company inventory job uses the inventory warehouse selector for the current company", () => {
	let company = "Company 1";
	const access = {company_warehouse_scope: true};
	const frappe = {
		boot: {aki_inventory: access}, query_reports: {},
		defaults: {get_user_default: () => company},
		datetime: {system_datetime: () => "2026-12-29"},
		query_report: {get_filter_value: () => company},
	};
	vm.runInNewContext(source, {frappe, __: text => text});
	const selector = frappe.query_reports["Realtime Inventory"].filters.find(df => df.fieldname === "warehouse");
	assert.equal(selector.get_query().query, "custom_filters.custom_filters.warehouse.search_inventory_warehouses");
	assert.equal(selector.get_query().filters.company, "Company 1");
	company = "Company 2";
	assert.equal(selector.get_query().filters.company, "Company 2");
	access.company_warehouse_scope = false;
	assert.equal(selector.get_query().query, undefined);
});

test("unit cost keeps currency formatting on rows and has no additive total", () => {
	const frappe = {
		query_reports: {}, defaults: {get_user_default: () => "AKI"},
		datetime: {system_datetime: () => "2026-12-15"},
	};
	vm.runInNewContext(source, {frappe, __: text => text});
	const format = frappe.query_reports["Realtime Inventory"].formatter;
	const col = {fieldname: "valuation_rate", fieldtype: "Data", disable_total: 1};
	const render = (value, data) => format(value, {}, col, data, (v, r, c) => [v, c.fieldtype]);
	assert.deepEqual(render(0, {}), [0, "Currency"]);
	assert.deepEqual(render(12.34, {}), [12.34, "Currency"]);
	assert.equal(render("", undefined), "");
	assert.equal(render(30, {is_total_row: true}), "");
	assert.equal(col.fieldtype, "Data");
});

function loadReport(access) {
	const frappe = {
		query_reports: {},
		boot: { aki_inventory: access },
		defaults: { get_user_default: () => "Company 1" },
		datetime: { system_datetime: () => "2026-12-23 10:11:12" },
		utils: { escape_html: value => value.replaceAll("<", "&lt;") },
	};
	vm.runInNewContext(source, { frappe, __: (key, args, context) =>
		key === "Internal Model" && context === "Sales inventory" ? "内部型号" : key });
	return frappe.query_reports["Realtime Inventory"];
}

test("sales users filter by company and model, preserving only exact scope from legacy links", async () => {
	const report = loadReport({sales_summary: true});
	const visible = Array.from(report.filters).filter(f => !f.hidden);
	assert.deepEqual(visible.map(f => f.fieldname), ["company", "internal_model"]);
	assert.equal(visible[0].default, "Company 1");
	assert.equal(visible[1].label, "内部型号");
	assert.equal(report.formatter("<b>", {}, {fieldname: "internal_model"}), "&lt;b>");
	const filters = {company: "Company 1", item_code: ["ITEM-1", "ITEM-2"], warehouse: "Store", internal_model: "ABC"};
	let clear;
	let refreshes = 0;
	const view = {
		page: {add_inner_button: (_, handler) => { clear = handler; return {remove() {}}; }},
		get_filter_value: key => filters[key],
		get_filter: key => ({set_value: value => { filters[key] = value; }}),
		refresh() { refreshes++; },
	};
	report.onload(view);
	assert.deepEqual(filters.item_code, ["ITEM-1", "ITEM-2"]);
	await clear();
	assert.deepEqual(filters, {company: "Company 1", item_code: "", warehouse: "", internal_model: "ABC"});
	assert.equal(refreshes, 1);
	assert.equal(view._no_refresh, false);
});

test("source filters stay in the live inventory query but out of PDF filenames", async () => {
	const report = loadReport({sales_summary: true});
	const filters = {company: "A", internal_model: "M", item_code: ["ITEM-1"], item_group: "FG", warehouse: "Store"};
	const view = {
		page: {add_inner_button() {}}, report_settings: report,
		get_filter_value: key => filters[key], get_filter_values: () => filters,
		async pdf_report() {return Object.values(this.get_filter_values()).join("_");},
	};
	report.onload(view);
	report.onload(view);
	assert.equal(await view.pdf_report(), "A_M");
	assert.deepEqual(view.get_filter_values().item_code, ["ITEM-1"]);
	view.report_settings = {};
	assert.equal(await view.pdf_report(), "A_M_ITEM-1_FG_Store");
});

function orderStock(inventory, protectedMode = false) {
	const script = fs.readFileSync(path.join(__dirname, "../sales_product_stock.js"), "utf8");
	const handlers = {};
	const calls = [];
	const frappe = {
		boot: {aki_inventory: inventory, aki_amount_protection: {enabled: protectedMode}},
		user_roles: ["Sales User"], model: {can_read: () => true},
		ui: {form: {on(dt, events) {handlers[dt] = events;}}},
		set_route: (...args) => calls.push(args),
		msgprint: message => calls.push(message),
		call: options => {calls.push(options); return new Promise(() => {});},
	};
	vm.runInNewContext(script, {window: {}, frappe, __: key => key});
	let open;
	const doc = {company: "Selected Company", items: [{item_code: "A"}, {}, {item_code: "A"}, {item_code: "B"}]};
	handlers["Sales Order"].refresh({doc, add_custom_button(_label, handler) {open = handler;}});
	return {open, calls, doc};
}

test("sales order stock uses the scoped report and the order company, never the raw warehouse popup", async () => {
	const {open, calls, doc} = orderStock({sales_summary: true, report: true});
	await open();
	assert.deepEqual(JSON.parse(JSON.stringify(calls)), [
		["query-report", "Realtime Inventory", {company: doc.company, item_code: ["A", "B"]}],
	]);
	doc.company = "";
	await open();
	assert.equal(calls[1], "Please select a company.");
	doc.items = [];
	await open();
	assert.equal(calls[2], "请先选择产品。");
	assert.equal(orderStock({sales_summary: true, report: false}).open, undefined);
	assert.equal(orderStock({sales_summary: true, report: true}, true).open, undefined);
});

test("inventory detail users keep the existing warehouse dialog", () => {
	const {open, calls} = orderStock({sales_summary: false, report: true});
	open();
	assert.equal(calls[0].method, "client_akivision.client_akivision.api.item_list.get_item_list_stock_context");
});
