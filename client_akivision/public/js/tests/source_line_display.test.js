const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function setup() {
	const events = new Map();
	const forms = new Map();
	const frappe = {
		meta: { docfield_copy: {} },
		ui: { form: { on: (doctype, handlers) => forms.set(doctype, handlers) } },
		utils: {
			escape_html: text => String(text).replace(/[&<>"']/g,
				char => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[char])),
			get_form_link: (doctype, name) => "/desk/" + doctype.toLowerCase().replace(/ /g, "-") + "/" + encodeURIComponent(name),
		},
	};
	vm.runInNewContext(readFileSync(join(__dirname, "../source_line_display.js"), "utf8"), {
		frappe, document: {}, $: () => ({on: (event, handler) => events.set(event, handler)}),
		__: (text, args = []) => args.reduce((s, arg, index) => s.replace("{" + index + "}", arg), text),
	});
	const refresh = frm => events.get("form-refresh.akiSourceLines")(null, frm);
	return {frappe, events, forms, refresh};
}

function stock() {
	const doc = {
		name: "STE-1", company: "AKI", custom_sales_order: "SO-1", custom_sales_order_item: "row-id",
	};
	const df = {custom_sales_order: {}, custom_sales_order_item: {}};
	return {
		frm: {doc, doctype: "Stock Entry", fields_dict: {}, wrapper: {addEventListener() {}},
			is_new: () => Boolean(doc.__islocal), get_docfield: name => df[name]},
		doc,
		df,
	};
}

test("header formats customer order and safely labels the related row without changing it", () => {
	const {refresh} = setup();
	const {frm, doc, df} = stock();
	doc.__onload = {aki_source_lines: {name: doc.name, company: doc.company, groups: {
		custom_sales_order_item: {context: {custom_sales_order: "SO-1"}, rows: {"STE-1": {
			line: "row-id", document: "SO-1", doctype: "Sales Order", label: "<Customer order>",
			status: "resolved", idx: 1, item_code: "LENS-A", item_name: "<Lens>",
		}}},
	}}};
	refresh(frm);
	assert.match(df.custom_sales_order.formatter(), /<a href="\/desk\/sales-order\/SO-1".*&lt;Customer order&gt;/);
	const text = df.custom_sales_order_item.formatter();
	assert.match(text, /Row 1 · LENS-A · &lt;Lens&gt;/);
	assert.doesNotMatch(text, /row-id|<Lens>/);
	assert.equal(doc.custom_sales_order_item, "row-id");
});

test("a copied or changed document never displays an old source label or an unrestricted link", () => {
	const {refresh} = setup();
	const {frm, doc, df} = stock();
	doc.__onload = {aki_source_lines: {name: doc.name, company: doc.company, groups: {
		custom_sales_order_item: {context: {custom_sales_order: "SO-1"}, rows: {"STE-1": {
			line: "row-id", document: "SO-1", doctype: "Sales Order", label: "Customer order",
			status: "resolved", idx: 1, item_code: "LENS-A",
		}}},
	}}};
	refresh(frm);
	doc.custom_sales_order = "SO-2";
	assert.equal(df.custom_sales_order.formatter(), "SO-2");
	assert.match(df.custom_sales_order_item.formatter(), /Source line unavailable/);
	doc.custom_sales_order = "SO-1";
	doc.__islocal = 1;
	assert.equal(df.custom_sales_order.formatter(), "SO-1");
	assert.match(df.custom_sales_order_item.formatter(), /Source details are available after saving/);
});

test("cancelling a stock entry reloads source labels through the form read path", async () => {
	const {forms, refresh} = setup();
	const {frm, doc, df} = stock();
	const onload = {aki_source_lines: {name: doc.name, company: doc.company, groups: {
		custom_sales_order_item: {context: {custom_sales_order: doc.custom_sales_order}, rows: {[doc.name]: {
			line: doc.custom_sales_order_item, document: "SO-1", doctype: "Sales Order", label: "Customer order",
			status: "resolved", idx: 1, item_code: "LENS-A",
		}}},
	}}};
	doc.__onload = onload;
	refresh(frm);
	assert.match(df.custom_sales_order.formatter(), /Customer order/);
	// The native cancel response retains the stored values and omits __onload.
	doc.docstatus = 2;
	delete doc.__onload;
	let reloads = 0;
	frm.reload_doc = async () => {
		reloads++;
		doc.__onload = onload;
		refresh(frm);
	};
	await forms.get("Stock Entry").after_cancel(frm);
	assert.match(df.custom_sales_order.formatter(), /Customer order/);
	assert.match(df.custom_sales_order_item.formatter(), /Row 1 · LENS-A/);
	await forms.get("Stock Entry").after_cancel(frm);
	assert.equal(reloads, 1);
});

test("grid and saved column preferences keep their formatter scoped to the related rows", () => {
	const {frappe, refresh, events} = setup();
	const field = "material_request_item";
	const row = {name: "saved-row", item_code: "LENS-A", [field]: "mr-row-id"};
	const df = {fieldname: field};
	const expanded = {fieldname: field};
	frappe.meta.docfield_copy["Purchase Comparison Row"] = {[row.name]: {[field]: expanded}};
	const grid = {doctype: "Purchase Comparison Row", get_docfield: () => df};
	const doc = {name: "Compare", company: "AKI", rows: [row], material_request: "MR-1"};
	doc.__onload = {aki_source_lines: {name: doc.name, company: doc.company, groups: {
		rows: {context: {material_request: "MR-1"}, rows: {[row.name]: {
			line: "mr-row-id", document: "MR-1", status: "resolved", idx: 3, item_code: "LENS-A",
		}}},
	}}};
	const frm = {doc, doctype: "Purchase Comparison", wrapper: {addEventListener() {}},
		is_new: () => false, fields_dict: {rows: {grid}}};
	refresh(frm);
	grid.user_defined_columns = [{fieldname: field}];
	const refreshed = [];
	events.get("grid-row-render.akiSourceLines")(null, {grid, refresh_field: name => refreshed.push(name)});
	assert.deepEqual(refreshed, [field]);
	for (const column of [df, expanded, grid.user_defined_columns[0]]) {
		assert.match(column.formatter(row[field], column, null, row), /Row 3 · LENS-A/);
		assert.doesNotMatch(column.formatter(row[field], column, null, {...row, [field]: "other"}), /Row 3|other/);
	}
});
