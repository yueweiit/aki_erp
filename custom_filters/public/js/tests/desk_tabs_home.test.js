const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(require.resolve("../desk_tabs.js"), "utf8");
const items = ["List", "Item", "List"];
const work = ["List", "Work Order", "List"];

function desk({home, isHome, resolve, current = items, saved = [], migration = 2, sessionUser = "qa", bootUser,
	stored, getDoc, form, debounce = fn => fn} = {}) {
	const navigations = [];
	const storageKeys = [];
	let ajaxSend;
	const noop = () => {};
	const node = () => ({
		dataset: {}, style: {}, children: [], classList: {add: noop, remove: noop},
		addEventListener: noop, appendChild(child) { this.children.push(child); }, insertBefore: noop, setAttribute: noop,
		replaceChildren() { this.children = []; }, querySelector: () => null,
	});
	const document = {
		...node(), body: node(), getElementById: () => null, createElement: node, createDocumentFragment: node,
	};
	const frappe = {
		get_route: () => current, router: {on: noop}, session: {user: sessionUser}, boot: {user: {name: bootUser}},
		utils: {debounce}, set_route: parts => navigations.push(parts.join("/")),
		model: {new_names: {}}, get_doc: getDoc,
	};
	const window = {
		frappe, location: new URL("https://qa.localhost/desk"), addEventListener: noop, requestAnimationFrame: noop,
		jQuery: () => ({on(event, fn) { if (event.startsWith("ajaxSend.")) ajaxSend = fn; }}),
		setTimeout: noop, clearTimeout: noop, matchMedia: () => ({matches: true}),
	};
	if (home) window.custom_filters_open_desk_home = () => navigations.push(home.join("/"));
	window.custom_filters_is_desk_home = isHome;
	window.custom_filters_resolve_desk_tab_route = resolve;
	window.cur_frm = form;
	const localStorage = {
		getItem(key) {
			storageKeys.push(key);
			return JSON.stringify(stored || {
				version: 1, auto_pin_migration_version: migration, active_route_key: "desktop",
				tabs: saved.map(route => ({route, route_key: route.join("/"), pinned: true})),
			});
		},
		setItem(key, value) { storageKeys.push(key); stored = JSON.parse(value); },
	};
	vm.runInNewContext(script, {window, document, frappe, localStorage, cur_frm: form, URL, queueMicrotask});
	const tabs = window.CustomFiltersDeskTabs;
	return {
		tabs, navigations, storageKeys, frappe, window, session: frappe.session, stored: () => stored,
		keys: () => Array.from(tabs.state.tabs, t => t.route_key),
		go(route) { current = route; tabs.on_route_change(); },
		request(doctype, name, method = "getdoc") {
			const params = new URLSearchParams({doctype, name});
			const url = "/api/method/frappe.desk.form.load." + method + "?" + params;
			const xhr = {always(fn) { this.complete = fn; }, fail(fn) { this.error = fn; }};
			ajaxSend({}, xhr, {type: "GET", url});
			return async (status, data, onhide) => {
				Object.assign(xhr, {status, responseJSON: data});
				if (status !== 200) xhr.error?.();
				xhr.complete?.();
				// request.js installs the native reroute after our ajaxSend callback.
				if (onhide) frappe.msg_dialog = {display: false, is_visible: true, custom_onhide: onhide};
				await Promise.resolve();
			};
		},
	};
}

test("restoring before Desk sets the session user reads the same account that later saves tabs", () => {
	const d = desk({home: work, sessionUser: "Guest", bootUser: "qa-user"});
	d.session.user = "qa-user";
	d.tabs.persist();
	const key = "custom_filters:desk_tabs:v1:qa.localhost:qa-user";
	assert.ok(d.storageKeys.length >= 2);
	assert.ok(d.storageKeys.every(stored => stored === key));
	assert.equal(desk().storageKeys[0], "custom_filters:desk_tabs:v1:qa.localhost:qa");
});

test("the app home replaces even a pinned legacy desktop, preserving business tabs", () => {
	const d = desk({home: work, saved: [["desktop"], work]});
	assert.deepEqual(d.keys(), [work.join("/"), items.join("/")]);
	d.go(["desktop"]);
	assert.equal(d.tabs.state.active_route_key, null);
	d.go(items);
	assert.equal(d.tabs.state.active_route_key, items.join("/"));
	assert.equal(d.tabs.state.tabs[0].pinned, true);
});

test("the old automatic pin is migrated before the desktop tab is discarded", () => {
	const saved = [["desktop"], work];
	const d = desk({home: work, saved, migration: 1});
	assert.deepEqual(d.keys(), [work.join("/"), items.join("/")]);
	assert.equal(d.tabs.state.tabs[0].pinned, true);
	const noDesktop = desk({home: work, saved: [work, items], migration: 1});
	assert.deepEqual(Array.from(noDesktop.tabs.state.tabs, tab => tab.pinned), [false, true]);
	const native = desk({saved, migration: 1});
	assert.deepEqual(Array.from(native.tabs.state.tabs, tab => tab.pinned), [false, true, false]);
});

test("closing the last tab or all tabs renders the actual home route exactly once", async () => {
	const d = desk({home: work, current: work});
	await d.tabs.close_tab(work.join("/"));
	assert.deepEqual(d.keys(), []);
	d.go(work);
	assert.deepEqual(d.keys(), [work.join("/")]);
	d.go(items);
	await d.tabs.close_tabs(d.keys());
	assert.deepEqual(d.keys(), []);
	d.go(work);
	assert.deepEqual(d.navigations, [work.join("/"), work.join("/")]);
	assert.deepEqual(d.keys(), [work.join("/")]);
});

test("without an app home the native desktop tab remains the fallback", async () => {
	const d = desk();
	await d.tabs.close_tab(items.join("/"));
	assert.deepEqual(d.navigations, ["desktop"]);
	assert.deepEqual(d.keys(), ["desktop"]);
	assert.deepEqual(desk({current: ["desktop"], saved: [["desktop"]]}).keys(), ["desktop"]);
});

const orders = ["List", "Sales Order", "List"];
const home = {home: orders, isHome: route => route.join("/") === orders.join("/")};

test("only a sole job home has no close button, middle-click or close menu action", async () => {
	const d = desk({...home, current: orders});
	const key = orders.join("/");
	const closeButton = () => d.tabs.make_tab_element(d.tabs.find_tab(key)).children
		.some(child => child.className === "custom-filters-desk-tab-close");
	assert.equal(closeButton(), false);
	d.tabs.open_menu(key, 0, 0);
	assert.equal(d.tabs.menu.children.find(item => item.dataset.action === "close").disabled, true);
	assert.equal(await d.tabs.close_tab(key), false);
	await d.tabs.handle_menu_action(key, "close_all");
	assert.deepEqual(d.navigations, []);
	d.go(items);
	assert.equal(closeButton(), true);
	assert.equal(await d.tabs.close_tab(key), true);
	assert.deepEqual(d.keys(), [items.join("/")]);
	assert.deepEqual(d.navigations, []);
	await d.tabs.close_tab(items.join("/"));
	assert.deepEqual(d.navigations, [key]);
	d.go(orders);
	assert.equal(closeButton(), false);
	d.go(items);
	d.go(orders);
	await d.tabs.handle_menu_action(key, "close_all");
	assert.deepEqual(d.navigations, [key]);
	assert.deepEqual(d.keys(), [key]);
});

test("ten restores merge aliases, preserve a manual pin and keep distinct views and document IDs", () => {
	const report = ["List", "Sales Order", "Report"];
	const first = ["Form", "Sales Order", "PO/13%"];
	const second = ["Form", "Sales Order", "PO/14%"];
	const records = [orders.slice(0, 2), orders, orders, report, first, second, ["Form", "Sales Order", "new-so-old"]];
	let stored = {version: 1, auto_pin_migration_version: 2, active_route_key: "List/Sales Order",
		tabs: records.map((route, i) => ({route, route_key: route.join("/"), title: "Same", pinned: i === 1, last_accessed: i + 1}))};
	stored.tabs.push(null, {route: []}, {route: [false]}, {route: ["logout"]});
	for (let i = 0; i < 10; i++) {
		const d = desk({stored, current: orders});
		assert.deepEqual(d.keys(), [orders, report, first, second].map(route => route.join("/")));
		assert.equal(d.tabs.state.tabs[0].pinned, true);
		assert.equal(d.tabs.state.active_route_key, orders.join("/"));
		d.go(orders.slice(0, 2));
		stored = d.stored();
		assert.equal(stored.tabs.length, 4);
	}
});

test("a revoked neighbor is discarded and the next accessible tab opens without bouncing home", async () => {
	const resolve = route => route[1] === "Work Order" ? null : route;
	const d = desk({...home, current: orders, resolve, saved: [items, work], migration: 2});
	assert.deepEqual(d.keys(), [items.join("/"), orders.join("/")]);
	await d.tabs.close_tab(orders.join("/"));
	assert.deepEqual(d.navigations, [items.join("/")]);
	d.go(items);
	assert.deepEqual(desk({...home, resolve, stored: d.stored()}).keys(), [items.join("/")]);
	const only = desk({...home, current: orders, resolve, saved: [work]});
	assert.equal(await only.tabs.close_tab(orders.join("/")), false);
	assert.deepEqual(only.navigations, []);
});

test("old workspace redirects merge before rendering and keep the newer real pin", () => {
	const report = ["query-report", "Realtime Inventory"];
	const d = desk({...home, current: report, saved: [work, ["Workspaces", "Stock"], report], migration: 1,
		resolve: route => route[1] === "Work Order" ? null : route[1] === "Stock" ? report : route});
	assert.deepEqual(d.keys(), [report.join("/")]);
	assert.equal(d.stored().tabs[0].pinned, true);
});

test("a redirect back to the closed route restores one active tab even on a repeated route event", async () => {
	const d = desk({...home, current: orders, saved: [work]});
	await d.tabs.close_tab(orders.join("/"));
	assert.deepEqual(d.navigations, [work.join("/")]);
	d.go(orders);
	d.go(orders);
	assert.deepEqual(d.keys(), [work.join("/"), orders.join("/")]);
	assert.equal(d.stored().active_route_key, orders.join("/"));
});

test("bulk closing across the current index finds a survivor and writes before the animation finishes", async () => {
	const d = desk({...home, current: items, debounce: () => () => {}});
	d.go(work);
	d.go(orders);
	d.go(["project-workbench"]);
	let finish;
	d.tabs.animate_tabs_out = () => new Promise(resolve => { finish = resolve; });
	const done = d.tabs.close_tabs(d.keys().slice(1));
	await Promise.resolve();
	assert.deepEqual(d.navigations, [items.join("/")]);
	assert.deepEqual(d.stored().tabs.map(tab => tab.route_key), [items.join("/")]);
	finish();
	await done;
	d.go(items);
	assert.deepEqual(d.keys(), [items.join("/")]);
});

test("quick successive closes wait for the actual current tab", async () => {
	const d = desk({...home, current: items});
	d.go(work);
	d.go(orders);
	await d.tabs.close_tab(orders.join("/"));
	const again = d.tabs.close_tab(work.join("/"));
	assert.deepEqual(d.navigations, [work.join("/")]);
	d.go(work);
	await again;
	assert.deepEqual(d.navigations, [work.join("/"), items.join("/")]);
	d.go(items);
	assert.deepEqual(d.keys(), [items.join("/")]);
	assert.equal(d.stored().active_route_key, items.join("/"));
});

test("a slow metadata load cannot reinsert the just-closed tab when the URL already changed", async () => {
	const d = desk({current: items, saved: [orders, work]});
	let timeout;
	d.window.setTimeout = fn => { timeout = fn; };
	d.frappe.set_route = () => { d.window.location.pathname = "/desk/work-order"; };
	await d.tabs.close_tab(items.join("/"));
	timeout();
	assert.deepEqual(d.keys(), [orders.join("/"), work.join("/")]);
	d.go(work);
	assert.equal(d.stored().active_route_key, work.join("/"));
});

test("a permission revoked during a visit is skipped when closing the active tab", async () => {
	let revoked = false;
	const d = desk({current: orders, saved: [items, work],
		resolve: route => revoked && route[1] === "Work Order" ? null : route});
	revoked = true;
	await d.tabs.close_tab(orders.join("/"));
	assert.deepEqual(d.navigations, [items.join("/")]);
	assert.deepEqual(d.keys(), [items.join("/")]);
});

test("a second close still waits after three seconds and closes the late destination exactly once", async () => {
	const d = desk({...home, current: work});
	d.go(orders);
	let timeout;
	d.window.setTimeout = fn => { timeout = fn; };
	await d.tabs.close_tab(orders.join("/"));
	d.window.location.pathname = "/desk/work-order";
	const again = d.tabs.close_tab(work.join("/"));
	timeout();
	await Promise.resolve();
	assert.deepEqual(d.keys(), [work.join("/")]);
	d.go(work);
	await again;
	assert.deepEqual(d.navigations, [work.join("/"), orders.join("/")]);
	d.go(orders);
	assert.deepEqual(d.stored().tabs.map(tab => tab.route_key), [orders.join("/")]);
});

test("only a matching failed metadata request releases a stalled navigation", async () => {
	const d = desk({current: items, saved: [work]});
	d.window.location.pathname = "/desk/item";
	d.window.history = {replaceState(_state, _title, url) { d.window.location.href = url; }};
	let timeout;
	d.window.setTimeout = fn => { timeout = fn; };
	await d.tabs.close_tab(items.join("/"));
	d.window.location.pathname = "/desk/work-order";
	const failed = d.request("Work Order", "", "getdoctype");
	timeout();
	await d.request("Customer", "", "getdoctype")(500);
	assert.ok(d.tabs.navigation);
	await failed(500);
	assert.equal(d.tabs.navigation, null);
	assert.equal(d.window.location.pathname, "/desk/item");
	assert.equal(d.stored().active_route_key, items.join("/"));
	assert.ok(d.tabs.find_tab(work.join("/")));
});

const denied = {exc_type: "PermissionError", _error_message: "Not permitted"};
const restricted = ["Form", "Sales Order", "订单/13% + 1"];

test("a denied pinned order is removed before dismissing the warning, without reopening the closed list", async () => {
	const d = desk({...home, current: orders, saved: [items, restricted]});
	await d.tabs.close_tab(orders.join("/"));
	d.go(restricted);
	d.frappe.route_flags = {};
	d.frappe.msg_dialog = {display: false};
	await d.request(...restricted.slice(1))(403, denied, assert.fail);
	assert.deepEqual(d.stored().tabs.map(tab => tab.route_key), [items.join("/")]);
	assert.deepEqual(d.navigations, [restricted.join("/")]);
	d.frappe.msg_dialog.custom_onhide();
	assert.equal(d.frappe.route_flags.replace_route, true);
	assert.deepEqual(d.navigations, [restricted.join("/"), items.join("/")]);
	d.go(items);
	assert.deepEqual(desk({stored: d.stored()}).keys(), [items.join("/")]);
});

test("a first-use denial before rendering returns home even without a previous dialog", async () => {
	const d = desk({...home, current: restricted});
	d.tabs.state.tabs = [];
	d.tabs.route_frame = 12;
	d.window.cancelAnimationFrame = id => assert.equal(id, 12);
	await d.request(...restricted.slice(1))(403, denied);
	assert.equal(d.tabs.route_frame, null);
	assert.deepEqual(d.navigations, [orders.join("/")]);
	d.go(orders);
	assert.deepEqual(d.keys(), [orders.join("/")]);
});

test("an old denial cannot reroute a newer visit or remove a freshly loaded record", async () => {
	const d = desk({...home, current: restricted});
	const delayed = d.request(...restricted.slice(1));
	d.go(items);
	await delayed(403, denied, assert.fail);
	assert.equal(d.frappe.msg_dialog.custom_onhide, undefined);
	assert.equal(d.stored().active_route_key, items.join("/"));
	d.go(restricted);
	const old = d.request(...restricted.slice(1));
	await d.request(...restricted.slice(1))(200, {});
	await old(403, denied, assert.fail);
	assert.equal(d.frappe.msg_dialog.custom_onhide, undefined);
	assert.equal(d.stored().active_route_key, restricted.join("/"));
	assert.deepEqual(d.navigations, []);
});

test("other requests, session expiry and temporary errors do not discard a form", async () => {
	const d = desk({...home, current: restricted});
	for (const status of [0, 401, 404, 500]) await d.request(...restricted.slice(1))(status, denied);
	await d.request("Customer", restricted[2])(403, denied);
	await d.request(restricted[1], "other")(403, denied);
	await d.request(...restricted.slice(1), "getdocinfo")(403, denied);
	await d.request(...restricted.slice(1))(403, {...denied, exc_type: "CSRFTokenError"});
	await d.request(...restricted.slice(1))(403, {});
	d.session.user = "Guest";
	await d.request(...restricted.slice(1))(403, denied);
	assert.deepEqual(d.keys(), [restricted.join("/")]);
	assert.deepEqual(d.navigations, []);
});

test("a failed reload while editing does not automatically discard unsaved changes", async () => {
	const form = {doctype: restricted[1], docname: restricted[2], is_dirty: () => true};
	const d = desk({...home, current: restricted, form});
	await d.request(...restricted.slice(1))(403, denied, assert.fail);
	assert.equal(d.frappe.msg_dialog.custom_onhide, undefined);
	assert.deepEqual(d.keys(), [restricted.join("/")]);
	assert.deepEqual(d.navigations, []);
});

test("a rejected navigation releases the lock and keeps the active route consistent", async () => {
	const d = desk({current: items, saved: [work]});
	d.frappe.set_route = () => Promise.reject(new Error("navigation failed"));
	await d.tabs.close_tab(items.join("/"));
	assert.equal(d.tabs.navigation, null);
	assert.equal(d.stored().active_route_key, items.join("/"));
	assert.deepEqual(d.keys(), [work.join("/"), items.join("/")]);
});

test("a stale new URL is replaced once, and only the saved draft is renamed", () => {
	const form = name => ["Form", "Customer", name];
	const getDoc = (_, name) => name === "new-customer-old" ? null : {name, __islocal: name.startsWith("new-customer-")};
	const d = desk({current: form("new-customer-old"), getDoc});
	d.go(form("new-customer-1"));
	d.go(form("new-customer-2"));
	assert.deepEqual(d.stored().tabs, []);
	assert.equal(d.stored().active_route_key, null);
	d.go(form("C-1"));
	assert.deepEqual(d.keys(), ["Form/Customer/new-customer-1", "Form/Customer/new-customer-2", "Form/Customer/C-1"]);
	d.tabs.find_tab("Form/Customer/new-customer-2").pinned = true;
	d.frappe.model.new_names["new-customer-2"] = "C-2";
	d.go(form("C-2"));
	assert.deepEqual(d.keys(), ["Form/Customer/new-customer-1", "Form/Customer/C-2", "Form/Customer/C-1"]);
	assert.equal(d.tabs.find_tab("Form/Customer/C-2").pinned, true);
	assert.equal(d.stored().active_route_key, "Form/Customer/C-2");
});

test("cancelling the unsaved form prompt preserves the current tab and storage", async () => {
	const form = {doctype: "Item", docname: "FG-1", is_dirty: () => true};
	const d = desk({...home, current: ["Form", form.doctype, form.docname], form});
	const before = d.stored();
	d.frappe.confirm = (_message, _ok, cancel) => cancel();
	assert.equal(await d.tabs.close_tabs(d.keys()), false);
	assert.deepEqual(d.stored(), before);
	assert.deepEqual(d.navigations, []);
});

test("saved new-* IDs survive cold and warm loads, including a name shaped like a local ID", async () => {
	for (const name of ["new-retail-01", "new-customer-abcdefghij"]) {
		const current = ["Form", "Customer", name];
		let doc;
		const d = desk({current, getDoc: () => doc});
		if (name === "new-retail-01") assert.equal(d.stored().active_route_key, current.join("/"));
		doc = {name, __islocal: 0};
		await d.request("Customer", name)(200, {docs: [doc]});
		d.go(items);
		d.go(current);
		assert.equal(d.stored().active_route_key, current.join("/"));
		const restored = desk({current: items, stored: d.stored()});
		assert.deepEqual(restored.keys(), [current.join("/"), items.join("/")]);
		assert.equal(restored.stored().tabs[0].title, name);
		assert.equal(restored.stored().tabs[0].type, "form");
	}
});

test("legacy form_new records recover real business IDs and drop expired generated IDs", () => {
	const stored = {version: 1, auto_pin_migration_version: 2, tabs: ["new-retail-01", "new-customer-abcdefghij"]
		.map(name => ({type: "form_new", title: "New Customer", route: ["Form", "Customer", name], pinned: true}))};
	const d = desk({stored, current: items});
	assert.deepEqual(d.keys(), ["Form/Customer/new-retail-01", items.join("/")]);
	assert.equal(d.stored().tabs[0].title, "new-retail-01");
	assert.equal(d.stored().tabs[0].pinned, true);
});
