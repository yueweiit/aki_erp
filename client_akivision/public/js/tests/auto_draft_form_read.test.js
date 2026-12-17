const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../auto_draft_form_read.js"), "utf8");

function setup(embedded = false, doctype = "Sales Order") {
	const calls = [], handlers = {};
	let route = ["Form", doctype, "new-local"], onChange;
	const api = {
		get_route: () => route,
		model: {new_names: {}},
		router: {on: (_, fn) => { onChange = fn; }},
		ui: {form: {on: (type, events) => { handlers[type] = events; }}},
		call(req) {
			calls.push(req.args);
			return Promise.resolve({message: {read: true}});
		},
	};
	const window = {
		client_akivision: {
			unreadDraftTypes: {sales_order: "Sales Order", purchase_order: "Purchase Order"},
			unreadDraftRevisionField: "draft_revision",
			unreadDraftRevisionDoctypes: new Set(["Purchase Order"]),
			unreadDraftsChanged() {},
		},
		frameElement: embedded ? {closest: selector => selector === ".aki-order-entry"} : null,
	};
	vm.runInNewContext(script, {frappe: api, window});
	const frm = {doc: {name: route[2], docstatus: 0}, is_new: () => frm.doc.name.startsWith("new-")};
	return {frm, calls, events: handlers[doctype], api, visit(next) { route = next; onChange(); }};
}

test("a first save stays unread until opening the saved order on another visit", async () => {
	const {frm, calls, events, api, visit} = setup();
	events.before_save(frm);
	api.model.new_names[frm.doc.name] = "SO-1";
	frm.doc.name = "SO-1";
	frm.doc.custom_aki_manual_order_entry = 1;
	visit(["Form", "Sales Order", "SO-1"]);
	events.after_save(frm);
	events.refresh(frm);
	events.refresh(frm);
	assert.equal(calls.length, 0);
	visit(["List", "Sales Order", "List"]);
	events.refresh(frm);
	assert.equal(calls.length, 0);
	visit(["Form", "Sales Order", "SO-1"]);
	events.refresh(frm);
	events.refresh(frm);
	await new Promise(resolve => setImmediate(resolve));
	events.refresh(frm);
	assert.equal(calls.length, 1);
	assert.equal(calls[0].name, "SO-1");
});

test("embedded entry keeps the first save unread and records an intentional visit to a related order", async () => {
	const {frm, calls, events, api, visit} = setup(true);
	events.before_save(frm);
	api.model.new_names[frm.doc.name] = "SO-1";
	Object.assign(frm.doc, {name: "SO-1", custom_aki_manual_order_entry: 1});
	visit(["Form", "Sales Order", "SO-1"]);
	events.after_save(frm);
	events.refresh(frm);
	assert.equal(calls.length, 0);

	frm.doc.name = "new-sales-order-next";
	visit(["Form", "Sales Order", frm.doc.name]);
	events.refresh(frm);
	visit(["Form", "Customer", "CUSTOMER-1"]);
	assert.equal(calls.length, 0);
	frm.doc.name = "SO-2";
	visit(["Form", "Sales Order", "SO-2"]);
	events.refresh(frm);
	await new Promise(resolve => setImmediate(resolve));
	events.refresh(frm);
	assert.deepEqual(calls.map(call => call.name), ["SO-2"]);
});

test("historical orders and submitted orders do not write read receipts", () => {
	for (const [source, status] of [[0, 0], [1, 1]]) {
		const {frm, calls, events, visit} = setup();
		Object.assign(frm.doc, {name: "SO-2", custom_aki_manual_order_entry: source, docstatus: status});
		visit(["Form", "Sales Order", "SO-2"]);
		events.refresh(frm);
		assert.equal(calls.length, 0);
	}
});

test("a generated purchase draft stays unread on save and a new revision can be read", async () => {
	const {frm, calls, events, api, visit} = setup(false, "Purchase Order");
	frm.doc.draft_revision = "first";
	events.before_save(frm);
	api.model.new_names[frm.doc.name] = "PO-1";
	frm.doc.name = "PO-1";
	visit(["Form", "Purchase Order", "PO-1"]);
	events.after_save(frm);
	events.refresh(frm);
	assert.equal(calls.length, 0);

	visit(["List", "Purchase Order", "List"]);
	visit(["Form", "Purchase Order", "PO-1"]);
	events.refresh(frm);
	frm.doc.draft_revision = "second";
	events.refresh(frm);
	await new Promise(resolve => setImmediate(resolve));
	events.refresh(frm);
	assert.deepEqual(calls.map(call => call.revision), ["first", "second"]);

	Object.assign(frm.doc, {name: "PO-2", draft_revision: null});
	visit(["Form", "Purchase Order", "PO-2"]);
	events.refresh(frm);
	assert.equal(calls.length, 2);
});
