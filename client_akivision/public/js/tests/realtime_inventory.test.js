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
		frappe: {
			query_reports: {},
			datetime: {
				get_today: () => "2026-12-14",
				system_datetime: () => "2026-12-15 00:30:00",
			},
		},
	});
	vm.runInContext(source, context);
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
