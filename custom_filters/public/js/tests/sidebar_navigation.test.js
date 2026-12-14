const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "../sidebar_navigation.js"), "utf8");
const link = (link_type, link_to, label = link_to) => ({type: "Link", link_type, link_to, label});
const fixture = () => ({
	"基础资料": {label: "基础资料", app: "client_akivision", items: [link("DocType", "Item", "物料表"), link("DocType", "Customer", "客户")]},
	home: {label: "Home", app: "erpnext", items: [link("DocType", "Item", "物料")]},
	stock: {label: "Stock", app: "erpnext", items: [link("URL", "/app/item?item_view=stock"), link("DocType", "Bin")]},
	buying: {label: "Buying", app: "erpnext", items: [link("URL", "/app/item?item_view=purchase")]},
	selling: {label: "Selling", app: "erpnext", items: [link("DocType", "Customer", "客户")]},
});

function environment({storage = new Map(), sidebars = fixture(), user = "qa-a", site = "qa.localhost",
	route = ["List", "Item", "List"], url = "http://qa.test/desk/item", unavailable = false, embedded = false} = {}) {
	class Sidebar {
		resolve_sidebar() { return "Home"; }
		store_last_show_sidebar_for_item() { throw new Error("Legacy writer must be replaced"); }
		get_workspace_sidebars(entity) { return Object.values(sidebars).filter(sidebar => sidebar.items.some(item => item.link_to === entity)).map(sidebar => sidebar.label); }
		filter_sidebars_from_app(candidates, app) { return candidates.filter(title => sidebars[title.toLowerCase()].app === app); }
		resolve_module_sidebar(module) { return sidebars[module.toLowerCase()] ? module : null; }
	}
	const frappe = {ui: {Sidebar}, boot: {sitename: site, workspace_sidebar_item: sidebars,
		module_app: {stock: "erpnext", selling: "erpnext"}}, session: {user}, get_route: () => route};
	const context = {frappe, URL, location: new URL(url), localStorage: {
		getItem(key) { if (unavailable) throw new Error("Storage denied"); return storage.get(key) || null; },
		setItem(key, value) { if (unavailable) throw new Error("Storage denied"); storage.set(key, value); },
	}};
	context.window = {
		...context,
		frameElement: embedded ? { hasAttribute: name => name === "data-frappe-embedded-desk" } : null,
	};
	vm.runInNewContext(source, context);
	return {sidebar: new Sidebar(), frappe, storage, sidebars,
		key: `custom_filters:sidebar_routes:v1:${site}:${user}`};
}

let checks = 0;
function test(name, run) { run(); checks++; console.log("PASS " + name); }

test("Save and reload use the internal DocType identity without an active DOM item", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料";
	first.sidebar.store_last_show_sidebar_for_item();
	assert.equal(JSON.parse(first.storage.get(first.key))[JSON.stringify(["DocType", "Item"])], "基础资料");
	const reload = environment({storage: first.storage});
	assert.equal(reload.sidebar.resolve_sidebar("Item", "Stock"), "基础资料");
});

test("Latest choice replaces earlier choices while other route memories survive", () => {
	const first = environment(); first.sidebar.sidebar_title = "Home";
	first.sidebar.store_last_show_sidebar_for_item();
	first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	const customer = environment({storage: first.storage, route: ["List", "Customer", "List"], url: "http://qa.test/desk/customer"});
	customer.sidebar.sidebar_title = "Selling"; customer.sidebar.store_last_show_sidebar_for_item();
	const choices = JSON.parse(first.storage.get(first.key));
	assert.equal(choices[JSON.stringify(["DocType", "Item"])], "基础资料");
	assert.equal(choices[JSON.stringify(["DocType", "Customer"])], "Selling");
});

test("Language changes do not invalidate the saved route identity", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	const sidebars = fixture(); sidebars["基础资料"].items[0].label = "Material Master";
	assert.equal(environment({storage: first.storage, sidebars}).sidebar.resolve_sidebar("Item", "Stock"), "基础资料");
});

test("New memories are isolated between users and sites", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	assert.equal(environment({storage: first.storage, user: "qa-b"}).sidebar.resolve_sidebar("Item", "Stock"), "Home");
	assert.equal(environment({storage: first.storage, site: "other.localhost"}).sidebar.resolve_sidebar("Item", "Stock"), "Home");
});

test("An embedded Desk cannot replace the outer Desk sidebar memory", () => {
	const top = environment();
	top.sidebar.sidebar_title = "基础资料";
	top.sidebar.store_last_show_sidebar_for_item();
	const original = top.storage.get(top.key);
	const inner = environment({ storage: top.storage, embedded: true });
	assert.equal(inner.sidebar.resolve_sidebar("Item", "Stock"), "Home");
	inner.sidebar.sidebar_title = "Home";
	inner.sidebar.store_last_show_sidebar_for_item();
	assert.equal(top.storage.get(top.key), original);
});

test("Removed or no longer permitted sidebars cannot be restored", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	const sidebars = fixture(); delete sidebars["基础资料"];
	assert.equal(environment({storage: first.storage, sidebars}).sidebar.resolve_sidebar("Item", "Stock"), "Home");
});

test("A visible sidebar without a matching route is also rejected", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	const sidebars = fixture(); sidebars["基础资料"].items = [link("DocType", "Customer")];
	assert.equal(environment({storage: first.storage, sidebars}).sidebar.resolve_sidebar("Item", "Stock"), "Home");
});

test("Unowned legacy choices cannot migrate into any user's or site's preferences", () => {
	const legacy = JSON.stringify({Item: ["基础资料"], "物料表": ["Home", "基础资料"]});
	const storage = new Map([["sidebar_item_map", legacy]]);
	for (const scope of [{user: "qa-a"}, {user: "qa-b"}, {site: "other.localhost"}]) {
		const env = environment({storage, ...scope});
		assert.equal(env.sidebar.resolve_sidebar("Item", "Stock"), "Home");
		assert.equal(JSON.parse(storage.get(env.key))[JSON.stringify(["DocType", "Item"])], "Home");
	}
	assert.equal(storage.get("sidebar_item_map"), legacy);
});

test("App filtering falls back to the native module instead of an unrelated app", () => {
	const sidebars = fixture(); sidebars.home.items = [];
	const env = environment({sidebars});
	assert.equal(env.sidebar.resolve_sidebar("Item", "Stock"), "Stock");
});

test("A missing native module does not fall back to another app's candidate", () => {
	const sidebars = fixture(); sidebars.home.items = []; delete sidebars.stock;
	const env = environment({sidebars});
	assert.equal(env.sidebar.resolve_sidebar("Item", "Stock") || null, null);
});

test("A module with no app mapping still uses the native module fallback", () => {
	const sidebars = fixture();
	sidebars.operations = {label: "Operations", app: "other_app", items: [link("Workspace", "Operations")]};
	const env = environment({sidebars});
	assert.equal(env.sidebar.resolve_sidebar("Item", "Operations"), "Operations");
});

test("Malformed and unavailable storage do not interrupt navigation", () => {
	const storage = new Map([["sidebar_item_map", "broken"]]);
	const env = environment({storage}); storage.set(env.key, "[]");
	assert.equal(env.sidebar.resolve_sidebar("Item", "Stock"), "Home");
	assert.equal(environment({unavailable: true}).sidebar.resolve_sidebar("Item", "Stock"), "Home");
});

test("Form and named report views use the same Item identity", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	for (const route of [["Form", "Item", "ITEM-A"], ["List", "Item", "Report", "Saved Report"]]) {
		assert.equal(environment({storage: first.storage, route}).sidebar.resolve_sidebar(route[0], "Stock"), "基础资料");
	}
});

test("Stock URL routes retain their sidebar and respect item_view", () => {
	const stock = environment({url: "http://qa.test/desk/item?item_view=stock"});
	stock.sidebar.sidebar_title = "Stock"; stock.sidebar.store_last_show_sidebar_for_item();
	assert.equal(environment({storage: stock.storage, url: "http://qa.test/desk/item?item_view=stock"})
		.sidebar.resolve_sidebar("Item", "Stock"), "Stock");
	assert.equal(environment({storage: stock.storage}).sidebar.resolve_sidebar("Item", "Stock"), "Stock");
	assert.notEqual(environment({storage: stock.storage, url: "http://qa.test/desk/item?item_view=purchase"})
		.sidebar.resolve_sidebar("Item", "Stock"), "Stock");
});

test("An explicit module switch takes precedence over the earlier saved choice", () => {
	const first = environment(); first.sidebar.sidebar_title = "基础资料"; first.sidebar.store_last_show_sidebar_for_item();
	const switched = environment({storage: first.storage}); switched.sidebar.sidebar_title = "Home";
	assert.equal(switched.sidebar.resolve_sidebar("Item", "Stock"), "Home");
	assert.equal(environment({storage: first.storage}).sidebar.resolve_sidebar("Item", "Stock"), "Home");
});

test("A route view supplies the default and the links used for remembering the sidebar", () => {
	const sidebars = fixture();
	const user = link("DocType", "User");
	sidebars.users = {label: "Users", app: "frappe", items: [user]};
	sidebars.organization = {label: "Organization", app: "erpnext", items: [user]};
	const env = environment({sidebars, route: ["List", "User", "List"], url: "http://qa.test/desk/user"});
	const identity = JSON.stringify(["DocType", "User"]);
	env.storage.set(env.key, JSON.stringify({[identity]: "Users"}));
	env.sidebar.get_sidebar_route_view = () => ({
		preferred: "基础资料",
		sidebars: {
			...sidebars,
			"基础资料": {...sidebars["基础资料"], items: [user]},
			users: {...sidebars.users, items: []},
		},
	});
	assert.equal(env.sidebar.resolve_sidebar("User", "Core"), "基础资料");
	assert.equal(JSON.parse(env.storage.get(env.key))[identity], "基础资料");

	env.sidebar.sidebar_title = "Users";
	env.sidebar.store_last_show_sidebar_for_item();
	assert.equal(JSON.parse(env.storage.get(env.key))[identity], "基础资料");

	env.sidebar.sidebar_title = "Organization";
	env.sidebar.store_last_show_sidebar_for_item();
	env.sidebar.sidebar_title = "";
	assert.equal(env.sidebar.resolve_sidebar("User", "Core"), "Organization");
});

test("An Item form inherits the recently selected Stock URL context", () => {
	const stock = environment({url: "http://qa.test/desk/item?item_view=stock"});
	stock.sidebar.sidebar_title = "Stock"; stock.sidebar.store_last_show_sidebar_for_item();
	const form = environment({storage: stock.storage, route: ["Form", "Item", "ITEM-A"],
		url: "http://qa.test/desk/item/ITEM-A"});
	assert.equal(form.sidebar.resolve_sidebar("Item", "Stock"), "Stock");
});

test("Storage remains bounded as different entities are visited", () => {
	const env = environment();
	const choices = Object.fromEntries(Array.from({length: 150}, (_, i) => [JSON.stringify(["DocType", "D" + i]), "Home"]));
	env.storage.set(env.key, JSON.stringify(choices));
	env.sidebar.sidebar_title = "基础资料"; env.sidebar.store_last_show_sidebar_for_item();
	assert.equal(Object.keys(JSON.parse(env.storage.get(env.key))).length, 128);
});

test("A generic Desk URL cannot claim arbitrary document forms", () => {
	const sidebars = fixture(); sidebars.home.items = [link("URL", "/desk")];
	const form = environment({sidebars, route: ["Form", "Item", "ITEM-A"], url: "http://qa.test/desk/item/ITEM-A"});
	form.sidebar.sidebar_title = "Home"; form.sidebar.store_last_show_sidebar_for_item();
	assert.equal(form.storage.has(form.key), false);
});

console.log(`SIDEBAR_NAVIGATION_CHECK=OK; checks=${checks}`);
