const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(require.resolve("../amount_protection.js"), "utf8");

function accessContext(access) {
	return {
		native_access_version: "original",
		purchase_entry: {}, grants: {}, review: {}, dashboard_companies: [],
		...access,
	};
}

function desk(initial, user = "user@example.test") {
	const events = {}, timers = new Map();
	const start = 1_000_000;
	let now = start, wallOffset = 0, suspended = 0, timerId = 0, inFlight = 0;
	const state = {calls: [], reloads: 0, access: initial, status: 200, maxInFlight: 0, notices: new Set(), capture: {}};
	const navigator = {onLine: true};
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
		session: {user}, boot: {aki_amount_protection: accessContext(initial)},
		ui: {form: {on() {}}}, realtime: {on},
	};
	vm.runInNewContext(source, {
		frappe, window, document, navigator, $: () => ({on}), __: label => label,
		Date: {now: () => now + wallOffset}, performance: {now: () => now - start - suspended}, AbortController,
		async fetch(url, options) {
			state.calls.push({url, ...options});
			state.maxInFlight = Math.max(state.maxInFlight, ++inFlight);
			const status = state.status;
			try {
				const message = await new Promise((resolve, reject) => {
					const {signal} = options;
					const abort = () => reject(signal.reason);
					signal.addEventListener("abort", abort, {once: true});
					const value = typeof state.access === "function" ? state.access() : state.access;
					Promise.resolve(value).then(resolve, reject).finally(() => signal.removeEventListener("abort", abort));
				});
				return {ok: status === 200, status, json: async () => ({message: accessContext(message)})};
			} finally {
				inFlight--;
			}
		},
		setTimeout(fn, delay) {
			const id = ++timerId;
			timers.set(id, {fn, at: now + delay});
			return id;
		},
		clearTimeout(id) { timers.delete(id); },
	});
	events.app_ready();
	async function advance(ms) {
		const end = now + ms;
		while (true) {
			const next = [...timers].sort((a, b) => a[1].at - b[1].at)[0];
			if (!next || next[1].at > end) break;
			const [id, {fn, at}] = next;
			now = Math.max(now, at);
			timers.delete(id);
			fn();
			await new Promise(setImmediate);
		}
		now = end;
	}
	return {
		events, state, document, frappe, navigator, advance, flush: () => advance(100),
		sleep(ms) { now += ms; suspended += ms; },
		adjustClock(ms) { wallOffset += ms; },
	};
}

const currentNotice = state => [...state.notices][0];
const button = (notice, label) => notice.children.find(child => child.tag === "button" && child.textContent === label);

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
		assert.equal(state.calls[0].url, "/api/method/client_akivision.utils.amount_protection.current_access?check_only=1");
		assert.equal(state.calls[0].method, "GET");
		assert.equal(state.calls[0].cache, "no-store");
		assert.equal(state.notices.size, 1);
		assert.equal([...state.notices][0].open, true);
		assert.equal(currentNotice(state).children[0].textContent, "Temporary amount protection settings changed");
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

test("checks in flight coalesce a burst into one follow-up without clearing a cover prematurely", async () => {
	const initial = {enabled: true};
	const {events, state, flush} = desk(initial);
	state.access = {enabled: false};
	events.focus();
	await flush();
	const notice = currentNotice(state);
	assert.equal(notice.open, true);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.focus();
	await flush();
	button(notice, "Check Permissions Again").handlers.click();
	for (const trigger of ["connect", "online", "visibilitychange"]) {
		events[trigger]();
		await flush();
	}
	assert.equal(state.calls.length, 2);
	finish(initial);
	await new Promise(setImmediate);
	assert.equal(currentNotice(state), notice);
	state.access = {enabled: false};
	await flush();
	assert.equal(state.calls.length, 3);
	assert.equal(state.maxInFlight, 1);
	assert.equal(currentNotice(state), notice);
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
	button(notice, "Reload").handlers.click();
	events.focus();
	events.aki_amount_protection_changed();
	await flush();
	assert.deepEqual([...state.notices], [notice]);
	assert.equal(notice.open, true);
	assert.equal(state.reloads, 1);
	assert.deepEqual(frappe.boot.aki_amount_protection, accessContext(initial));

	state.access = structuredClone(initial);
	button(notice, "Check Permissions Again").handlers.click();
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
	assert.equal(notice.children[0].textContent, "Amount permissions have changed");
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
	assert.equal(currentNotice(state).children[0].textContent, "Document permissions have changed");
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

test("transient failures retry after one and three seconds and then wait for another event", async () => {
	const initial = {enabled: false};
	const {events, state, advance, flush} = desk(initial);
	state.status = 503;
	events.focus();
	await flush();
	assert.equal(state.calls.length, 1);
	await advance(999);
	assert.equal(state.calls.length, 1);
	await advance(1);
	assert.equal(state.calls.length, 2);
	state.access = () => Promise.reject(new Error("connection lost"));
	await advance(2999);
	assert.equal(state.calls.length, 2);
	await advance(1);
	assert.equal(state.calls.length, 3);
	await advance(10000);
	assert.equal(state.calls.length, 3);
	assert.equal(state.notices.size, 0);
	state.access = initial;
	state.status = 200;
	events.online();
	await flush();
	assert.equal(state.calls.length, 4);
	assert.equal(state.reloads, 0);
});

test("an eight-second timeout frees the request for the scheduled retry", async () => {
	const initial = {enabled: true};
	const {events, state, advance, flush} = desk(initial);
	state.access = new Promise(() => {});
	events.focus();
	await flush();
	await advance(7999);
	assert.equal(state.calls[0].signal.aborted, false);
	await advance(1);
	assert.equal(state.calls[0].signal.aborted, true);
	state.access = initial;
	await advance(1000);
	assert.equal(state.calls.length, 2);
	assert.equal(state.maxInFlight, 1);
	assert.equal(state.notices.size, 0);
});

test("a denied session stays covered and malformed results cannot clear it", async () => {
	const initial = {enabled: true};
	const {events, state, advance, flush} = desk(initial);
	state.status = 403;
	events.focus();
	await flush();
	const notice = currentNotice(state);
	assert.equal(notice.open, true);
	assert.equal(notice.children[0].textContent, "Could not confirm access to this session");
	await advance(10000);
	assert.equal(state.calls.length, 1);

	state.status = 200;
	state.access = {...initial, grants: null};
	button(notice, "Check Permissions Again").handlers.click();
	await advance(0);
	assert.equal(currentNotice(state), notice);
	assert.equal(notice.children[2].textContent, "Could not check permissions. Please try again.");
	state.access = initial;
	await advance(1000);
	assert.equal(state.notices.size, 0);
	assert.equal(state.reloads, 0);
});

test("a visible tab checks at the server deadline even without a focus or realtime event", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 4000};
	const {state, advance} = desk(initial);
	await advance(3999);
	assert.equal(state.notices.size, 0);
	assert.equal(state.calls.length, 0);
	state.access = {...initial, grants: {}, server_now_ms: serverTime + 4100, next_expiry_at_ms: null};
	await advance(1);
	assert.equal(currentNotice(state).children[0].textContent, "A temporary grant is due for a permission check");
	assert.equal(currentNotice(state).open, true);
	await advance(100);
	assert.equal(state.calls.length, 1);
	assert.equal(currentNotice(state).children[0].textContent, "Amount permissions have changed");
	assert.equal(state.reloads, 0);
});

test("resuming after expiry while offline covers the tab until renewal is confirmed", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 4000};
	const {events, state, document, navigator, advance, flush, sleep} = desk(initial);
	document.hidden = true;
	navigator.onLine = false;
	sleep(6000);
	document.hidden = false;
	events.visibilitychange();
	const notice = currentNotice(state);
	assert.equal(notice.open, true);
	assert.equal(notice.children[2].textContent, "The permission check will resume when you are back online.");
	await flush();
	assert.equal(state.calls.length, 0);

	state.access = {...initial, server_now_ms: serverTime + 6200, next_expiry_at_ms: serverTime + 10000};
	navigator.onLine = true;
	events.online();
	await flush();
	assert.equal(state.calls.length, 1);
	assert.equal(state.notices.size, 0);
	await advance(3799);
	assert.equal(state.notices.size, 0);
	await advance(1);
	assert.equal(currentNotice(state).open, true);
	assert.equal(state.reloads, 0);
});

test("a response started before the expiry cannot clear the deadline cover", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 4000};
	const {events, state, advance, flush} = desk(initial);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.focus();
	await advance(4000);
	assert.equal(currentNotice(state).open, true);
	finish({...initial, server_now_ms: serverTime + 100});
	await new Promise(setImmediate);
	assert.equal(currentNotice(state).open, true);
	state.access = {...initial, server_now_ms: serverTime + 4100, next_expiry_at_ms: null};
	await flush();
	assert.equal(state.calls.length, 2);
	assert.equal(state.notices.size, 0);
});

test("a slow check cannot postpone the next grant expiry", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}};
	const {events, state, advance, flush} = desk(initial);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.focus();
	await advance(4000);
	finish({...initial, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 2000});
	await new Promise(setImmediate);
	assert.equal(currentNotice(state).open, true);
	state.access = {...initial, grants: {}, server_now_ms: serverTime + 4100, next_expiry_at_ms: null};
	await flush();
	assert.equal(state.calls.length, 2);
	assert.equal(currentNotice(state).children[0].textContent, "Amount permissions have changed");
});

test("a response with a queued follow-up can shorten the expiry while later checks fail", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: null};
	const {events, state, advance, flush} = desk(initial);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.aki_amount_protection_changed();
	await flush();
	events.focus();
	finish({...initial, server_now_ms: serverTime + 100, next_expiry_at_ms: serverTime + 700});
	await new Promise(setImmediate);

	state.status = 503;
	state.access = initial;
	await advance(599);
	assert.equal(state.notices.size, 0);
	await advance(1);
	assert.equal(currentNotice(state)?.open, true);
	await advance(5000);
	assert.equal(currentNotice(state)?.open, true);
	assert.equal(state.calls.length, 4);
});

test("a response with a queued follow-up cannot extend a known deadline", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 700};
	const {events, state, advance, flush} = desk(initial);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.focus();
	await flush();
	events.connect();
	finish({...initial, server_now_ms: serverTime + 100, next_expiry_at_ms: serverTime + 10000});
	await new Promise(setImmediate);
	state.status = 503;
	state.access = initial;
	await advance(600);
	assert.equal(currentNotice(state)?.open, true);
});

test("a correction to the wall clock cannot postpone an active tab's expiry", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 4000};
	const {state, advance, flush, adjustClock} = desk(initial);
	await advance(3000);
	adjustClock(-3600000);
	state.access = {...initial, grants: {}, server_now_ms: serverTime + 4100, next_expiry_at_ms: null};
	await advance(1000);
	assert.equal(currentNotice(state)?.open, true);
	await flush();
	assert.equal(state.calls.length, 1);
	assert.equal(currentNotice(state)?.children[0].textContent, "Amount permissions have changed");
});

test("older responses preserve a known expiry until fresh timing data clears it", async () => {
	const serverTime = 1_800_000_000_000;
	const legacy = {enabled: true, grants: {A: ["purchase"]}};
	const initial = {...legacy, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 4000};
	const {events, state, advance, flush} = desk(initial);
	state.access = legacy;
	events.focus();
	await flush();
	await advance(3900);
	assert.equal(currentNotice(state)?.open, true);
	await flush();
	assert.equal(currentNotice(state)?.open, true);
	state.access = {...initial, server_now_ms: serverTime + 4100, next_expiry_at_ms: null};
	button(currentNotice(state), "Check Permissions Again").handlers.click();
	await advance(0);
	assert.equal(state.notices.size, 0);
	assert.equal(state.reloads, 0);
});

test("manual checks can reach an ERP server when the browser reports offline", async () => {
	const serverTime = 1_800_000_000_000;
	const initial = {enabled: true, grants: {A: ["purchase"]}, server_now_ms: serverTime, next_expiry_at_ms: serverTime + 4000};
	const {events, state, navigator, advance} = desk(initial);
	navigator.onLine = false;
	await advance(4100);
	const notice = currentNotice(state);
	assert.equal(notice?.open, true);
	assert.equal(state.calls.length, 0);

	state.status = 503;
	button(notice, "Check Permissions Again").handlers.click();
	await advance(0);
	assert.equal(state.calls.length, 1);
	await advance(9000);
	assert.equal(state.calls.length, 1);
	assert.equal(currentNotice(state), notice);

	state.status = 200;
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	button(notice, "Check Permissions Again").handlers.click();
	await advance(0);
	events.focus();
	finish({...initial, server_now_ms: serverTime + 13100, next_expiry_at_ms: null});
	await new Promise(setImmediate);
	assert.equal(state.calls.length, 2);
	assert.equal(state.notices.size, 0);
	assert.equal(state.reloads, 0);
});

test("a manual follow-up is preserved when the network indicator changes during a check", async () => {
	const initial = {enabled: true, grants: {A: ["purchase"]}};
	const {events, state, navigator, advance, flush} = desk(initial);
	state.access = {...initial, grants: {}};
	events.focus();
	await flush();
	const notice = currentNotice(state);
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	events.focus();
	await flush();

	navigator.onLine = false;
	button(notice, "Check Permissions Again").handlers.click();
	events.focus();
	finish(initial);
	await new Promise(setImmediate);
	assert.equal(currentNotice(state), notice);
	state.access = initial;
	await advance(100);
	assert.equal(state.calls.length, 3);
	assert.equal(state.maxInFlight, 1);
	assert.equal(state.notices.size, 0);
});

test("a permission notification can supersede a manual result even with an offline indicator", async () => {
	const initial = {enabled: true, grants: {A: ["purchase"]}};
	const {events, state, navigator, advance, flush} = desk(initial);
	state.access = {...initial, grants: {}};
	events.focus();
	await flush();
	const notice = currentNotice(state);

	navigator.onLine = false;
	let finish;
	state.access = new Promise(resolve => { finish = resolve; });
	button(notice, "Check Permissions Again").handlers.click();
	await advance(0);
	events.update_user_permissions();
	finish(initial);
	await new Promise(setImmediate);
	assert.equal(currentNotice(state), notice);
	assert.equal(state.calls.length, 2);
});
