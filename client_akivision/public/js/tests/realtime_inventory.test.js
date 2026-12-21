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
