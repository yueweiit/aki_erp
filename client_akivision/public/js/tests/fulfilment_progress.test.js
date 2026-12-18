const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../purchase_receiving_drafts.js"), "utf8");

function setup(doctype, values) {
	const handlers = {}, calls = [], routes = [], actions = {};
	const timers = [];
	function element(tag, attrs = {}) {
		const content = [];
		return {
			tag, attrs, content,
			empty() { content.length = 0; return this; },
			text(label) { this.label = label; return this; },
			prependTo() { return this; },
			appendTo(parent) { parent.content.push(this); return this; },
			children: () => content,
			on(event, handler) { this[event] = handler; return this; },
			remove() {}, hide() { return this; }, show() { return this; },
		};
	}
	const frm = {
		doc: {name: "SOURCE", doctype, ...values}, layout: {},
		is_dirty: () => false, toggle_reqd() {}, remove_custom_button() {},
		add_custom_button(label, cb) { actions[label] = cb; },
		async reload_doc() { this.reloaded = true; },
	};
	const frappe = {
		provide() {}, show_alert() {}, ui: {form: {on: (type, opts) => { handlers[type] = opts; }}},
		get_route: () => ["Form", doctype, frm.doc.name],
		set_route: (...args) => routes.push(args),
		utils: {debounce: cb => cb, get_form_link: (dt, name) => dt + "/" + name},
		call: request => new Promise(resolve => calls.push({request, resolve})),
	};
	vm.runInNewContext(source, {
		aki: {}, document: {}, window: {cur_frm: frm}, frappe, $: element, __: key => key,
		setTimeout: cb => timers.push(cb), clearTimeout() {},
	});
	const refresh = () => handlers[doctype].refresh(frm);
	refresh();
	return {
		frappe, frm, calls, routes, actions, timers, refresh, submit: () => handlers[doctype].on_submit(frm),
		async respond(index, message) {
			calls[index].resolve({message});
			await new Promise(setImmediate);
		},
	};
}

test("request handoff attaches an authorized purchase link without navigating, even after submission", async () => {
	const flow = setup("Material Request", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	flow.submit();
	assert.equal(flow.calls[0].request.type, "GET");
	await flow.respond(0, {links: [], issues: [], claim_purchase: true});
	const claim = flow.frm._akiProgress.content[0];
	assert.equal(claim.attrs.text, "Take Over Purchase Draft");
	const pending = claim.click();
	assert.equal(flow.calls[1].request.args.material_request, "SOURCE");
	await flow.respond(1, "PO-01");
	await flow.respond(2, {links: [{doctype: "Purchase Order", name: "PO-01"}], issues: []});
	await pending;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Order/PO-01");
	assert.deepEqual(flow.routes, []);
});

test("switching documents invalidates old progress and queued callbacks", async () => {
	const flow = setup("Work Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	flow.submit();
	flow.frm.doc = {...flow.frm.doc, name: "OTHER"};
	flow.refresh();
	await flow.respond(1, {links: [], issues: ["current issue"]});
	await flow.respond(0, {links: [], issues: ["stale issue"]});
	await flow.timers[0]();
	assert.equal(flow.calls.length, 2);
	assert.equal(flow.frm._akiProgress.content[0].attrs.text, "current issue");
});

test("opening an inspection never claims it, explicit start reloads the same document", async () => {
	const flow = setup("Quality Inspection", {docstatus: 0, __onload: {aki_can_start_inspection: true}});
	assert.equal(flow.calls.length, 0);
	const pending = flow.actions["Start Inspection"]();
	assert.ok(flow.calls[0].request.method.endsWith(".claim_inspection"));
	await flow.respond(0);
	await pending;
	assert.equal(flow.frm.reloaded, true);
	assert.deepEqual(flow.routes, []);
});

test("transfer links to the work order and generated manufacture draft in place", async () => {
	const flow = setup("Stock Entry", {docstatus: 1, work_order: "WO", __onload: {aki_batch_progress: true}});
	assert.equal(flow.calls[0].request.args.doctype, "Work Order");
	await flow.respond(0, {links: [{doctype: "Stock Entry", name: "PROD"}], issues: []});
	assert.deepEqual(flow.frm._akiProgress.content.map(row => row.attrs.href), ["Work Order/WO", "Stock Entry/PROD"]);
	assert.deepEqual(flow.routes, []);
});

test("putaway prompts for the actual warehouse and sends only the chosen quantity", async () => {
	const flow = setup("Quality Inspection", {company: "A", docstatus: 1, __onload: {aki_auto_receiving: true}});
	await flow.respond(0, {drafts: [], needs_destination: true, accepted_qty: 8, rejected_qty: 2});
	const [button] = flow.frm._akiProgress.content;
	assert.equal(button.attrs.text, "Choose Putaway Location");
	let callback;
	flow.frappe.prompt = (fields, action) => {
		assert.equal(fields[0].get_query().filters.company, "A");
		assert.equal(fields[0].get_query().filters.is_group, 0);
		assert.equal(fields[1].default, 8);
		assert.equal(fields[2].default, 2);
		assert.equal(fields[2].read_only, 1);
		callback = action;
	};
	button.click();
	const pending = callback({warehouse: "RAW", qty: 3, rejected_qty: 99});
	const {request} = flow.calls[1];
	assert.equal(request.type, "POST");
	assert.match(request.method, /\.prepare_putaway$/);
	assert.deepEqual({...request.args}, {inspection: "SOURCE", warehouse: "RAW", qty: 3});
	await flow.respond(1, "RELEASE");
	await pending;
	assert.deepEqual(flow.routes, [["Form", "Stock Entry", "RELEASE"]]);
});

test("the transfer prompt tracks the chosen allocation and ignores a stale form", async () => {
	const transfers = [
		{name: "A", item_code: "LENS", source: "RAW", target: "WO-1", qty: 5},
		{name: "B", item_code: "LENS", source: "RAW", target: "WO-2", qty: 2},
	];
	const flow = setup("Stock Entry", {company: "A", docstatus: 1, __onload: {aki_pending_transfers: transfers}});
	let dialog;
	flow.frappe.ui.Dialog = class {
		constructor(options) { Object.assign(this, options); }
		show() { dialog = this; }
		set_value(key, value) { this[key] = value; }
		hide() { this.hidden = true; }
	};
	flow.actions["Transfer to Demand Warehouse"]();
	dialog.fields[0].onchange.call({get_value: () => "B"});
	assert.equal(dialog.qty, 2);
	const pending = dialog.primary_action({name: "B", qty: 1});
	assert.deepEqual({...flow.calls[0].request.args}, {name: "B", qty: 1, company: "A"});
	await flow.respond(0, "MOVE");
	await pending;
	assert.deepEqual(flow.routes, [["Form", "Stock Entry", "MOVE"]]);
	flow.frm.doc = {...flow.frm.doc, name: "OTHER"};
	await dialog.primary_action({name: "A", qty: 1});
	assert.equal(flow.calls.length, 1);
});
