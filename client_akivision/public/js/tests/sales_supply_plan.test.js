const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

async function openPlan(overrides = {}, doctype = "Sales Order") {
	const handlers = {}, calls = [], dialogs = [];
	const row = {
		name: "row", item_code: "A<B", warehouse: "Stores", stock_uom: "Nos", required_qty: 10,
		shortage_qty: 10, status: "Review", reason: "Missing BOM", supply_methods: ["Manufacture"],
		decision_reason: "<invalid>", can_choose: true, choice_revision: "rev-2",
		available_routes: ["Purchase"], references: [], ...overrides,
	};
	let open, html, choose;
	const frappe = {
		utils: {escape_html: value => value.replaceAll("<", "&lt;"), get_form_link: () => ""},
		datetime: {str_to_user: String}, show_alert() {},
		ui: {form: {on: (dt, h) => { handlers[dt] = h; }}, Dialog: function (options) {
			dialogs.push(options);
			this.show = this.hide = () => {};
			this.fields_dict = {detail: {$wrapper: {
				html: value => { html = value; }, on: (event, target, fn) => { choose = fn; },
			}}};
		}},
		xcall: async (method, args) => {
			calls.push({method, args});
			return method.endsWith("get_plan") ? [row] : true;
		},
	};
	vm.runInNewContext(fs.readFileSync(require.resolve("../sales_supply_plan.js"), "utf8"),
		{frappe, __: s => s, format_number: String});
	handlers[doctype].refresh({
		doctype, doc: {name: "SO-1", __onload: {aki_has_supply_plan: true}}, is_new: () => false,
		add_custom_button(label, action) { open = action; },
	});
	await open();
	return {html, calls, dialogs, choose: () => choose.call({dataset: {choose: "0"}})};
}

test("review offers only the eligible alternative and confirms the displayed revision", async () => {
	const h = await openPlan();
	assert.match(h.html, /Supply Method/);
	assert.match(h.html, /Supply Decision Basis/);
	assert.match(h.html, /Make in-house/);
	assert.match(h.html, /Change supply method/);
	assert.match(h.html, /&lt;invalid>/);
	assert.doesNotMatch(h.html, /<invalid>|A<B/);
	h.choose();
	const options = h.dialogs[1];
	assert.deepEqual(Array.from(options.fields[0].options, opt => opt.value), ["", "Purchase"]);
	await options.primary_action({route: "Purchase"});
	assert.equal(h.calls[1].args.revision, "rev-2");
	assert.equal(h.calls[1].args.route, "Purchase");
	assert.equal(h.calls[1].args.demand, "row");
});

test("covered and read-only rows show no decision control", async () => {
	for (const dt of ["Sales Order", "Material Request", "Work Order"]) {
		const h = await openPlan({status: "Covered", can_choose: false}, dt);
		assert.doesNotMatch(h.html, /data-choose/);
		assert.equal(h.html.includes("Ordered / Delivered"), dt === "Sales Order");
	}
	const pending = await openPlan({status: "Open", route_choice: "Purchase", available_routes: []});
	assert.match(pending.html, /Awaiting recalculation/);
	assert.doesNotMatch(pending.html, /data-choose/);
});
