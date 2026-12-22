const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

function load(name, context) {
	vm.runInNewContext(readFileSync(require.resolve("../" + name + ".js"), "utf8"), context);
}

function form(accept = false) {
	const prompts = [];
	let handlers;
	const frappe = {
		validated: true, ui: {form: {on(_name, actions) { handlers = actions; }}},
		utils: {escape_html: text => text.replaceAll("<", "&lt;")},
		confirm(message, yes, no) {
			prompts.push(message);
			if (accept) yes();
			else no();
		},
	};
	load("sales_order_pricing", {frappe, flt: Number, __: (s, args) => args ? s.replace("{0}", args[0]) : s});
	return {handlers, prompts, frappe};
}

test("copy resets quote and negotiated amounts only on the new order, never on amendment or refresh", () => {
	const {handlers} = form();
	const doc = {items: [{rate: 233, price_list_rate: 310, custom_cost_quotation: "Q",
		discount_amount: 77, amount: 466, qty: 2, item_code: "X"}], grand_total: 466, discount_amount: 3};
	const frm = {doc, is_new: () => false, copy_doc: cb => cb(structuredClone(doc))};
	handlers.setup(frm);
	handlers.onload(frm);
	let result;
	frm.copy_doc(copy => {result = copy;});
	assert.equal(result.items[0].item_code, "X");
	assert.equal(result.items[0].qty, 2);
	assert.equal(result.items[0].rate, 0);
	assert.equal(result.items[0].amount, 0);
	assert.equal(result.items[0].price_list_rate, 0);
	assert.equal(result.items[0].discount_amount, 0);
	assert.equal(result.items[0].custom_cost_quotation, "");
	assert.equal(result.grand_total, 0);
	assert.equal(doc.items[0].rate, 233);
	frm.copy_doc(copy => {result = copy;}, 1);
	assert.deepEqual(result, doc);
	frm.is_new = () => true;
	handlers.onload(frm);
	assert.equal(doc.items[0].rate, 233);
	assert.equal(doc.ignore_pricing_rule, 1);
});

test("blank and zero rates prompt once on submit, cancel preserves rows and approval never overrides validation", async () => {
	const frm = {doc: {items: [{idx: 1, rate: 150}, {idx: 2, item_code: "<x>", rate: 0}, {idx: 3, rate: ""}]}};
	for (const accept of [false, true]) {
		const {handlers, frappe, prompts} = form(accept);
		await handlers.before_submit(frm);
		assert.equal(frappe.validated, accept);
		assert.equal(prompts.length, 1);
		assert.match(prompts[0], /Row 2.*&lt;x>.*Row 3/);
		assert.doesNotMatch(prompts[0], /Row 1|<x>/);
		assert.equal(frm.doc.items[2].rate, "");
		frappe.validated = false;
		await handlers.before_submit(frm);
		assert.equal(frappe.validated, false);
		assert.equal(prompts.length, 1);
	}
	const {handlers, prompts} = form();
	await handlers.before_submit({doc: {items: [{rate: 1}, {rate: 120}]}});
	assert.deepEqual(prompts, []);
});

test("pending price review keeps its stricter submission checks", async () => {
	const {handlers, prompts, frappe} = form();
	const doc = {items: [{idx: 1, rate: 0}]};
	frappe.boot = {aki_amount_protection: {enabled: true}};
	await handlers.before_submit({doc});
	frappe.boot.aki_amount_protection.enabled = false;
	doc.__onload = {aki_price_review: {pending: true}};
	await handlers.before_submit({doc});
	assert.equal(prompts.length, 0);
});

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
		const window = {};
		load("inventory_navigation", {window, frappe, URLSearchParams, history: {
			replaceState(_state, _title, url) { target = new URL(url, "https://example.invalid"); },
		}});
		if (window.custom_filters_resolve_desk_tab_route) {
			const resolved = window.custom_filters_resolve_desk_tab_route(path.split("/"));
			assert.equal(resolved.join("/"), redirect ? "query-report/Realtime Inventory" : path);
			assert.equal(calls, 0);
			assert.equal(target, undefined);
		}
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

test("restored tabs use the role guard without redirecting, consuming filters or granting access", () => {
	const window = {};
	const frappe = {
		boot: {
			aki_inventory: {report: true, details: false},
			aki_permission_policy: {hidden_doctypes: ["Bin", "User"], denied_pages: ["project-workbench"],
				restricted_routes: {"work-order": "Work Order"}},
			workspaces: {pages: [{name: "Selling"}]},
			allowed_reports: {"Realtime Inventory": {}},
			user: {can_read: ["User", "Item"], can_create: []},
		},
		router: {route: assert.fail, routes: {item: {doctype: "Item"}}},
		route_options: {company: "Keep"},
	};
	load("inventory_navigation", {frappe, window});
	const resolve = window.custom_filters_resolve_desk_tab_route;
	for (const path of [
		["Form", "Item", "new-item-1"], ["Form", "Item", "new-item-abcdefghij"], ["item", "new"],
		["List", "User"], ["Tree", "Work Order"], ["work-order"],
		["project-workbench"], ["query-report", "Stock Ledger"], ["Workspaces", "Manufacturing"],
	]) assert.equal(resolve(path), null);
	for (const path of [["List", "Bin", "List"], ["Workspaces", "Stock"]]) {
		assert.equal(resolve(path).join("/"), "query-report/Realtime Inventory");
	}
	for (const path of [["Form", "Item", "FG-1"], ["Workspaces", "Selling"], ["unknown-page"],
		["Form", "Item", "new-retail-01"], ["item", "new-retail-01"], ["Form", "Item", "new-item-saved"]]) {
		assert.deepEqual(resolve(path), path);
	}
	const existing = ["Form", "Item", "new-item-abcdefghij"];
	frappe.get_doc = (_doctype, name) => ({name, __islocal: 0});
	assert.deepEqual(resolve(existing), existing);
	frappe.get_doc = (_doctype, name) => ({name, __islocal: 1});
	assert.equal(resolve(["Form", "Item", "new-retail-01"]), null);
	assert.deepEqual(frappe.route_options, {company: "Keep"});
	assert.deepEqual(frappe.boot.user.can_create, []);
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
	const window = {};
	load("inventory_navigation", {window, frappe, history: {replaceState(_state, _title, url) { destination = url; }}});
	assert.equal(window.custom_filters_resolve_desk_tab_route(["Workspaces", "Selling"]).join("/"), "List/Sales Order/List");
	assert.equal(destination, undefined);
	frappe.router.route();
	assert.equal(destination, "/desk/sales-order");
	assert.deepEqual(frappe.search.utils.get_recent_pages(), options.slice(0, 2));
});
