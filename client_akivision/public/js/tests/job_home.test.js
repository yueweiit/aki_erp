const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../job_home.js"), "utf8");
const production = {kind: "DocType", entity: "Work Order", sidebar: "Manufacturing", view: "actionable"};

function visit({path = "/desk", target = production, jobs = [], storage = {}, embedded = false, setup = true} = {}) {
	const callbacks = {}, routes = [], rendered = [], sidebars = [], client_akivision = {job_home: {}};
	const location = new URL(path, "https://aki.example.test");
	const choices = [], messages = [], requests = [];
	const window = {};
	window.self = window;
	window.top = embedded ? {} : window;
	let route = [];
	const frappe = {
		boot: {setup_complete: setup, aki_job_home: {jobs, target}},
		provide() {},
		route_flags: {},
		views: {ListView: class {
			set_breadcrumbs() { this.breadcrumbRoute = frappe.get_route_str(); }
			setup_list_filter_by() { return this.page.add_inner_button("Filters", [], "Saved Filters"); }
		}},
		ui: {Dialog: class {
			constructor() { this.fields_dict = {choices: {$wrapper: element()}}; }
			show() { this.display = true; }
			hide() { this.display = false; }
		}},
		app: {sidebar: {sidebar_title: "Stock", setup: title => sidebars.push(title)}},
		router: {
			route() { rendered.push(location.pathname); },
			on: (event, cb) => { callbacks[event] = cb; },
			make_url: parts => "/desk/" + parts.map(encodeURIComponent).join("/"),
			slug: name => name.toLowerCase().replaceAll(" ", "-"),
		},
		get_route: () => route,
		get_route_str: () => route.join("/"),
		set_route(parts) {
			const path = this.router.make_url(parts);
			// Desk's push_state compares only pathname and query.
			if (location.pathname === path && !location.search) return;
			location.href = new URL(path, location.origin);
			routes.push(location.pathname);
			this.router.route();
		},
		show_alert: message => messages.push(message),
	};
	function element(tag, props) {
		return {
			0: {addEventListener() {}},
			length: 1,
			one(event, cb) { tag[event] = cb; },
			on(event, cb) {
				if (props?.class === "aki-job-choice") choices.push(cb);
				callbacks[event] = cb;
			},
			is() { return true; },
			children() { return this; }, first() { return this; }, remove() {},
			prependTo() { return this; }, appendTo() { return this; },
			text() { return this; }, prop() { return this; }, empty() { return this; },
			toggleClass(key, value) { this[key] = value; },
		};
	}
	vm.runInNewContext(script, {
		frappe, window, client_akivision, document: {},
		location, URLSearchParams,
		history: {replaceState: (_state, _title, url) => { routes.push(url); location.href = new URL(url, location.origin); }},
		localStorage: {getItem: key => storage[key], removeItem: key => { delete storage[key]; }},
		$: element, __: s => s,
	});
	frappe.router.route();
	return {
		routes, rendered, sidebars, take: client_akivision.job_home.take_view, home: frappe.boot.aki_job_home,
		api: client_akivision.job_home, openTabHome: window.custom_filters_open_desk_home,
		isTabHome: window.custom_filters_is_desk_home,
		flags: frappe.route_flags, requests, messages, choices, location,
		respondWith(handler) {
			frappe.xcall = async (method, {profile}) => {
				assert.equal(method, "client_akivision.utils.job_home.choose_job");
				requests.push(profile);
				return handler(profile);
			};
		},
		ListView: frappe.views.ListView,
		visit(next) {
			location.href = new URL(next, location.origin);
			frappe.router.route();
		},
		desktop() {
			const wrapper = element();
			callbacks["desktop_screen.akiJobHome"](null, {desktop: {wrapper}});
			return wrapper;
		},
		async switchToLast(response, first = false) {
			this.respondWith(() => {
				if (!response) throw new Error("revoked");
				return response;
			});
			const dialog = first ? null : client_akivision.job_home.show_switcher();
			await choices.at(-1)();
			return dialog;
		},
		change(...parts) {
			route = parts;
			callbacks.change?.();
		},
	};
}

test("job switches use the server's current login default when an admin pins or unpins a job", async () => {
	const flow = visit({path: "/desk/item"});
	const work = {...production, profile: "AKI Production"};
	const stock = {profile: "AKI Warehouse", entity: "Bin", kind: "DocType", sidebar: "Stock"};
	const jobs = [work, stock];
	Object.assign(flow.home, {jobs, target: stock, pinned: false});
	await flow.switchToLast({...stock, home: {jobs, target: work, pinned: true}});
	assert.equal(flow.home.target.profile, work.profile);
	assert.equal(flow.home.pinned, true);
	assert.equal(flow.isTabHome(["List", "Work Order", "List"]), true);
	assert.equal(flow.isTabHome(["List", "Bin", "List"]), false);
	flow.openTabHome();
	await flow.switchToLast({...stock, home: {jobs, target: stock, pinned: false}});
	assert.equal(flow.home.target.profile, stock.profile);
	assert.equal(flow.home.pinned, false);
	assert.equal(flow.isTabHome(["List", "Bin", "List"]), true);
	assert.deepEqual(flow.routes, ["/desk/bin", "/desk/work-order", "/desk/bin"]);
});

test("checking the sole home tab leaves routes, pending views and the job chooser untouched", () => {
	const flow = visit();
	assert.equal(flow.isTabHome(["List", "Work Order", "List"]), true);
	assert.equal(flow.isTabHome(["List", "Work Order", "Report"]), false);
	assert.equal(flow.isTabHome(["Form", "Work Order", "WO-1"]), false);
	flow.change("List", "Work Order", "List");
	assert.equal(flow.take("Work Order", "actionable"), true);
	assert.deepEqual(flow.routes, ["/desk/work-order"]);
	const report = visit({target: {kind: "Report", entity: "Realtime Inventory"}});
	assert.equal(report.isTabHome(["query-report", "Realtime Inventory"]), true);
	assert.equal(report.isTabHome(["query-report", "Stock Ledger"]), false);
	const page = visit({target: {kind: "Page", entity: "operations-kpi-dashboard"}});
	assert.equal(page.isTabHome(["operations-kpi-dashboard"]), true);
	assert.equal(page.isTabHome(["operations-kpi-dashboard", "details"]), false);
	assert.equal(visit({target: null, jobs: [production]}).isTabHome(["desktop"]), false);
});

test("the initial Desk URL is replaced once without filter parameters", () => {
	for (const route_options of ["null", "{}"]) {
		assert.deepEqual(visit({storage: {route_options}}).routes, ["/desk/work-order"]);
	}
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

test("Desk consumes saved home aliases before native startup, leaving real business sessions alone", () => {
	for (const path of ["/desk", "/desk/desktop", "/desk/desktop/"]) {
		for (const session_last_route of [path, "desktop", "/desk", "/desk/desktop"]) {
			const storage = {session_last_route};
			const flow = visit({path, storage});
			assert.equal(storage.session_last_route, undefined);
			assert.deepEqual(flow.rendered, ["/desk/work-order"]);
		}
	}
	const storage = {session_last_route: "/desk/item"};
	visit({storage});
	assert.equal(storage.session_last_route, "/desk/item");
	for (const options of [{embedded: true}, {setup: false}]) {
		const saved = {session_last_route: "/desk"};
		visit({...options, storage: saved});
		assert.equal(saved.session_last_route, "/desk");
	}
});

test("desktop bookmark parameters cannot expose the grid or leak into the landing filters", () => {
	for (const path of [
		"/desk/desktop?from=bookmark", "/desk/desktop#top", "/desk/desktop/?from=bookmark#top",
		"/desk?from=bookmark", "/desk#top",
	]) {
		const flow = visit({path});
		assert.deepEqual(flow.rendered, ["/desk/work-order"]);
		assert.equal(flow.location.search + flow.location.hash, "");
	}
	const fallback = visit({path: "/desk/desktop?from=bookmark#top", target: null});
	assert.equal(fallback.location.href, "https://aki.example.test/desk/desktop");
	assert.equal(fallback.desktop()["aki-choose-job"], false);
});

test("returning home on an anchored URL redraws the same route and reapplies its view", () => {
	const flow = visit({path: "/desk/work-order#top"});
	flow.change("List", "Work Order", "List");
	assert.equal(flow.take("Work Order", "actionable"), false);
	flow.openTabHome();
	assert.equal(flow.take("Work Order", "actionable"), true);
	assert.equal(flow.location.hash, "");
	assert.deepEqual(flow.rendered, ["/desk/work-order", "/desk/work-order"]);
});

test("a late list setup waits for its own page before setting breadcrumbs", () => {
	const flow = visit({path: "/desk/sales-order"});
	const list = new flow.ListView();
	list.parent = {label: "List/Sales Order/List"};
	flow.change("Form", "Sales Order", "restricted");
	list.set_breadcrumbs();
	assert.equal(list.breadcrumbRoute, undefined);
	flow.change("List", "Sales Order", "List");
	list.parent.show();
	assert.equal(list.breadcrumbRoute, list.parent.label);
	const active = new flow.ListView();
	active.parent = {label: "List/Item/List"};
	flow.change("List", "Item", "List");
	active.set_breadcrumbs();
	assert.equal(active.breadcrumbRoute, active.parent.label);
});

test("quick list returns detach only the previous saved-filter placeholder", () => {
	const {ListView} = visit();
	const list = new ListView();
	let placeholder;
	list.page = {
		get_inner_group_button(label) {
			assert.equal(label, "Saved Filters");
			return {find(selector) {
				assert.equal(selector, '.dropdown-menu > a[data-label="Filters"]');
				return {remove() {
					if (placeholder) placeholder.detached = true;
					placeholder = null;
				}};
			}};
		},
		add_inner_button() {
			if (placeholder) return undefined;
			placeholder = {detached: false};
			return placeholder;
		},
	};
	const before = list.setup_list_filter_by();
	const after = list.setup_list_filter_by();
	assert.equal(before.detached, true);
	assert.equal(after.detached, false);
});

test("restored sessions, links, filters, setup and embedded forms keep their destination", () => {
	for (const options of [
		{path: "/desk/sales-order/SO-1"}, {path: "/desk/work-order"},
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

test("legacy desktop, breadcrumb, tab closure and back all resolve before rendering", () => {
	const flow = visit({path: "/desk/desktop/"});
	flow.change("List", "Work Order", "List");
	assert.equal(flow.take("Work Order", "actionable"), true);
	flow.openTabHome();
	assert.equal(flow.take("Work Order", "actionable"), true);
	flow.visit("/desk/item");
	flow.visit("/desk");
	flow.visit("/desk/desktop");
	assert.deepEqual(flow.rendered, [
		"/desk/work-order", "/desk/work-order", "/desk/item", "/desk/work-order", "/desk/work-order",
	]);
	assert.deepEqual(visit({path: "/desk/desktop", target: {kind: "Report", entity: "Realtime Inventory"}}).routes,
		["/desk/query-report/Realtime%20Inventory"]);
	assert.equal(visit({embedded: true}).openTabHome, undefined);
});

test("a first choice replaces the chooser and a failed switch leaves the prior default intact", async () => {
	const work = {...production, profile: "AKI Production"};
	const stock = {profile: "AKI Warehouse", entity: "Bin", kind: "DocType", sidebar: "Stock"};
	const jobs = [work, stock];
	const flow = visit({target: null, jobs});
	assert.equal(flow.desktop()["aki-choose-job"], true);
	assert.equal(flow.choices.length, 2);
	await flow.switchToLast({...stock, home: {target: stock, jobs}}, true);
	assert.equal(flow.flags.replace_route, true);
	assert.deepEqual(flow.routes, ["/desk/desktop", "/desk/bin"]);
	const dialog = await flow.switchToLast(null);
	assert.equal(dialog.display, true);
	assert.equal(flow.messages.length, 1);
	assert.equal(flow.home.target.profile, stock.profile);
	assert.equal(visit({jobs: [work], target: work}).api.can_switch(), false);
	const noJob = visit({target: null});
	assert.equal(noJob.desktop()["aki-choose-job"], false);
	assert.equal(noJob.openTabHome, undefined);
});

test("a dashboard can switch to a single business job and return without posting a synthetic profile", async () => {
	const target = {kind: "Page", entity: "operations-kpi-dashboard", sidebar: "KPI Dashboard"};
	const work = {...production, profile: "AKI Production"};
	const flow = visit({target, jobs: [work]});
	const dialog = await flow.switchToLast({...work, home: flow.home});
	assert.equal(dialog.display, false);
	flow.api.show_switcher();
	await flow.choices.at(-2)();
	assert.deepEqual(flow.requests, ["AKI Production"]);
	assert.deepEqual(flow.routes, ["/desk/operations-kpi-dashboard", "/desk/work-order", "/desk/operations-kpi-dashboard"]);
});

test("a reopened switcher serializes preference writes and only the latest choice navigates", async () => {
	const sales = {profile: "AKI Sales", entity: "Sales Order", kind: "DocType", view: "pending"};
	const work = {...production, profile: "AKI Production"};
	const stock = {profile: "AKI Warehouse", entity: "Bin", kind: "DocType"};
	const jobs = [sales, work, stock];
	for (const failFirst of [false, true]) {
		const flow = visit({path: "/desk/item", target: stock, jobs});
		let release;
		const delayed = new Promise(resolve => { release = resolve; });
		flow.respondWith(async profile => {
			if (profile === sales.profile) {
				await delayed;
				if (failFirst) throw new Error("revoked");
			}
			const job = jobs.find(row => row.profile === profile);
			return {...job, home: {jobs, target: job}};
		});
		const dialog = flow.api.show_switcher();
		const first = flow.choices.at(-3)();
		dialog.hide();
		flow.api.show_switcher();
		const skipped = flow.choices.at(-1)();
		dialog.hide();
		flow.api.show_switcher();
		const last = flow.choices.at(-2)();
		assert.deepEqual(flow.requests, ["AKI Sales"]);
		release();
		await Promise.all([first, skipped, last]);
		assert.deepEqual(flow.requests, ["AKI Sales", "AKI Production"]);
		assert.deepEqual(flow.messages, []);
		assert.deepEqual(flow.routes, ["/desk/work-order"]);
		assert.equal(flow.home.target.profile, work.profile);
		assert.equal(dialog.display, false);
	}
});

test("a rejected final choice keeps the last confirmed home without opening the older page", async () => {
	const work = {...production, profile: "AKI Production"};
	const stock = {profile: "AKI Warehouse", entity: "Bin", kind: "DocType"};
	const jobs = [work, stock];
	const flow = visit({path: "/desk/item", target: stock, jobs});
	flow.respondWith(profile => {
		if (profile === stock.profile) throw new Error("revoked");
		return {...work, home: {jobs, target: work}};
	});
	const firstDialog = flow.api.show_switcher();
	const first = flow.choices.at(-2)();
	firstDialog.hide();
	const latest = flow.api.show_switcher();
	await Promise.all([first, flow.choices.at(-1)()]);
	assert.equal(latest.display, true);
	assert.equal(flow.messages.length, 1);
	assert.deepEqual(flow.routes, []);
	assert.equal(flow.home.target.profile, work.profile);
	flow.openTabHome();
	assert.deepEqual(flow.routes, ["/desk/work-order"]);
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
