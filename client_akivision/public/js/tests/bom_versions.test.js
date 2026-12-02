const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

function setup(fields = []) {
	let events;
	const escape = value => String(value).replace(/[&<>"']/g, char => ({
		"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
	}[char]));
	const context = {
		__: value => value === "Nos" ? "个" : value,
		frappe: {
			ui: {form: {on: (doctype, handlers) => { if (doctype === "BOM") events = handlers; }}},
			format: value => String(value),
			model: {no_value_type: ["Section Break", "Column Break", "HTML"]},
			get_meta: () => ({fields}),
			utils: {escape_html: escape, get_form_link: (doctype, name, _html, label) =>
				`<a href="/desk/${encodeURIComponent(doctype)}/${encodeURIComponent(name)}">${label}</a>`},
		},
	};
	vm.runInNewContext(fs.readFileSync(require.resolve("../bom.js"), "utf8"), context);
	return {context, escape, events};
}

test("version rows show the component code, unit and child-BOM link", () => {
	const {context, escape} = setup();
	const html = context.bom_material_cells({
		level: 1, model: "PARENT-MODEL", item_code: "COMPONENT-A", item_name: "<unsafe>",
		engineering_drawing_no: "DRAWING-A", bom_no: "BOM-COMPONENT-A", qty: 2, uom: "Nos",
	}, escape);
	assert.match(html, /COMPONENT-A/);
	assert.doesNotMatch(html, /PARENT-MODEL/);
	assert.match(html, /data-column="uom">个/);
	assert.match(html, /href="\/desk\/BOM\/BOM-COMPONENT-A"/);
	assert.match(html, /&lt;unsafe&gt;/);
	assert.doesNotMatch(html, /<unsafe>/);
});

test("component details omit cost and other restricted fields without the read grant", () => {
	const {context} = setup([
		{fieldname: "qty", label: "Quantity", fieldtype: "Float", permlevel: 0},
		{fieldname: "rate", label: "Rate", fieldtype: "Currency", permlevel: 1},
		{fieldname: "secret", label: "Secret", fieldtype: "Data", permlevel: 2},
		{fieldname: "hidden", label: "Hidden", fieldtype: "Data", hidden: 1},
	]);
	const row = {qty: 2, rate: 999, secret: "private", hidden: "hidden"};
	const names = allow => Array.from(context.get_bom_component_detail_fields(row, allow), df => df.fieldname);
	assert.deepEqual(names(false), ["qty"]);
	assert.deepEqual(names(true), ["qty", "rate"]);
});

test("details omit import-only levels without changing metadata or source values", () => {
	const imported = {fieldname: "custom_excel_level", label: "层级", fieldtype: "Int"};
	const {context} = setup([imported,
		{fieldname: "custom_import_level", label: "层级（导入校验）", fieldtype: "Int"},
		{fieldname: "qty", label: "Quantity", fieldtype: "Float"},
	]);
	const row = {custom_excel_level: 0, custom_import_level: 1, qty: 2};
	const fields = context.get_bom_component_detail_fields(row, false);
	assert.deepEqual(Array.from(fields, df => df.fieldname), ["qty"]);
	assert.equal(imported.label, "层级");
	assert.equal(row.custom_excel_level, 0);
	assert.equal(row.custom_import_level, 1);
});

test("entering Versions refreshes the current draft through its existing selection", async () => {
	const {events} = setup();
	const doc = {name: "BOM-DRAFT", docstatus: 0};
	let calls = 0;
	const frm = {doc, docname: doc.name,
		active_tab_map: {[doc.name]: {df: {fieldname: "custom_bom_version_tab"}}},
		__bom_versions_view: {doc, refresh: async () => { calls++; }}};
	await events.on_tab_change(frm);
	assert.equal(calls, 1);
	frm.active_tab_map[doc.name].df.fieldname = "production_item_tab";
	await events.on_tab_change(frm);
	assert.equal(calls, 1);
	doc.docstatus = 1;
	frm.active_tab_map[doc.name].df.fieldname = "custom_bom_version_tab";
	await events.on_tab_change(frm);
	assert.equal(calls, 1);
});

test("tab activation does not reuse a preview callback from a different document", async () => {
	const {context, events} = setup();
	let renders = 0;
	context.render_versions = async () => { renders++; };
	const doc = {name: "BOM-NEW", docstatus: 0};
	await events.on_tab_change({doc, docname: doc.name,
		active_tab_map: {[doc.name]: {df: {fieldname: "custom_bom_version_tab"}}},
		__bom_versions_view: {doc: {name: "BOM-OLD"}, refresh: () => assert.fail("stale preview")}});
	assert.equal(renders, 1);
});

test("currency details preserve field-specific currency options and precision", () => {
	const {context} = setup();
	const calls = [];
	context.frappe.format = (value, df, options, doc) => {
		calls.push({value, df, options, doc});
		return "native-formatted-value";
	};
	const doc = {company: "CNY Company", currency: "USD"};
	const row = {qty: 2};
	for (const options of ["currency", "Company:company:default_currency"]) {
		const df = {fieldtype: "Currency", options, precision: 6};
		assert.equal(context.format_bom_component_detail_value(12.345678, df, doc, row), "native-formatted-value");
		const call = calls.at(-1);
		assert.equal(call.df, df);
		assert.equal(call.options.inline, true);
		assert.equal(call.doc.company, "CNY Company");
		assert.equal(call.doc.currency, "USD");
		assert.equal(call.doc.qty, 2);
	}
});

test("pending details require the current route, version tab, document and visible view", () => {
	const {context} = setup();
	let route = ["Form", "BOM", "BOM-A"];
	context.frappe.get_route = () => route;
	const doc = {name: "BOM-A"};
	const frm = {doc, docname: doc.name, __bom_detail_request: 4,
		active_tab_map: {[doc.name]: {df: {fieldname: "custom_bom_version_tab"}}}};
	let visible = true;
	const detail = {0: {isConnected: true}, is: () => visible};
	const active = () => context.is_bom_detail_context_active(frm, doc, detail, 4);
	assert.equal(active(), true);
	route = ["List", "Item", "List"];
	assert.equal(active(), false);
	route = ["Form", "BOM", "BOM-A"];
	visible = false;
	assert.equal(active(), false);
	visible = true;
	frm.active_tab_map[doc.name].df.fieldname = "production_item_tab";
	assert.equal(active(), false);
	frm.active_tab_map[doc.name].df.fieldname = "custom_bom_version_tab";
	context.invalidate_bom_detail_requests(frm);
	assert.equal(active(), false);
	frm.__bom_detail_request = 4;
	frm.doc = {name: doc.name};
	assert.equal(active(), false);
});

test("the native page hide event invalidates pending details without duplicate handlers", () => {
	const {context, events} = setup();
	const handlers = new Map();
	context.$ = () => ({
		off(name) { handlers.delete(name); return this; },
		on(name, callback) { handlers.set(name, callback); return this; },
	});
	const wrapper = {};
	const frm = {wrapper, toggle_display() {}, __bom_detail_request: 1};
	events.setup(frm);
	events.setup(frm);
	assert.equal(handlers.size, 1);
	const hide = handlers.get("hide.akvBomDetails");
	hide({target: {}});
	assert.equal(frm.__bom_detail_request, 1);
	hide({target: wrapper});
	assert.equal(frm.__bom_detail_request, 2);
});

test("leaf BOMs cannot toggle expansion and keep their direct components visible", () => {
	const {context} = setup();
	const view = {items: [{level: 0, expandable: true}, {level: 1, expandable: false}]};
	for (const expanded of [false, true]) {
		const state = context.get_bom_expansion_state(view, expanded);
		assert.equal(state.disabled, true);
		assert.equal(state.expanded, false);
		assert.equal(state.message, "");
	}
});

test("linked child BOMs expand and existing descendants can always be collapsed", () => {
	const {context} = setup();
	const view = {items: [{level: 0, expandable: true}, {level: 1, expandable: true}]};
	const collapsed = context.get_bom_expansion_state(view, false);
	assert.equal(collapsed.disabled, false);
	assert.equal(collapsed.expanded, false);
	assert.equal(collapsed.label, "Expand all components");
	view.items.push({level: 2, expandable: false});
	view.items[1].expandable = false;
	const expanded = context.get_bom_expansion_state(view, true);
	assert.equal(expanded.disabled, false);
	assert.equal(expanded.expanded, true);
	assert.equal(expanded.label, "Collapse child components");
	assert.equal(expanded.message, "");
});

test("draft edits preserve expansion and reuse the existing toolbar", async () => {
	const {context} = setup();
	const data = new Map([["expand-children", true], ["show-expansion-button", false]]);
	const controls = {add() { return this; }, prop() { return this; }};
	const detail = {
		data(key, value) {
			if (arguments.length === 1) return data.get(key);
			data.set(key, value); return this;
		},
		find() { return controls; }, text() {},
	};
	await context.render_bom_draft_editor({doc: {name: "BOM-DRAFT"}}, detail);
	assert.equal(data.get("expand-children"), true);
	assert.equal(data.get("show-expansion-button"), false);
});

test("load failures provide an independent retry that prevents duplicate and stale requests", async () => {
	const {context} = setup();
	context.$ = markup => ({
		markup, properties: {},
		text(value) { this.label = value; return this; },
		appendTo(detail) { detail.elements.push(this); return this; },
		on(_event, handler) { this.click = handler; return this; },
		prop(key, value) {
			if (arguments.length === 1) return this.properties[key];
			this.properties[key] = value; return this;
		},
	});
	const detail = {elements: [], empty() { this.elements = []; }};
	let release, requests = 0, active = true;
	const pending = new Promise(resolve => { release = resolve; });
	context.render_bom_load_error(detail, "Load failed", async () => { requests++; await pending; }, () => active);
	const button = detail.elements.find(element => element.markup.includes("bom-retry-load"));
	assert.equal(button.label, "Retry");
	const first = button.click();
	assert.equal(button.prop("disabled"), true);
	await button.click();
	assert.equal(requests, 1);
	release();
	await first;
	assert.equal(button.prop("disabled"), false);
	active = false;
	await button.click();
	assert.equal(requests, 1);
});
