const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

function load(name, context) {
	vm.runInNewContext(readFileSync(require.resolve("../" + name + ".js"), "utf8"), context);
}

test("legacy Bin links keep exact item selections and never intercept warehouse or business documents", () => {
	for (const [path, details, redirect] of [
		["bin", false, true], ["List/Bin/List", false, true], ["stock", false, true],
		["bin", true, false], ["stock-entry/S1", false, false], ["sales-order", false, false],
	]) {
		let target, calls = 0;
		const frappe = {
			boot: {aki_inventory: {report: true, details}},
			route_options: {company: "A", item_code: ["in", ["X", "Y"]], warehouse: "A-1"},
			router: {route() {calls++;}, get_sub_path: () => path, set_route_options_from_url() {},
				make_url: parts => "/desk/" + parts.join("/")},
		};
		load("inventory_navigation", {frappe, URLSearchParams, history: {
			replaceState(_state, _title, url) { target = new URL(url, "https://example.invalid"); },
		}});
		frappe.router.route();
		assert.equal(calls, 1);
		assert.equal(Boolean(target), redirect);
		if (redirect) {
			assert.match(target.pathname, /query-report\/Realtime%20Inventory$/);
			assert.deepEqual(JSON.parse(target.searchParams.get("item_code")), ["X", "Y"]);
			assert.equal(target.searchParams.get("warehouse"), "A-1");
			assert.equal(target.searchParams.get("company"), "A");
		}
	}
});

test("read-only orders open the list directly and search omits unrelated recent targets", () => {
	let destination;
	const options = [
		{route: ["List", "Sales Order"]}, {route: ["Form", "Sales Order", "SO-1"]},
		{route: ["Form", "Item Price", "IP"]}, {route: ["List", "Sales Order", "Report"]},
		{route: ["query-report", "Stock Balance"]}, {type: "New", match: "Sales Order"},
	];
	const frappe = {
		boot: {
			aki_inventory: {report: false, details: false, reader: true},
			workspace_sidebar_item: {selling: {items: [{link_type: "DocType", link_to: "Sales Order"}]}},
			user: {can_search: ["Sales Order"]},
		},
		search: {utils: {get_recent_pages: () => options}},
		router: {route() {}, get_sub_path: () => "selling", make_url: parts => "/desk/" + parts.join("/")},
	};
	load("inventory_navigation", {frappe, history: {replaceState(_state, _title, url) { destination = url; }}});
	frappe.router.route();
	assert.equal(destination, "/desk/sales-order");
	assert.deepEqual(frappe.search.utils.get_recent_pages(), options.slice(0, 2));
});
