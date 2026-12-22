const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(require.resolve("../amount_protection.js"), "utf8");

function desk(initial, user = "user@example.test") {
	const events = {}, timers = new Set();
	const state = {calls: [], reloads: 0, warnings: 0, access: initial};
	const on = (name, handler) => { events[name] = handler; };
	const window = {addEventListener: on, location: {reload() { state.reloads++; }}};
	const document = {addEventListener: on, hidden: false};
	const frappe = {
		session: {user}, boot: {aki_amount_protection: initial},
		ui: {form: {on() {}}}, realtime: {on},
		async call(options) {
			state.calls.push(options);
			return {message: await state.access};
		},
	};
	vm.runInNewContext(source, {
		frappe, window, document, $: () => ({on}),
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

test("resuming a tab coalesces access checks and reloads for a missed activation or deactivation", async () => {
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
		assert.equal(state.reloads, 1);
	}
});

test("reconnect checks grants without reloading for unordered companies or pending orders", async () => {
	const {events, state, flush} = desk({
		enabled: true, grants: {A: ["sales"], B: ["purchase"]}, dashboard_companies: ["B", "A"],
	});
	state.access = {
		enabled: true, grants: {B: ["purchase"], A: ["sales"]}, dashboard_companies: ["A", "B"],
		pending: {"Sales Order": true},
	};
	events.connect();
	await flush();
	assert.equal(state.calls.length, 1);
	assert.equal(state.reloads, 0);
	state.access.grants.A = [];
	events.pageshow({persisted: true});
	await flush();
	assert.equal(state.reloads, 1);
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
	assert.equal(state.reloads, 0);
	state.access = {enabled: false};
	events.focus();
	await flush();
	assert.equal(state.reloads, 1);
});

test("the saving settings form owns its reload, other tabs react to realtime changes immediately", async () => {
	const {events, state, window, frappe, flush} = desk({enabled: false});
	window.cur_frm = {doctype: "AKI Temporary Amount Protection"};
	frappe.ui.form.is_saving = true;
	events.aki_amount_protection_changed();
	assert.equal(state.reloads, 0);
	frappe.ui.form.is_saving = false;
	events.focus();
	events.aki_amount_protection_changed();
	await flush();
	assert.equal(state.calls.length, 0);
	assert.equal(state.reloads, 1);
	assert.equal(desk({enabled: false}, "Guest").events.focus, undefined);
});
