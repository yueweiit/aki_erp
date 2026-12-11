const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(path.join(__dirname, "../data_import.js"), "utf8");

function workspace({catalog, metadata = async () => {}}) {
	const elements = [];
	class Element {
		constructor(tag, props) { Object.assign(this, {tag, props, events: {}, children: []}); }
		appendTo(parent) { parent.children.push(this); return this; }
		insertBefore() { return this; }
		append() { return this; }
		addClass() { return this; }
		removeClass() { return this; }
		empty() { this.children = []; return this; }
		remove() { this.removed = true; }
		one(name, fn) { this.events[name] = fn; return this; }
		on(name, fn) { return this.one(name, fn); }
		off(name) { delete this.events[name]; }
		data() {}
		removeData() { return this; }
		val() { return ""; }
	}
	const $ = (tag, props) => {
		if (tag instanceof Element) return tag;
		const element = new Element(tag, props);
		elements.push(element);
		return element;
	};
	const frm = {doc: {name: "new-import", reference_doctype: "Item"}, is_new: () => true,
		layout: {wrapper: $("layout")}, page: {wrapper: $("page"), clear_primary_action() {}}};
	const opened = [];
	const app = {open_inline_import: async ({doctype}) => { opened.push(doctype); }};
	const frappe = {call: catalog, model: {with_doctype: metadata}, ui: {form: {
		on() {},
		make_control({df}) {
			let value;
			return {set_data() {}, get_value: () => value, set_value(v) { value = v; return df.onchange(); }};
		},
	}}};
	vm.runInNewContext(script, {window: {client_akivision: app}, client_akivision: app, frappe, $,
		__: value => value, Option: class {}});
	const panels = () => elements.filter(e => e.props?.class === "aki-transfer-workspace" && !e.removed);
	const retry = () => elements.findLast(e => e.props?.text === "Retry").events.click();
	return {frm, render: () => app.render_import_selector(frm), opened, panels, retry};
}

const catalog = {message: [{sheet_id: "items", doctype: "Item", importable: true}]};

test("an interrupted catalog reloads on the same form and renders one workspace", async () => {
	let calls = 0;
	const ui = workspace({catalog: async () => { if (++calls === 1) throw Error(); return catalog; }});
	await ui.render();
	assert.equal(ui.panels().length, 1);
	await ui.retry();
	await ui.render();
	assert.equal(calls, 2);
	assert.equal(ui.panels().length, 1);
	assert.deepEqual(ui.opened, ["Item"]);
});

test("a failed table load can be retried by refreshing the form", async () => {
	let attempts = 0;
	const ui = workspace({catalog: async () => catalog, metadata: async () => { if (++attempts === 1) throw Error(); }});
	await ui.render();
	assert.deepEqual(ui.opened, []);
	await ui.render();
	assert.deepEqual(ui.opened, ["Item"]);
	assert.equal(ui.panels().length, 1);
});

test("leaving while a catalog request is pending ignores its late failure", async () => {
	let reject;
	const ui = workspace({catalog: () => new Promise((_, fail) => { reject = fail; })});
	const loading = ui.render();
	ui.frm.aki_import_workspace.dispose();
	reject(Error());
	await loading;
	assert.equal(ui.panels().length, 0);
	assert.deepEqual(ui.opened, []);
});
