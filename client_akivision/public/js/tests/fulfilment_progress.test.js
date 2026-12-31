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
	const handlers = {}, calls = [], routes = [], actions = {}, realtime = {}, subscriptions = [];
	const timers = [], delays = [];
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
	let route = ["Form", doctype, frm.doc.name];
	const frappe = {
		provide() {}, show_alert() {}, ui: {form: {on: (type, opts) => { handlers[type] = opts; }}},
		realtime: {socket: {connected: false}, on: (event, callback) => { realtime[event] = callback; },
			emit: (...args) => subscriptions.push(args)},
		model: {can_read: dt => dt === "Purchase Receipt", can_create: dt => dt === "Purchase Receipt",
			open_mapped_doc: request => routes.push(request)},
		format: value => value + "%",
		get_route: () => route,
		set_route: (...args) => routes.push(args),
		utils: {debounce: cb => cb, get_form_link: (dt, name) => dt + "/" + name},
		call: request => new Promise((resolve, reject) => calls.push({request, resolve, reject})),
	};
	vm.runInNewContext(source, {
		aki: {}, window: {cur_frm: frm}, frappe, $: element,
		__: (key, values) => values ? key.replace("{0}", values[0]) : key,
		setTimeout: (cb, delay) => { delays.push(delay); return timers.push(cb); }, clearTimeout() {},
	});
	handlers[doctype].setup(frm);
	const refresh = () => handlers[doctype].refresh(frm);
	refresh();
	return {
		frappe, frm, calls, routes, actions, timers, delays, refresh, subscriptions, reconnect: () => realtime.connect(),
		disconnect() {
			frappe.realtime.socket.connected = false;
			realtime.disconnect();
		},
		visit: (...next) => { route = next; },
		submit: () => handlers[doctype].on_submit(frm),
		refreshSource: (type = doctype, name = frm.doc.name) =>
			realtime.aki_follow_up_changed({doctype: type, name}),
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

test("submission polling stops once the next putaway draft is available", async () => {
	const flow = setup("Quality Inspection", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	await flow.respond(0, {doctype: "Stock Entry", drafts: []});
	flow.submit();
	const pending = flow.timers[0]();
	assert.equal(flow.calls[1].request.args.waiting, true);
	await flow.respond(1, {doctype: "Stock Entry", drafts: [], can_retry: true});
	await pending;
	assert.ok(flow.frm._akiProgress.content.some(node => node.attrs.text === "Checking follow-up drafts…"));
	assert.ok(flow.frm._akiProgress.content.every(node => node.tag !== "<button>"));
	const done = flow.timers[1]();
	await flow.respond(2, {doctype: "Stock Entry", drafts: ["RELEASE-1"]});
	await done;
	assert.equal(flow.timers.length, 2);
	assert.deepEqual(flow.frm._akiProgress.content.map(link => link.attrs.href), ["Stock Entry/RELEASE-1"]);
});

test("a sales form shows the committed link before reading the full progress", async () => {
	const flow = setup("Sales Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	const link = {doctype: "Delivery Note", name: "DN-1"};
	await flow.respond(0, {links: [], issues: []});
	flow.submit();
	const refresh = flow.refreshSource();
	assert.equal(flow.calls[1].request.args.links_only, true);
	await flow.respond(1, {links_only: true, links: [link], next_documents: [link], issues: []});
	await refresh;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Delivery Note/DN-1");
	assert.equal(flow.calls.length, 2);
	flow.timers[1]();
	assert.equal(flow.calls[2].request.args.links_only, undefined);
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Delivery Note/DN-1");
	await flow.respond(2, {links: [link], next_documents: [link], issues: [], steps: ["Full progress"]});
	assert.equal(flow.frm._akiProgress.content[0].label, "Full progress");
});

test("a pending warehouse draft uses the complete summary from the notification", async () => {
	const flow = setup("Sales Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	flow.frappe.realtime.socket.connected = true;
	await flow.respond(0, {links: [], next_documents: [], issues: []});
	flow.submit();
	assert.ok(flow.delays[0] >= 4000);

	const notification = flow.refreshSource();
	assert.equal(flow.calls[1].request.args.links_only, true);
	const link = {doctype: "Delivery Note", name: "DN-WAREHOUSE"};
	await flow.respond(1, {links_only: true, details_complete: true, links: [link], next_documents: [link],
		issues: [], steps: ["Awaiting Warehouse"]});
	await notification;
	assert.equal(flow.frm._akiProgress.content[1].attrs.href, "Delivery Note/DN-WAREHOUSE");
	assert.equal(flow.timers.length, 1);
	await flow.timers[0]();
	assert.equal(flow.calls.length, 2);
});

test("a failed detail read keeps its confirmed link and a later refresh clears the warning", async () => {
	const flow = setup("Sales Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	const link = {doctype: "Delivery Note", name: "DN-1"};
	const summary = {links: [link], next_documents: [link], issues: []};
	await flow.respond(0, {links: [], issues: []});
	flow.submit();
	const notification = flow.refreshSource();
	await flow.respond(1, {...summary, links_only: true});
	await notification;
	const panel = flow.frm._akiProgress;
	const anchor = panel.content[0];
	flow.timers[1]();
	flow.calls[2].reject({status: 503});
	await new Promise(setImmediate);
	assert.equal(panel.content[0], anchor);
	assert.equal(panel.content[1].attrs.class, "text-warning");

	const refresh = flow.refreshSource();
	flow.calls[3].reject({status: 0});
	await refresh;
	assert.equal(panel.content.length, 2);
	assert.equal(panel.content[0], anchor);

	const recovery = flow.refreshSource();
	await flow.respond(4, {...summary, steps: ["Full progress"]});
	await recovery;
	assert.equal(panel.content[0].label, "Full progress");
	assert.equal(panel.content[1].attrs.href, "Delivery Note/DN-1");
	assert.equal(panel.content.length, 2);
});

test("a permission rejection clears a previously visible link", async () => {
	const flow = setup("Sales Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	const link = {doctype: "Delivery Note", name: "DN-1"};
	await flow.respond(0, {links: [], issues: []});
	flow.submit();
	const notification = flow.refreshSource();
	await flow.respond(1, {links_only: true, links: [link], next_documents: [link], issues: []});
	await notification;
	const panel = flow.frm._akiProgress;
	assert.equal(panel.content[0].attrs.href, "Delivery Note/DN-1");
	flow.timers[1]();
	flow.calls[2].reject({status: 403});
	await new Promise(setImmediate);
	assert.equal(panel.content.length, 0);
});

test("connected forms wait longer for an event and collapse events received during a check", async () => {
	const form = {docstatus: 1, __onload: {aki_auto_receiving: true}};
	const online = setup("Purchase Order", form);
	const offline = setup("Purchase Order", form);
	online.frappe.realtime.socket.connected = true;
	online.submit();
	offline.submit();
	assert.ok(online.delays[0] > offline.delays[0]);
	const events = [online.refreshSource(), online.refreshSource(), online.refreshSource()];
	assert.equal(online.calls.length, 1);
	await online.respond(0, {doctype: "Purchase Receipt", drafts: []});
	assert.equal(online.calls.length, 2);
	await online.respond(1, {doctype: "Purchase Receipt", drafts: ["PR-NOW"]});
	await Promise.all(events);
	await online.timers[0]();
	assert.equal(online.calls.length, 2);
	assert.equal(online.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR-NOW");
	await offline.respond(0, {doctype: "Purchase Receipt", drafts: []});
});

test("a newly submitted source keeps checking limited times if the socket is unavailable", async () => {
	const empty = {doctype: "Purchase Receipt", drafts: [], can_retry: true};
	for (const initiallyConnected of [false, true]) {
		const flow = setup("Purchase Order", {docstatus: 1, __onload: {aki_auto_receiving: true}});
		flow.frappe.realtime.socket.connected = initiallyConnected;
		await flow.respond(0, empty);
		flow.submit();
		flow.frappe.realtime.socket.connected = false;
		const initialChecks = initiallyConnected ? 3 : 4;
		for (let i = 0; i < initialChecks; i++) {
			const pending = flow.timers[i]();
			assert.equal(flow.calls[i + 1].request.args.waiting, true);
			await flow.respond(i + 1, empty);
			await pending;
		}
		assert.equal(flow.delays[initialChecks], 6500);
		const ready = flow.timers[initialChecks]();
		await flow.respond(initialChecks + 1, {...empty, drafts: ["PR-LATE"]});
		await ready;
		assert.equal(flow.timers.length, initialChecks + 1);
		assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR-LATE");
	}
});

test("a disconnect advances the next progress check once without restarting the waiting form", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	const empty = {doctype: "Purchase Receipt", drafts: []};
	flow.frappe.realtime.socket.connected = true;
	await flow.respond(0, empty);
	flow.submit();
	const first = flow.timers[0]();
	await flow.respond(1, empty);
	await first;
	assert.equal(flow.delays[1], 10400);
	const generation = flow.frm._akiPollGeneration;

	flow.disconnect();
	flow.disconnect();
	assert.equal(flow.frm._akiPollGeneration, generation);
	assert.equal(flow.timers.length, 3);
	assert.ok(flow.delays[2] >= 450 && flow.delays[2] < 650);
	await flow.timers[1](); // The previous callback may already have been queued.
	assert.equal(flow.calls.length, 2);
	const next = flow.timers[2]();
	await flow.respond(2, {...empty, drafts: ["PR-OFFLINE"]});
	await next;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR-OFFLINE");
	assert.equal(flow.timers.length, 3);
});

test("a disconnect during a progress read waits for that read before arming another check", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	const empty = {doctype: "Purchase Receipt", drafts: []};
	flow.frappe.realtime.socket.connected = true;
	await flow.respond(0, empty);
	flow.submit();
	const first = flow.timers[0]();

	flow.disconnect();
	assert.equal(flow.timers.length, 1);
	assert.equal(flow.calls.length, 2);
	await flow.respond(1, empty);
	await first;
	assert.equal(flow.timers.length, 2);
	assert.ok(flow.delays[1] >= 450 && flow.delays[1] < 650);
});

test("finding a manual putaway action on form refresh stops the submit poll", async () => {
	const flow = setup("Quality Inspection", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	flow.submit();
	await flow.respond(0, {doctype: "Stock Entry", drafts: [], needs_destination: true, accepted_qty: 8});

	const pending = flow.timers[0]();
	assert.equal(flow.calls.length, 1);
	await pending;
	assert.equal(flow.frm._akiProgress.content[0].attrs.text, "Choose Putaway Location");
});

test("a fulfilment notification reads the full details after a lightweight check", async () => {
	const flow = setup("Quality Inspection", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	await flow.respond(0, {doctype: "Stock Entry", drafts: []});
	flow.submit();
	const pending = flow.timers[0]();
	assert.equal(flow.calls[1].request.args.waiting, true);
	await flow.respond(1, {doctype: "Stock Entry", drafts: []});
	await pending;

	const notified = flow.refreshSource();
	assert.equal(flow.calls[2].request.args.waiting, undefined);
	await flow.respond(2, {doctype: "Stock Entry", drafts: ["RELEASE-1"]});
	await notified;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Stock Entry/RELEASE-1");
});

test("purchase submit keeps checking after Desk reloads the same order", async () => {
	const flow = setup("Purchase Order", {docstatus: 0});
	flow.frm.doc = {...flow.frm.doc, docstatus: 1, custom_aki_direct_purchase_receipt: 1};
	flow.submit();
	await flow.timers[0]();
	assert.equal(flow.calls.length, 0);
	flow.frm.doc = {...flow.frm.doc, __onload: {aki_auto_receiving: true}};
	flow.refresh();
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: [], can_retry: true});
	const pending = flow.timers[1]();
	await flow.respond(1, {doctype: "Purchase Receipt", drafts: ["PR-1"]});
	await pending;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR-1");
	assert.equal(flow.timers.length, 2);
});

test("work order refresh shows missing materials even if the submit notification arrived before the panel", async () => {
	const flow = setup("Work Order", {docstatus: 0});
	flow.frappe.realtime.socket.connected = true;
	flow.frm.doc = {...flow.frm.doc, docstatus: 1, __onload: {aki_has_supply_plan: true}};
	flow.submit();
	await flow.refreshSource();
	assert.equal(flow.calls.length, 0);

	const warning = "No complete kit available. Check inspection, putaway and the material source warehouse.";
	flow.refresh();
	assert.equal(flow.calls[0].request.args.waiting, undefined);
	await flow.respond(0, {links: [], next_documents: [], issues: [], steps: [warning]});
	assert.ok(flow.frm._akiProgress.content.some(node => node.label === warning));

	const poll = flow.timers[0]();
	assert.equal(flow.calls[1].request.args.waiting, true);
	await flow.respond(1, {details_deferred: true, links: [], next_documents: [], issues: [], steps: []});
	await poll;
	assert.ok(flow.frm._akiProgress.content.some(node => node.label === warning));

	const next = {doctype: "Stock Entry", name: "MAKE-READY"};
	const ready = flow.timers[1]();
	await flow.respond(2, {links: [next], next_documents: [next], issues: [], steps: []});
	await ready;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Stock Entry/MAKE-READY");
	assert.ok(flow.frm._akiProgress.content.every(node => node.label !== warning));
});

test("a light check preserves the production retry action on the source stock entry", async () => {
	const flow = setup("Stock Entry", {docstatus: 0, work_order: "WO-1"});
	flow.frm.doc = {...flow.frm.doc, docstatus: 1, __onload: {aki_batch_progress: true}};
	flow.submit();
	flow.refresh();
	assert.equal(flow.calls[0].request.args.doctype, "Work Order");
	assert.equal(flow.calls[0].request.args.waiting, undefined);
	const base = {links: [], next_documents: [], issues: [], steps: []};
	await flow.respond(0, {...base, retry_production: true});

	const poll = flow.timers[0]();
	assert.equal(flow.calls[1].request.args.waiting, true);
	await flow.respond(1, {...base, details_deferred: true});
	await poll;

	const retry = flow.frm._akiProgress.content.find(node => node.attrs.text === "Prepare Next Draft Again");
	assert.ok(retry);
	const clicked = retry.click();
	assert.equal(flow.calls[2].request.type, "POST");
	assert.equal(flow.calls[2].request.args.work_order, "WO-1");
	await flow.respond(2, {});
	await clicked;
});

test("a related purchase order does not end polling for a manufacture draft", async () => {
	const flow = setup("Work Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	const related = {doctype: "Purchase Order", name: "PO-PREVIOUS"};
	const before = {links: [related], next_documents: [], issues: ["Related purchase is pending"]};
	await flow.respond(0, before);
	flow.submit();
	const pending = flow.timers[0]();
	await flow.respond(1, before);
	await pending;
	assert.equal(flow.timers.length, 2);
	const fresh = {doctype: "Stock Entry", name: "MAKE-1"};
	const ready = flow.timers[1]();
	await flow.respond(2, {...before, links: [related, fresh], next_documents: [fresh]});
	await ready;
	assert.equal(flow.timers.length, 2);
	assert.ok(flow.frm._akiProgress.content.some(item => item.attrs.href === "Stock Entry/MAKE-1"));
});

test("reconnecting subscribes and checks the active form even without a timer", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: []});
	flow.reconnect();
	await flow.respond(1, {doctype: "Purchase Receipt", drafts: ["LATE-RECEIPT"]});
	assert.deepEqual(flow.subscriptions, [["doc_subscribe", "Purchase Order", "SOURCE"]]);
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/LATE-RECEIPT");
});

async function queueRetry(doctype, before) {
	const flow = setup(doctype, {docstatus: 1, __onload: {aki_auto_receiving: true, aki_has_supply_plan: true}});
	await flow.respond(0, before);
	const button = flow.frm._akiProgress.content.find(n => n.attrs.text === "Prepare Next Draft Again");
	const queued = button.click();
	assert.equal(flow.calls[1].request.type, "POST");
	await flow.respond(1, {});
	await queued;
	await button.click();
	assert.equal(flow.calls.length, 2);
	return flow;
}

test("a release retry ignores the previous error until the new draft appears", async () => {
	const before = {doctype: "Stock Entry", drafts: [], issue: "Previous issue", can_retry: true};
	const flow = await queueRetry("Quality Inspection", before);
	const pending = flow.timers[0]();
	await flow.respond(2, before);
	await pending;
	assert.deepEqual(flow.frm._akiProgress.content.map(n => n.attrs.text), ["Checking follow-up drafts…"]);
	const done = flow.timers[1]();
	await flow.respond(3, {doctype: "Stock Entry", drafts: ["RELEASE"]});
	await done;
	assert.deepEqual(flow.frm._akiProgress.content.map(n => n.attrs.href), ["Stock Entry/RELEASE"]);
	assert.equal(flow.timers.length, 2);
});

test("existing partial receipts and a source refresh cannot end the retry prematurely", async () => {
	const before = {doctype: "Purchase Receipt", drafts: ["PR1"], issue: "Old failure", can_retry: true};
	const flow = await queueRetry("Purchase Order", before);
	flow.refreshSource();
	await flow.respond(2, before);
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR1");
	assert.equal(flow.frm._akiProgress.content[1].attrs.text, "Checking follow-up drafts…");
	const pending = flow.timers[0]();
	await flow.respond(3, before);
	await pending;
	flow.refreshSource();
	await flow.respond(4, {...before, drafts: ["PR1", "PR2"], issue: null, can_retry: false});
	assert.deepEqual(flow.frm._akiProgress.content.map(n => n.attrs.href), ["Purchase Receipt/PR1", "Purchase Receipt/PR2"]);
	await flow.timers[1]();
	assert.equal(flow.calls.length, 5);
});

test("a production retry reports a different issue immediately", async () => {
	const before = {links: [], issues: ["Old failure"], retry_production: true};
	const flow = await queueRetry("Work Order", before);
	const pending = flow.timers[0]();
	await flow.respond(2, before);
	await pending;
	const done = flow.timers[1]();
	await flow.respond(3, {...before, issues: ["New failure"]});
	await done;
	assert.equal(flow.frm._akiProgress.content[0].attrs.text, "New failure");
	assert.equal(flow.timers.length, 2);
});

test("a production retry reads fresh progress while an earlier request is pending", async () => {
	const before = {links: [{doctype: "Stock Entry", name: "TRANSFER"}], issues: [], retry_production: true};
	const flow = setup("Work Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	await flow.respond(0, before);
	const queued = flow.frm._akiProgress.content.at(-1).click();
	const previous = flow.refreshSource();
	const previousInvalidation = flow.refreshSource();
	await flow.respond(1, {});
	await queued;
	const pending = flow.timers[0]();
	assert.equal(flow.calls.length, 4);
	await flow.respond(2, {...before, issues: ["Stale result"]});
	await Promise.all([previous, previousInvalidation]);
	assert.equal(flow.calls.length, 4);
	await flow.respond(3, before);
	await pending;
	assert.equal(flow.frm._akiProgress.content.at(-1).attrs.text, "Checking follow-up drafts…");
	const done = flow.timers[1]();
	await flow.respond(4, {links: [{doctype: "Stock Entry", name: "PRODUCTION"}], issues: []});
	await done;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Stock Entry/PRODUCTION");
});

test("a commit notification checks a new retry without waiting for the old generation", async () => {
	const before = {links: [], issues: ["Old failure"], retry_production: true};
	const flow = setup("Work Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	await flow.respond(0, before);
	const queued = flow.frm._akiProgress.content.at(-1).click();
	const previous = flow.refreshSource();
	await flow.respond(1, {});
	await queued;
	const ready = flow.refreshSource();
	assert.equal(flow.calls.length, 4);
	await flow.respond(3, {links: [{doctype: "Stock Entry", name: "PRODUCTION"}], issues: []});
	await ready;
	await flow.respond(2, before);
	await previous;
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Stock Entry/PRODUCTION");
});

test("a repeated issue and the retry action reappear at the polling deadline", async () => {
	const before = {doctype: "Stock Entry", drafts: [], issue: "Still failing", can_retry: true};
	const flow = await queueRetry("Quality Inspection", before);
	for (let i = 0; i < 5; i++) {
		const polling = flow.timers[i]();
		await flow.respond(2 + i, before);
		await polling;
	}
	assert.equal(flow.timers.length, 5);
	assert.deepEqual(flow.frm._akiProgress.content.map(n => n.attrs.text), ["Still failing", "Prepare Next Draft Again"]);
});

test("an interrupted progress request allows a fresh check without sending a second retry", async () => {
	const before = {doctype: "Stock Entry", drafts: [], issue: "Previous error", can_retry: true};
	const flow = await queueRetry("Quality Inspection", before);
	const pending = flow.timers[0]();
	flow.calls[2].reject(new Error("Disconnected"));
	await pending;
	assert.match(flow.frm._akiProgress.label, /Refresh the form/);
	assert.equal(flow.timers.length, 1);
	flow.refresh();
	await flow.respond(3, before);
	assert.deepEqual(flow.frm._akiProgress.content.map(n => n.attrs.text), ["Previous error", "Prepare Next Draft Again"]);
	assert.equal(flow.calls.filter(({request}) => request.type === "POST").length, 1);
});

test("a closed workflow clears the retry even when the same form is reopened", async () => {
	const before = {links: [], issues: ["Earlier failure"], retry_production: true};
	const flow = await queueRetry("Work Order", before);
	flow.refreshSource();
	await flow.respond(2, null);
	assert.equal(flow.frm._akiProgress.content.length, 0);
	await flow.timers[0]();
	assert.equal(flow.calls.length, 3);
	flow.refresh();
	await flow.respond(3, before);
	assert.equal(flow.frm._akiProgress.content[1].attrs.text, "Prepare Next Draft Again");
});

test("only the visible source rechecks after a commit during its existing read", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, __onload: {aki_auto_receiving: true}});
	await flow.refreshSource("Purchase Order", "OTHER");
	await flow.refreshSource("Work Order", "SOURCE");
	assert.equal(flow.calls.length, 1);
	const first = flow.refreshSource();
	const second = flow.refreshSource();
	assert.equal(flow.calls.length, 1);
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: [], can_retry: true});
	assert.equal(flow.calls.length, 2);
	await flow.respond(1, {doctype: "Purchase Receipt", drafts: ["PR1"]});
	await Promise.all([first, second]);
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR1");
	assert.equal(flow.frm.reloaded, undefined);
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

test("a form redraw reuses the in-flight check for the same document revision", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, modified: "revision-1",
		__onload: {aki_auto_receiving: true}});
	const panel = flow.frm._akiProgress;
	flow.refresh();
	flow.refresh();
	assert.equal(flow.calls.length, 1);
	assert.equal(flow.frm._akiProgress, panel);
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: ["PR-1"]});
	assert.equal(panel.content[0].attrs.href, "Purchase Receipt/PR-1");
});

test("returning to the same purchase order checks again after missing a notification", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, modified: "revision-1",
		__onload: {aki_auto_receiving: true}});
	flow.visit("List", "Purchase Order");
	await flow.refreshSource();
	assert.equal(flow.calls.length, 1);
	flow.visit("Form", "Purchase Order", "SOURCE");
	flow.refresh();
	assert.equal(flow.calls.length, 2);
	await flow.respond(1, {doctype: "Purchase Receipt", drafts: ["PR-NEW"]});
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: []});
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR-NEW");
});

test("redrawing a work order checks full progress while its lightweight poll is pending", async () => {
	const flow = setup("Work Order", {docstatus: 1, modified: "revision-1", __onload: {aki_has_supply_plan: true}});
	await flow.respond(0, {links: [], issues: [], steps: ["Awaiting Materials"]});
	flow.submit();
	const poll = flow.timers[0]();
	assert.equal(flow.calls[1].request.args.waiting, true);
	flow.refresh();
	assert.equal(flow.calls.length, 3);
	assert.equal(flow.calls[2].request.args.waiting, undefined);
	await flow.respond(2, {links: [], issues: [], steps: ["Materials ready"], retry_production: true});
	await flow.respond(1, {links: [], issues: [], details_deferred: true});
	await poll;
	const content = flow.frm._akiProgress.content;
	assert.equal(content[0].label, "Materials ready");
	assert.equal(content[1].attrs.text, "Prepare Next Draft Again");
});

test("a changed document revision triggers a fresh check while the old request is pending", async () => {
	const flow = setup("Purchase Order", {docstatus: 1, modified: "revision-1",
		__onload: {aki_auto_receiving: true}});
	flow.frm.doc.modified = "revision-2";
	flow.refresh();
	assert.equal(flow.calls.length, 2);
	await flow.respond(1, {doctype: "Purchase Receipt", drafts: ["PR-NEW"]});
	await flow.respond(0, {doctype: "Purchase Receipt", drafts: ["PR-OLD"]});
	assert.equal(flow.frm._akiProgress.content[0].attrs.href, "Purchase Receipt/PR-NEW");
});

test("a change to the progress source refreshes the lookup on a redrawn stock entry", async () => {
	const flow = setup("Stock Entry", {docstatus: 1, work_order: "WO-OLD", __onload: {aki_batch_progress: true}});
	flow.frm.doc.work_order = "WO-NEW";
	flow.refresh();
	assert.equal(flow.calls[1].request.args.name, "WO-NEW");
	await flow.respond(1, {links: [{doctype: "Stock Entry", name: "ENTRY-NEW"}], issues: []});
	await flow.respond(0, {links: [{doctype: "Stock Entry", name: "ENTRY-OLD"}], issues: []});
	assert.deepEqual(flow.frm._akiProgress.content.map(row => row.attrs.href),
		["Work Order/WO-NEW", "Stock Entry/ENTRY-NEW"]);
});

test("switching documents invalidates old progress and queued callbacks", async () => {
	const flow = setup("Work Order", {docstatus: 1, __onload: {aki_has_supply_plan: true}});
	flow.submit();
	flow.frm.doc = {...flow.frm.doc, name: "OTHER"};
	flow.visit("Form", "Work Order", "OTHER");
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
