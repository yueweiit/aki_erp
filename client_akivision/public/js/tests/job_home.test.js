const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../job_home.js"), "utf8");
const production = {kind: "DocType", entity: "Work Order", sidebar: "Manufacturing", view: "actionable"};

function visit({path = "/desk", target = production, storage = {}, embedded = false, setup = true} = {}) {
	const callbacks = {}, routes = [], sidebars = [], client_akivision = {job_home: {}};
	const window = {};
	window.self = window;
	window.top = embedded ? {} : window;
	let route = [];
	const frappe = {
		boot: {setup_complete: setup, aki_job_home: {jobs: [], target}},
		provide() {},
		app: {sidebar: {sidebar_title: "Stock", setup: title => sidebars.push(title)}},
		router: {
			on: (event, cb) => { callbacks[event] = cb; },
			make_url: parts => "/desk/" + parts.join("/"),
			slug: name => name.toLowerCase().replaceAll(" ", "-"),
		},
		get_route: () => route,
		set_route: path => routes.push(path),
	};
	function element() {
		return {
			length: 1,
			on(event, cb) { callbacks[event] = cb; },
			is() { return true; },
			children() { return this; }, first() { return this; }, remove() {},
			prependTo() { return this; }, appendTo() { return this; },
			text() { return this; }, prop() { return this; },
		};
	}
	vm.runInNewContext(script, {
		frappe, window, client_akivision, document: {},
		location: new URL(path, "https://aki.example.test"),
		history: {replaceState: (_state, _title, url) => routes.push(url)},
		localStorage: {getItem: key => storage[key]},
		$: element, __: s => s,
	});
	return {
		routes, sidebars, take: client_akivision.job_home.take_view, home: frappe.boot.aki_job_home,
		switchToLast(response) {
			frappe.xcall = async () => response;
			callbacks["desktop_screen.akiJobHome"](null, {desktop: {wrapper: element()}});
			return callbacks.click();
		},
		change(...parts) {
			route = parts;
			callbacks.change?.();
		},
	};
}

test("job switches use the server's current login default when an admin pins or unpins a job", async () => {
	const flow = visit({path: "/desk/desktop"});
	const work = {...production, profile: "AKI Production"};
	const stock = {profile: "AKI Warehouse", entity: "Bin", kind: "DocType", sidebar: "Stock"};
	const jobs = [work, stock];
	Object.assign(flow.home, {jobs, target: stock, pinned: false});
	await flow.switchToLast({...stock, home: {jobs, target: work, pinned: true}});
	assert.equal(flow.home.target.profile, work.profile);
	assert.equal(flow.home.pinned, true);
	await flow.switchToLast({...stock, home: {jobs, target: stock, pinned: false}});
	assert.equal(flow.home.target.profile, stock.profile);
	assert.equal(flow.home.pinned, false);
	assert.deepEqual(flow.routes, ["bin", "bin"]);
});

test("the initial Desk URL is replaced once without filter parameters", () => {
	const flow = visit();
	assert.deepEqual(flow.routes, ["/desk/work-order"]);
	flow.change("List", "Work Order", "List");
	assert.deepEqual(flow.sidebars, ["Manufacturing"]);
	assert.equal(flow.take("Sales Order", "pending"), false);
	assert.equal(flow.take("Work Order", "actionable"), true);
	assert.equal(flow.take("Work Order", "actionable"), false);
	flow.change("desktop");
	flow.change("List", "Work Order", "List");
	assert.deepEqual(flow.routes, ["/desk/work-order"]);
	assert.deepEqual(flow.sidebars, ["Manufacturing"]);
});

test("restored sessions, links, filters, setup and embedded forms keep their destination", () => {
	for (const options of [
		{path: "/desk/desktop"}, {path: "/desk/sales-order/SO-1"}, {path: "/desk/work-order"},
		{path: "/desk/work-order?status=Draft"}, {path: "/desk?redirect-to=/desk/item"},
		{path: "/desk#Form/Sales Order/SO-1"}, {path: "/desk/setup-wizard/0"},
		{storage: {session_last_route: "work-order"}}, {storage: {route_options: '{"name":"ORD"}'}},
		{setup: false}, {embedded: true},
	]) {
		const flow = visit(options);
		flow.change("List", "Work Order", "List");
		assert.deepEqual(flow.routes, []);
		assert.deepEqual(flow.sidebars, []);
		assert.ok(!flow.take?.("Work Order", "actionable"));
	}
});

test("interrupted navigation does not apply the initial view to a later visit", () => {
	const flow = visit();
	flow.change("List", "Item", "List");
	flow.change("List", "Work Order", "List");
	assert.equal(flow.take("Work Order", "actionable"), false);
	assert.deepEqual(flow.sidebars, []);
});

test("a dashboard opens as a Page and an unresolved choice opens the desktop", () => {
	const flow = visit({path: "/desk/", target: {
		kind: "Page", entity: "operations-kpi-dashboard", sidebar: "KPI Dashboard",
	}});
	assert.deepEqual(flow.routes, ["/desk/operations-kpi-dashboard"]);
	flow.change("operations-kpi-dashboard");
	assert.deepEqual(flow.sidebars, ["KPI Dashboard"]);
	assert.deepEqual(visit({target: null}).routes, ["/desk/desktop"]);
});
