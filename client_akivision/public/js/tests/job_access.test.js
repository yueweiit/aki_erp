const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

function load(context, name) {
	vm.runInContext(readFileSync(require.resolve("../" + name + ".js"), "utf8"), context);
}

function desk({master = false, home = ["project-workbench"], protectedMode = false, readOnly = [], reportMeta} = {}) {
	const seen = [], alerts = [];
	let current;
	const permission = [{read: 1, write: 1, create: 1, delete: 1, import: 1}];
	const frappe = {
		boot: {
			desk_settings: {notifications: true},
			aki_inventory: {details: false, report: true, report_meta: reportMeta},
			aki_amount_protection: {enabled: protectedMode},
			aki_permission_policy: {can_maintain_items: master, read_only_doctypes: readOnly, denied_pages: ["operations-kpi-dashboard"],
				restricted_routes: {user: "User"}, hidden_doctypes: ["Product Cost Quotation"]},
			user: {can_read: ["Item", "Project"], can_create: master ? ["Item"] : []},
			allowed_reports: {"Realtime Inventory": {}},
		},
		ui: {toolbar: {fetch_session_defaults() { frappe.boot.session_defaults = ["Company"]; }}},
		perm: {get_perm: () => permission},
		model: {can_import: () => true, can_export: () => true, sync: payload => { frappe.loaded = payload; }},
		search: {utils: {get_recent_pages: () => [
			{route: ["operations-kpi-dashboard"]}, {route: ["Form", "Item", "FG-1"]},
			{route: ["List", "Product Cost Quotation"]}, {route: ["Form", "Item", "new-item-1"]},
			{route: ["query-report", "Stock Ledger"]}, {route: ["query-report", "Realtime Inventory"]},
		]}},
		router: {
			routes: {item: {doctype: "Item"}, project: {doctype: "Project"}},
			get_sub_path: () => current,
			make_url: parts => "/desk/" + parts.join("/"),
			route: () => seen.push(current),
			set_route_options_from_url() {},
		},
		show_alert: alert => alerts.push(alert),
	};
	const context = vm.createContext({
		frappe, __: s => s, URLSearchParams,
		window: {client_akivision: {job_home: {fallback_route: () => home}}},
		history: {replaceState(_state, _title, url) { current = url.slice(6); }},
	});
	load(context, "inventory_navigation");
	function visit(path) {
		current = path;
		frappe.router.route();
		return seen.at(-1);
	}
	return {frappe, visit, alerts};
}

test("temporary protection avoids blocked login requests and leaves normal Desk widgets enabled", () => {
	for (const protectedMode of [false, true]) {
		const {frappe} = desk({protectedMode});
		frappe.ui.toolbar.fetch_session_defaults();
		assert.equal(frappe.boot.desk_settings.notifications, true, "keep the unread indicator available");
		assert.deepEqual([...frappe.boot.session_defaults], protectedMode ? [] : ["Company"]);
	}
});

test("only protected inventory uses the permitted realtime report header at login", () => {
	const reportMeta = {name: "Realtime Inventory", ref_doctype: "Item"};
	const {frappe} = desk({protectedMode: true, reportMeta});
	assert.deepEqual({...frappe.loaded.docs[0]}, {...reportMeta, doctype: "Report"});
	assert.deepEqual({...frappe.loaded.docinfo}, {doctype: "Report", name: reportMeta.name});
	assert.equal(desk({reportMeta}).frappe.loaded, undefined);
	assert.equal(desk({protectedMode: true, reportMeta: {name: "Stock Ledger"}}).frappe.loaded, undefined);
});

test("read-only projects cannot be submitted or edited and do not alter other permissions", () => {
	const {frappe} = desk({readOnly: ["Project"]});
	const [project] = frappe.perm.get_perm("Project");
	assert.equal(project.read, 1);
	for (const right of ["create", "write", "delete", "import", "submit", "cancel", "amend"]) {
		assert.equal(project[right], 0);
	}
	assert.equal(frappe.perm.get_perm("Sales Order")[0].write, 1);
});

test("old bookmarks resolve before loading a denied page and show one non-blocking notice", () => {
	const {frappe, visit, alerts} = desk();
	frappe.route_options = {company: "Old company"};
	for (const path of ["operations-kpi-dashboard", "item/new-item-1", "Form/Item/new-item-1",
		"query-report/Stock Ledger", "user", "List/Product Cost Quotation"]) {
		assert.equal(visit(path), "project-workbench");
	}
	assert.equal(frappe.route_options, null);
	assert.equal(alerts.length, 1);
	assert.equal(visit("project/PROJ-1"), "project/PROJ-1");
	assert.equal(visit("item/FG-1"), "item/FG-1");
	assert.equal(visit("query-report/Realtime Inventory"), "query-report/Realtime Inventory");
	assert.equal(desk({home: ["operations-kpi-dashboard"]}).visit("user"), "desktop");
});

test("recent history and standard form permissions match master-data membership", () => {
	const {frappe} = desk();
	assert.deepEqual(frappe.search.utils.get_recent_pages().map(row => row.route), [
		["Form", "Item", "FG-1"], ["query-report", "Realtime Inventory"],
	]);
	for (const dt of ["Item", "Product List"]) {
		const [perm] = frappe.perm.get_perm(dt);
		assert.equal(perm.read, 1);
		assert.equal(perm.create + perm.write + perm.import + perm.delete, 0);
		assert.equal(frappe.model.can_import(dt), false);
	}
	assert.equal(frappe.model.can_import("BOM"), true);
	assert.equal(frappe.perm.get_perm("BOM")[0].write, 1);
	const master = desk({master: true});
	assert.equal(master.visit("item/new-item-1"), "item/new-item-1");
	assert.equal(master.frappe.model.can_import("Item"), true);
	assert.equal(master.frappe.perm.get_perm("Item")[0].write, 1);
});

test("temporary protection hides native and bulk transfers but preserves controlled output", async () => {
	const {frappe} = desk({master: true, protectedMode: true});
	class ListView {
		get_menu_items() { return frappe.model.can_import(this.doctype) ? [{label: "Import"}] : []; }
		get_actions_menu_items() {
			return [{label: "Copy", standard: true}, {label: "Export", standard: true}];
		}
	}
	frappe.views = {ListView};
	const context = vm.createContext({frappe, window: {frappe}, __: s => s, document: {}, $: () => ({on() {}})});
	load(context, "desk_data_export");
	const view = new ListView();
	view.doctype = "Item";
	assert.equal(frappe.model.can_import("Item"), false);
	assert.equal(frappe.model.can_export("Item"), false);
	assert.equal(view.get_menu_items().length, 0);
	assert.deepEqual(view.get_actions_menu_items().map(i => i.label), ["Copy"]);

	const handlers = {};
	frappe.ui = {form: {on(dt, events) { handlers[dt] = events; }}};
	load(context, "amount_protection");
	frappe.boot.aki_amount_protection.grants = {C1: ["purchase", "allow_output"]};
	const buttons = [];
	const frm = {doctype: "Purchase Receipt", doc: {company: "C1", __onload: {aki_amount_fields: {}}},
		fields_dict: {}, is_new: () => false, perm: [{export: 1}], add_custom_button: label => buttons.push(label)};
	await handlers[frm.doctype].refresh(frm);
	assert.deepEqual(buttons, ["Export with Amounts"]);
	buttons.length = 0;
	frm.doc.company = "C2";
	await handlers[frm.doctype].refresh(frm);
	assert.deepEqual(buttons, []);
});

test("fixed document export sends the actual list query without a stale selection", () => {
	const doctype = "Work Order", settings = {onload() {}}, actions = {};
	const filters = [[doctype, "status", "=", "In Process"], ["Work Order Item", "item_code", "in", ["A", "B"]]];
	let checked = ["WO-1"];
	const frappe = {
		get_route: () => ["List", doctype], listview_settings: {[doctype]: settings}, boot: {},
		model: {can_export: () => true, can_print: () => false},
		confirm: (prompt, yes) => { checked = ["WO-2"]; yes(); },
	};
	let request;
	load(vm.createContext({frappe, __: s => s, open_url_post: (url, args) => { request = args; }}), "document_export_list");
	settings.onload({page: {add_action_item: (label, fn) => { actions[label] = fn; }},
		get_filters_for_args: () => filters, get_checked_items: () => checked});
	actions["导出筛选结果"]();
	assert.equal(request.document_names, "");
	assert.deepEqual(JSON.parse(request.filters), filters);
	checked = ["WO-1"];
	actions["导出已选数据"]();
	assert.equal(request.filters, "");
	assert.deepEqual(JSON.parse(request.document_names), ["WO-1"]);
});

test("project viewers only see readable references and independently authorized actions", () => {
	const buttons = [], handlers = [];
	const readable = new Set(["Sales Order", "Product Cost Quotation"]);
	const frappe = {
		boot: {page_info: {"project-workbench": {}}, aki_permission_policy: {}},
		model: {can_read: dt => readable.has(dt), can_create: () => false},
		perm: {has_perm: () => true},
		ui: {form: {on(dt, obj) { if (obj.refresh && dt === "Project") handlers.push(obj.refresh); }}},
	};
	const frm = {
		is_new: () => false, doc: {name: "PROJ-1"}, fields_dict: {custom_purchase_links: {}},
		has_perm: () => false, add_custom_button: name => buttons.push(name),
	};
	const context = vm.createContext({frappe, __: s => s});
	load(context, "project_progress");
	handlers.length = 0;
	load(context, "project_purchasing");
	load(context, "product_cost_entry");
	function render() {
		buttons.length = 0;
		context.add_project_progress_actions(frm);
		for (const handler of handlers) handler(frm);
		return buttons;
	}
	assert.deepEqual(render(), ["项目工作台", "Sales Orders"]);
	frappe.boot.aki_permission_policy = {project_finance: true, cost_quotes: true};
	readable.add("Purchase Order");
	assert.deepEqual(render(), ["项目工作台", "Sales Orders", "Purchase Commitments", "查看成本报价单"]);
});

test("list Excel actions and PDFs follow separate export, print and finance permissions", () => {
	function actions(doctype, {xlsx = false, print = false, finance = false, protectedMode = false} = {}) {
		const settings = {onload() {}};
		const frappe = {
			get_route: () => ["List", doctype],
			listview_settings: {[doctype]: settings},
			boot: {aki_permission_policy: {project_finance: finance}, aki_amount_protection: {enabled: protectedMode}},
			model: {can_export: () => xlsx, can_print: () => print},
		};
		load(vm.createContext({frappe, __: s => s}), "document_export_list");
		const names = [];
		settings.onload({_client_akivision_stage_refreshed: true, page: {add_action_item: title => names.push(title)}});
		return names;
	}
	assert.deepEqual(actions("Work Order"), []);
	assert.deepEqual(actions("Work Order", {xlsx: true}), ["导出已选数据", "导出筛选结果"]);
	assert.deepEqual(actions("Work Order", {print: true}), ["生成产品组装领料单 PDF"]);
	assert.deepEqual(actions("Project", {print: true}), []);
	assert.deepEqual(actions("Project", {print: true, finance: true}), ["导出项目开发申请表 PDF"]);
	assert.deepEqual(actions("Sales Order", {print: true, xlsx: true, protectedMode: true}), []);
});
