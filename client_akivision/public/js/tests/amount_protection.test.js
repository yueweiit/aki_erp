const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(require.resolve("../amount_protection.js"), "utf8");

function desk(initial, user = "user@example.test") {
	const events = {}, timers = new Set();
	const state = {calls: [], reloads: 0, warnings: 0, access: initial, notices: new Set(), capture: {}};
	const on = (name, handler, capture) => {
		events[name] = handler;
		if (capture) state.capture[name] = capture;
	};
	const window = {addEventListener: on, location: {reload() { state.reloads++; }}};
	const document = {
		addEventListener: on, hidden: false,
		body: {append: notice => state.notices.add(notice)},
		createElement(tag) {
			return {
				tag, handlers: {},
				setAttribute() {},
				addEventListener(name, handler) { this.handlers[name] = handler; },
				append(...children) { this.children = children; },
				showModal() { this.open = true; },
				close() { this.open = false; },
				remove() { state.notices.delete(this); },
			};
		},
	};
	const frappe = {
		session: {user}, boot: {aki_amount_protection: initial},
		ui: {form: {on() {}}}, realtime: {on},
		async call(options) {
			state.calls.push(options);
			return {message: await state.access};
		},
	};
	vm.runInNewContext(source, {
		frappe, window, document, $: () => ({on}), __: label => label,
		console: {warn() { state.warnings++; }},
		setTimeout(fn) { timers.add(fn); return fn; },
		clearTimeout(fn) { timers.delete(fn); },
	});
	events.app_ready();
	return {events, state, window, document, frappe, async flush() {
		const queued = [...timers];
		timers.clear();
		await Promise.all(queued.map(fn => fn()));
	}};
}

test("resuming a tab coalesces checks and covers the old Desk after a protection toggle", async () => {
	for (const enabled of [false, true]) {
		const {events, document, state, flush} = desk({enabled});
		document.hidden = true;
		events.visibilitychange();
		events.pageshow({persisted: false});
		await flush();
		assert.equal(state.calls.length, 0);
		document.hidden = false;
		state.access = {enabled: !enabled};
		events.visibilitychange();
		events.focus();
		events.online();
		events.connect();
		await flush();
		assert.equal(state.calls.length, 1);
		assert.equal(state.calls[0].method, "client_akivision.utils.amount_protection.current_access");
		assert.equal(state.calls[0].type, "GET");
		assert.equal(state.notices.size, 1);
		assert.equal([...state.notices][0].open, true);
		assert.equal(state.reloads, 0);
	}
});

test("reconnect checks grants without reloading for unordered companies or pending orders", async () => {
	const {events, state, flush} = desk({
		enabled: true, grants: {A: ["sales", "cost"], B: ["purchase"]}, dashboard_companies: ["B", "A"],
		review: {"Sales Order": ["A", "B"]},
	});
	state.access = {
		enabled: true, grants: {B: ["purchase"], A: ["cost", "sales"]}, dashboard_companies: ["A", "B"],
		review: {"Sales Order": ["B", "A"], "Purchase Order": []},
		pending: {"Sales Order": true},
	};
	events.connect();
	await flush();
	assert.equal(state.calls.length, 1);
	assert.equal(state.notices.size, 0);
	state.access.grants.A = [];
	events.pageshow({persisted: true});
	await flush();
	assert.equal([...state.notices][0].open, true);
	assert.equal(state.reloads, 0);
});

test("buyer access stays stable when document types or authorized companies are reordered", async () => {
	const {events, state, flush} = desk({
		enabled: false,
		purchase_entry: {"Purchase Order": ["A", "B"], "Supplier Quotation": ["A"], "Item Supplier Pricing Rule": ["A"]},
	});
	state.access = {
		enabled: false,
		purchase_entry: {"Item Supplier Pricing Rule": ["A"], "Purchase Order": ["B", "A"], "Supplier Quotation": ["A"]},
	};
	events.connect();
	await flush();
	assert.equal(state.notices.size, 0);
	state.access.purchase_entry["Purchase Order"] = ["A"];
	events.focus();
	await flush();
	assert.equal([...state.notices][0].open, true);
	assert.equal(state.reloads, 0);
});

test("failures and stale responses never turn off protection or supersede a later check", async () => {
	const {events, state, flush} = desk({enabled: true});
	state.access = Promise.reject(new Error("offline"));
	events.focus();
	await flush();
	state.access = {};
	events.online();
	await flush();
	assert.equal(state.warnings, 2);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.focus();
	const slow = flush();
	state.access = {enabled: true};
	events.connect();
	await flush();
	finish({enabled: false});
	await slow;
	assert.equal(state.notices.size, 0);
	state.access = {enabled: false};
	events.focus();
	await flush();
	assert.equal([...state.notices][0].open, true);
	state.access = Promise.reject(new Error("offline"));
	events.focus();
	await flush();
	assert.equal([...state.notices][0].open, true);
	assert.equal(state.reloads, 0);
});

test("realtime settings changes and local saves both recheck the current account", async () => {
	const {events, state, flush} = desk({enabled: false});
	events.aki_amount_protection_changed();
	await flush();
	assert.equal(state.calls.length, 1);
	assert.equal(state.notices.size, 0);

	state.access = {enabled: true};
	events.aki_amount_protection_saved();
	await flush();
	assert.equal(state.calls.length, 2);
	assert.equal([...state.notices][0].open, true);
	assert.equal(state.reloads, 0);
	assert.equal(desk({enabled: false}, "Guest").events.focus, undefined);
});

test("canceling a manual reload preserves one notice and the cover until access is restored", async () => {
	const initial = {enabled: true, grants: {A: ["purchase"]}};
	const {events, state, frappe, flush} = desk(initial);
	state.access = {enabled: true, grants: {A: []}};
	events.aki_amount_protection_changed();
	await flush();
	const [notice] = state.notices;
	assert.equal(notice.open, true);
	let canceled = false;
	notice.handlers.cancel({preventDefault() { canceled = true; }});
	assert.equal(canceled, true);
	notice.children[2].handlers.click();
	events.focus();
	events.aki_amount_protection_changed();
	await flush();
	assert.deepEqual([...state.notices], [notice]);
	assert.equal(notice.open, true);
	assert.equal(state.reloads, 1);
	assert.deepEqual(frappe.boot.aki_amount_protection, {enabled: true, grants: {A: ["purchase"]}});

	state.access = structuredClone(initial);
	events.connect();
	await flush();
	assert.equal(state.notices.size, 0);
	assert.equal(notice.open, false);
});

test("review rights for outstanding drafts are watched after amount protection ends", async () => {
	const initial = {enabled: false, review: {"Purchase Order": ["A"]}};
	const {events, state, flush} = desk(initial);
	state.access = {enabled: false, review: {"Purchase Order": ["B", "A"]}};
	events.focus();
	await flush();
	assert.equal([...state.notices][0].tag, "aside");
	assert.equal(state.reloads, 0);

	state.access.review["Purchase Order"] = ["B"];
	events.connect();
	await flush();
	assert.equal(state.notices.size, 1);
	assert.equal([...state.notices][0].open, true);
	assert.equal(state.reloads, 0);
});

test("granting amount visibility also requires fresh form data and keeps the old draft in its tab", async () => {
	const initial = {enabled: true, grants: {A: ["finance"]}};
	const {events, state, flush} = desk(initial);
	state.access = {enabled: true, grants: {A: ["finance", "sales"]}};
	events.aki_amount_protection_changed();
	await flush();
	const [notice] = state.notices;
	assert.equal(notice.open, true);
	assert.match(notice.children[1].textContent, /Reload Desk to apply your current permissions/);
	assert.equal(state.reloads, 0);
});

test("native permission checks and shortcut blocking follow the active Desk cover", async () => {
	const initial = {enabled: false, native_access_version: "before"};
	const {events, state, flush} = desk(initial);
	events.update_user_permissions();
	await flush();
	assert.equal(state.notices.size, 0);
	state.access = {...initial, native_access_version: "after"};
	events.update_user_permissions();
	await flush();
	assert.equal([...state.notices][0].open, true);
	assert.equal(state.capture.keydown, true);

	const keydown = (key, modifiers = {}) => {
		const result = {stopped: false, prevented: false};
		events.keydown({
			key, ...modifiers,
			stopImmediatePropagation() { result.stopped = true; },
			preventDefault() { result.prevented = true; },
		});
		return result;
	};
	assert.deepEqual(keydown("s", {ctrlKey: true}), {stopped: true, prevented: true});
	assert.deepEqual(keydown("S", {metaKey: true}), {stopped: true, prevented: true});
	assert.deepEqual(keydown("Enter"), {stopped: true, prevented: false});
	state.access = initial;
	events.focus();
	await flush();
	assert.equal(state.notices.size, 0);
	assert.deepEqual(keydown("s", {ctrlKey: true}), {stopped: false, prevented: false});
	assert.equal(state.reloads, 0);
});
