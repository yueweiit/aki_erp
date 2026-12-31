const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../auto_fulfilment_badges.js"), "utf8");

function setup({pathname = "/desk/delivery-note", boot = {}} = {}) {
	let now = 0;
	let nextTimer = 0;
	const timers = new Map();
	const calls = [];
	const listUpdates = [];
	const requests = [];
	const aborts = [];
	const pending = [];
	const displayed = [];
	const realtime = {};
	const routes = {};
	const windowEvents = {};
	const documentEvents = {};
	const anchor = {
		origin: "https://aki.example.test", pathname, search: "", hash: "",
		querySelector: () => ({}),
		parentElement: {querySelector: () => anchor.badge},
		after: badge => { anchor.badge = badge; },
	};
	const setTimeout = (fn, ms) => {
		const id = nextTimer++;
		timers.set(id, {fn, when: now + ms});
		return id;
	};
	const document = {
		hidden: false, baseURI: anchor.origin, body: {}, querySelector: () => null, querySelectorAll: () => [anchor],
		createElement: () => ({
			setAttribute() {},
			set textContent(value) { displayed.push([now, value]); },
		}),
		addEventListener: (name, fn) => { documentEvents[name] = fn; },
	};
	const frappe = {
		boot: {aki_unread_drafts: {types: {"delivery-note": "Delivery Note"}}, ...boot},
		session: {user: "sales@example.test"},
		router: {on: (name, fn) => { routes[name] = fn; }},
		realtime: {socket: {connected: true}, on: (name, fn) => { realtime[name] = fn; }},
		call(options) {
			calls.push(now);
			requests.push(options);
			const request = new Promise((resolve, reject) => pending.push({resolve, reject}));
			request.abort = () => aborts.push(now);
			return request;
		},
	};
	const window = {
		frappe, setTimeout, setInterval() {}, location: {origin: anchor.origin},
		addEventListener: (name, fn) => { windowEvents[name] = fn; },
	};
	vm.runInNewContext(script, {
		window, document, frappe, setTimeout, clearTimeout: id => timers.delete(id),
		URL, URLSearchParams, __: message => message,
		Math: {random: () => 0.999, floor: Math.floor},
		MutationObserver: class { observe() {} disconnect() {} },
		$: () => ({on() {}, trigger: name => { listUpdates.push([name, now]); }}),
	});
	function advance(target) {
		while (true) {
			const next = [...timers.entries()].sort((a, b) => a[1].when - b[1].when)[0];
			if (!next || next[1].when > target) break;
			const [id, {fn, when}] = next;
			now = when;
			timers.delete(id);
			fn();
		}
		now = target;
	}
	async function finishRequest(count = 1) {
		const request = pending.shift();
		if (count instanceof Error) request.reject(count);
		else request.resolve({message: typeof count === "number" ? {delivery_note: count} : count});
		await new Promise(resolve => setImmediate(resolve));
	}
	return {advance, finishRequest, calls, aborts, displayed, listUpdates, realtime, routes, window, windowEvents,
		document, documentEvents, anchor, requests};
}

test("the subcontracting badge uses its own count and unread list", async () => {
	const pathname = "/desk/purchase-order/view/list/subcontracting";
	const ui = setup({pathname, boot: {
		aki_unread_drafts: {types: {"purchase-order": "Purchase Order"}},
		workspace_sidebar_item: {subcontracting: {items: [
			{type: "Link", link_type: "DocType", link_to: "Purchase Order", aki_subcontracting_route: pathname},
		]}},
	}});
	ui.advance(1000);
	assert.equal(ui.requests[0].args.aki_subcontracting, 1);
	await ui.finishRequest({purchase_order: 7, subcontracting: {purchase_order: 2}});
	assert.deepEqual(ui.displayed, [[1000, "2"]]);
	assert.equal(ui.anchor.badge.href, "/desk/aki-unread-drafts/purchase-order/subcontracting");
	ui.anchor.pathname = "/desk/purchase-order";
	ui.advance(1500);
	ui.window.clientAkivisionRefreshAutoFulfilmentBadges();
	await ui.finishRequest({purchase_order: 7, subcontracting: {purchase_order: 2}});
	assert.deepEqual(ui.displayed.at(-1), [1500, "7"]);
	assert.equal(ui.anchor.badge.href, "/desk/aki-unread-drafts/purchase-order");
});

test("continuous draft events merge with the first event's three-second deadline", async () => {
	const ui = setup();
	ui.advance(1000);
	await ui.finishRequest();
	for (const at of [1100, 1600, 2000, 2500, 2900, 3900, 4099]) {
		ui.advance(at);
		ui.realtime.aki_unread_drafts_changed();
	}
	assert.deepEqual(ui.calls, [1000]);
	ui.advance(4100);
	assert.deepEqual(ui.calls, [1000, 4100]);
	assert.deepEqual(ui.listUpdates, [["aki-unread-drafts-refresh", 4100]]);
});

test("hidden tabs defer badge traffic and reload once when visible again", async () => {
	const ui = setup();
	ui.advance(1000);
	await ui.finishRequest();
	ui.realtime.aki_unread_drafts_changed();
	ui.document.hidden = true;
	ui.documentEvents.visibilitychange();
	ui.realtime.connect();
	ui.advance(8500);
	assert.deepEqual(ui.calls, [1000]);
	ui.document.hidden = false;
	ui.documentEvents.visibilitychange();
	ui.windowEvents.focus();
	ui.advance(8500);
	assert.deepEqual(ui.calls, [1000, 8500]);
});

test("continuous changes during slow queries display each result and start one queued refresh", async () => {
	const ui = setup();
	ui.advance(1000);
	for (const end of [5000, 9000]) {
		for (let at = end - 3750; at < end; at += 250) {
			ui.advance(at);
			ui.realtime.aki_unread_drafts_changed();
		}
		assert.equal(ui.calls.at(-1), end - 4000);
		ui.advance(end);
		await ui.finishRequest(end / 1000);
		assert.equal(ui.calls.at(-1), end);
	}
	ui.advance(13000);
	await ui.finishRequest(13);
	assert.deepEqual(ui.calls, [1000, 5000, 9000]);
	assert.deepEqual(ui.aborts, []);
	assert.deepEqual(ui.displayed, [[5000, "5"], [9000, "9"], [13000, "13"]]);
	assert.deepEqual(ui.listUpdates, [["aki-unread-drafts-refresh", 5000], ["aki-unread-drafts-refresh", 9000]]);
});

test("route changes refresh only counts and keep any pending list invalidation", async () => {
	const ui = setup();
	ui.advance(1000);
	await ui.finishRequest();
	ui.advance(1100);
	ui.routes.change();
	ui.advance(4100);
	assert.deepEqual(ui.calls, [1000, 4100]);
	assert.deepEqual(ui.listUpdates, []);
	await ui.finishRequest();

	ui.advance(4200);
	ui.routes.change();
	ui.advance(4300);
	ui.realtime.aki_unread_drafts_changed();
	ui.advance(7200);
	assert.deepEqual(ui.calls, [1000, 4100, 7200]);
	assert.deepEqual(ui.listUpdates, [["aki-unread-drafts-refresh", 7200]]);
});

test("manual refresh starts immediately when idle and joins a fresh read when busy", async () => {
	const ui = setup();
	ui.advance(200);
	const first = ui.window.clientAkivisionRefreshAutoFulfilmentBadges();
	assert.deepEqual(ui.calls, [200]);
	ui.advance(350);
	const next = ui.window.clientAkivisionRefreshAutoFulfilmentBadges();
	assert.equal(ui.window.clientAkivisionRefreshAutoFulfilmentBadges(), next);
	assert.deepEqual(ui.calls, [200]);
	await ui.finishRequest();
	assert.equal(await first, true);
	assert.deepEqual(ui.calls, [200, 350]);
	ui.advance(500);
	await ui.finishRequest(2);
	assert.equal(await next, true);
	ui.advance(1500);
	assert.deepEqual(ui.calls, [200, 350]);
	assert.deepEqual(ui.displayed, [[350, "1"], [500, "2"]]);
});

test("a failed count request still drains the queued refresh", async () => {
	const ui = setup();
	ui.advance(1000);
	ui.realtime.aki_unread_drafts_changed();
	ui.advance(4000);
	assert.deepEqual(ui.calls, [1000]);
	await ui.finishRequest(new Error("connection lost"));
	assert.deepEqual(ui.calls, [1000, 4000]);
	ui.advance(4100);
	await ui.finishRequest(3);
	assert.deepEqual(ui.displayed, [[4100, "3"]]);
});
