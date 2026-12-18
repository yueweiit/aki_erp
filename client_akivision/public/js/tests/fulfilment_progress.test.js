const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../purchase_receiving_drafts.js"), "utf8");

test("order list offers historical arrivals only with notice read permission", () => {
	const listSource = fs.readFileSync(require.resolve("../purchase_order_list.js"), "utf8");
	for (const readable of [true, false]) {
		const menu = {}, routes = [];
		const frappe = {
			listview_settings: {}, set_route: (...args) => routes.push(args),
			model: {can_read: dt => readable && dt === "Purchase Receiving Notice"},
		};
		vm.runInNewContext(listSource, {frappe, __: label => label});
		frappe.listview_settings["Purchase Order"].onload({
			setup_columns() {}, render_header() {},
			page: {add_menu_item(label, action) { menu[label] = action; }, add_action_item() {}},
		});
		assert.equal(Boolean(menu["Historical Receiving Notices"]), readable);
		if (readable) {
			menu["Historical Receiving Notices"]();
			assert.deepEqual(routes, [["List", "Purchase Receiving Notice"]]);
		}
	}
});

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
		doc: {name: "SOURCE", doctype, ...values}, layout: {}, cscript: {},
		is_dirty: () => false, toggle_reqd() {}, remove_custom_button(label) { delete actions[label]; },
		add_custom_button(label, cb) { actions[label] = cb; },
		async reload_doc() { this.reloaded = true; },
	};
	const frappe = {
		provide() {}, show_alert() {}, ui: {form: {on: (type, opts) => { handlers[type] = opts; }}},
		model: {can_read: dt => dt === "Purchase Receipt", can_create: dt => dt === "Purchase Receipt",
			open_mapped_doc: request => routes.push(request)},
		format: value => value + "%",
		get_route: () => ["Form", doctype, frm.doc.name],
		set_route: (...args) => routes.push(args),
		utils: {debounce: cb => cb, get_form_link: (dt, name) => dt + "/" + name},
		call: request => new Promise(resolve => calls.push({request, resolve})),
	};
	vm.runInNewContext(source, {
		aki: {}, document: {}, window: {cur_frm: frm}, frappe, $: element,
		__: (key, values) => values ? key.replace("{0}", values[0]) : key,
		setTimeout: cb => timers.push(cb), clearTimeout() {},
	});
	handlers[doctype].setup(frm);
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

test("a direct order links its current draft and receipt history after partial and full delivery", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, per_received: 60, custom_aki_direct_purchase_receipt: 1,
		__onload: {aki_auto_receiving: true}});
	flow.actions["Purchase Receipt"] = true;
	await flow.frm.cscript.custom_refresh(flow.frm.doc);
	assert.equal(flow.actions["Purchase Receipt"], undefined);
	const legacy = setup("Purchase Order", {docstatus: 1});
	legacy.actions["Purchase Receipt"] = true;
	await legacy.frm.cscript.custom_refresh(legacy.frm.doc);
	assert.equal(legacy.actions["Purchase Receipt"], true);
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: ["REC-2"]});
	assert.deepEqual(flow.frm._akiProgress.content.map(link => link.attrs.href), ["Purchase Receipt/REC-2"]);
	flow.actions["View Receipts (60% received)"]();
	assert.equal(flow.routes[0][0], "List");
	assert.equal(flow.routes[0][1], "Purchase Receipt");
	assert.equal(flow.routes[0][2].custom_purchase_order, "SOURCE");
	assert.equal(flow.routes[0][2].is_return, 0);
	const full = setup("Purchase Order", {docstatus: 1, per_received: 100, custom_aki_direct_purchase_receipt: 1});
	assert.ok(full.actions["View Receipts (100% received)"]);
	assert.equal(full.calls.length, 0);
});

test("receipt quantity columns follow the current document on a reused grid", () => {
	const context = {frappe: {ui: {form: {on() {}}}}, __: key => key};
	vm.runInNewContext(fs.readFileSync(require.resolve("../purchase_receipt_quality_gate.js"), "utf8"), context);
	const grid = {
		update_docfield_property(key, prop, value) {
			this.docfields.find(df => df.fieldname === key)[prop] = value;
		},
		set_column_disp_in_list_view(key, show) { this.rejectedVisible = show; },
	};
	const frm = {fields_dict: {items: {grid}}, set_df_property() {}};
	for (const direct of [true, true, false]) {
		grid.docfields = ["qty", "custom_aki_ordered_qty", "custom_aki_pending_receipt_qty"]
			.map(fieldname => ({fieldname, in_list_view: 0}));
		context.configure_direct_receiving(frm, direct);
		assert.deepEqual(grid.docfields.slice(1).map(df => df.in_list_view), [Number(direct), Number(direct)]);
		assert.equal(grid.rejectedVisible, !direct);
	}
});

test("a mixed direct order offers service acceptance even after the last stock receipt", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, per_received: 50, custom_aki_direct_purchase_receipt: 1,
		__onload: {aki_pending_services: true, aki_auto_receiving: false}});
	flow.actions["Purchase Receipt"] = true;
	await flow.frm.cscript.custom_refresh(flow.frm.doc);
	assert.equal(flow.actions["Purchase Receipt"], undefined);
	flow.actions["Accept Service Items"]();
	assert.equal(flow.routes[0].method, "client_akivision.utils.purchase_receiving_automation.make_service_receipt");
	assert.equal(flow.routes[0].frm, flow.frm);
	assert.equal(flow.calls.length, 0);
	const stock = setup("Purchase Order", {docstatus: 1, custom_aki_direct_purchase_receipt: 1});
	assert.equal(stock.actions["Accept Service Items"], undefined);
});

test("direct receipt explains missing address access and clears the warning after a reload", () => {
	let refresh;
	const context = {frappe: {ui: {form: {on: (dt, handlers) => { refresh = handlers.refresh; }}}}, __: key => key};
	vm.runInNewContext(fs.readFileSync(require.resolve("../purchase_receipt_quality_gate.js"), "utf8"), context);
	const messages = [];
	const frm = {
		doc: {docstatus: 0, custom_purchase_order: "PO-1", custom_aki_purchase_receiving_draft: 1},
		is_new: () => false, fields_dict: {}, set_df_property() {}, toggle_display() {},
		toolbar: {set_title() {}}, set_intro(text, color) { if (text) messages.push([text, color]); },
	};
	for (const blocked of [true, false]) {
		frm.doc.__onload = {aki_receipt_address_blocked: blocked};
		refresh(frm);
	}
	assert.equal(messages.length, 2);
	assert.match(messages[0][0], /read access to the supplier address/);
	assert.equal(messages[0][1], "orange");
	assert.match(messages[1][0], /actual arrival date/);
	assert.equal(messages[1][1], "blue");
});

test("a service acceptance displays only the service confirmation, without a stock inspection instruction", () => {
	let refresh;
	const context = {frappe: {ui: {form: {on: (dt, handlers) => { refresh = handlers.refresh; }}}}, __: key => key};
	vm.runInNewContext(fs.readFileSync(require.resolve("../purchase_receipt_quality_gate.js"), "utf8"), context);
	for (const isNew of [true, false]) {
		const messages = [];
		refresh({
			doc: {docstatus: 0, custom_purchase_order: "PO-1", __onload: {aki_service_receipt: true}},
			is_new: () => isNew, fields_dict: {}, set_df_property() {}, toggle_display() {},
			toolbar: {set_title() {}}, set_intro(text) { if (text) messages.push(text); },
		});
		assert.deepEqual(messages, ["Confirm the actual service quantities. Service acceptance does not post stock."]);
	}
});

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
