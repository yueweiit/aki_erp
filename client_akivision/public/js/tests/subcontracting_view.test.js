const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(require.resolve("../subcontracting_view.js"), "utf8");
const origin = "https://aki.example.test";
const path = "/desk/purchase-order/view/list/subcontracting";

function desk() {
	const calls = [];
	class Sidebar {
		resolve_sidebar() {
			return "Buying";
		}
	}
	class TypeLink {
		constructor(item) {
			this.item = item;
		}
		get_path() {
			return "/desk/purchase-order?company=Standard";
		}
	}
	class Links {
		set_body() {}
	}
	class ListView {
		setup_view() {}
	}
	const frappe = {
		ui: {Sidebar, sidebar_item: {TypeLink}},
		widget: {widget_factory: {links: Links}},
		views: {ListView},
		xcall(method, args) {
			calls.push({method, args});
			return 25;
		},
	};
	const window = {location: new URL(path + "#details", origin)};
	vm.runInNewContext(script, {frappe, window, URL, URLSearchParams, __: key => key});
	return {TypeLink, ListView, calls, frappe};
}

test("scoped sidebar links retain configured filters and the tab", () => {
	const {TypeLink} = desk();
	const route = new TypeLink({
		link_to: "Purchase Order", aki_subcontracting_route: path, tab: "details",
		filters: JSON.stringify([
			["Purchase Order", "company", "=", "华东 & 服务"],
			["Purchase Order", "transaction_date", ">=", "2026-12-01"],
			["Purchase Order", "transaction_date", "<=", "2026-12-31"],
			["Purchase Order Item", "item_code", "in", ["A", "B"]],
		]),
	});
	const url = new URL(route.get_path(), origin);
	assert.equal(url.pathname, path);
	assert.equal(url.searchParams.get("company"), "华东 & 服务");
	assert.deepEqual(JSON.parse(url.searchParams.get("transaction_date")), [
		[">=", "2026-12-01"], ["<=", "2026-12-31"],
	]);
	assert.deepEqual(JSON.parse(url.searchParams.get("Purchase Order Item.item_code")), [["in", ["A", "B"]]]);
	assert.equal(url.hash, "#details");
	assert.equal(new TypeLink({}).get_path(), "/desk/purchase-order?company=Standard");
});

test("scoped links preserve route options and page URLs round-trip filter operators", async () => {
	const {TypeLink, ListView, calls, frappe} = desk();
	const route = new TypeLink({
		aki_subcontracting_route: path, route_options: JSON.stringify({
			company: "Review Company", status: ["!=", "Closed"], sidebar: "Subcontracting",
		}),
	});
	const url = new URL(route.get_path(), origin);
	assert.equal(url.searchParams.get("company"), "Review Company");
	assert.deepEqual(JSON.parse(url.searchParams.get("status")), [["!=", "Closed"]]);
	assert.equal(url.searchParams.has("sidebar"), false);

	const filters = [
		["Purchase Order", "status", "!=", "Closed"],
		["Purchase Order Item", "item_code", "=", "A"],
	];
	let clears = 0;
	const view = Object.assign(new ListView(), {
		doctype: "Purchase Order",
		parent: {label: "List/Purchase Order/List/subcontracting"},
		page: {set_title() {}},
		filter_area: {clear() {clears++;}},
		before_refresh() {},
		after_render() {},
		get_call_args: () => ({args: {filters}}),
		get_filters_for_args: () => filters,
	});
	view.setup_view();
	const saved = new URL(view.get_url_with_filters());
	assert.equal(saved.pathname, path);
	assert.equal(saved.hash, "#details");
	assert.deepEqual(JSON.parse(saved.searchParams.get("status")), [["!=", "Closed"]]);
	assert.equal(view.get_call_args().args.aki_subcontracting, 1);
	assert.equal(await view.aki_get_record_count(view.get_call_args().args, 1001), 25);
	assert.equal(calls[0].method, "frappe.desk.reportview.get_count");
	assert.equal(calls[0].args.aki_subcontracting, 1);
	assert.equal(calls[0].args.distinct, true);

	frappe.route_options = {company: "Review Company"};
	await view.before_refresh();
	assert.equal(clears, 1);
	frappe.route_options = {};
	await view.before_refresh();
	assert.equal(clears, 2);
	frappe.route_options = null;
	await view.before_refresh();
	assert.equal(clears, 2);
});
