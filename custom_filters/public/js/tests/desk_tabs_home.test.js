const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const script = readFileSync(require.resolve("../desk_tabs.js"), "utf8");
const items = ["List", "Item", "List"];
const work = ["List", "Work Order", "List"];

function desk({home, current = items, saved = [], migration = 2, sessionUser = "qa", bootUser} = {}) {
	const navigations = [];
	const storageKeys = [];
	const noop = () => {};
	const node = () => ({
		dataset: {}, style: {}, classList: {add: noop, remove: noop},
		addEventListener: noop, appendChild: noop, insertBefore: noop, setAttribute: noop,
		replaceChildren: noop, querySelector: () => null,
	});
	const document = {
		...node(), body: node(), getElementById: () => null, createElement: node, createDocumentFragment: node,
	};
	const frappe = {
		get_route: () => current, router: {on: noop}, session: {user: sessionUser}, boot: {user: {name: bootUser}},
		utils: {debounce: fn => fn}, set_route: parts => navigations.push(parts.join("/")),
	};
	const window = {
		frappe, location: {host: "qa.localhost"}, addEventListener: noop, requestAnimationFrame: noop,
		setTimeout: noop, clearTimeout: noop, matchMedia: () => ({matches: true}),
	};
	if (home) window.custom_filters_open_desk_home = () => navigations.push(home.join("/"));
	const localStorage = {
		getItem(key) {
			storageKeys.push(key);
			return JSON.stringify({
				version: 1, auto_pin_migration_version: migration, active_route_key: "desktop",
				tabs: saved.map(route => ({route, route_key: route.join("/"), pinned: true})),
			});
		},
		setItem(key) { storageKeys.push(key); },
	};
	vm.runInNewContext(script, {window, document, frappe, localStorage});
	const tabs = window.CustomFiltersDeskTabs;
	return {
		tabs, navigations, storageKeys, session: frappe.session, keys: () => Array.from(tabs.state.tabs, t => t.route_key),
		go(route) { current = route; tabs.on_route_change(); },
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
