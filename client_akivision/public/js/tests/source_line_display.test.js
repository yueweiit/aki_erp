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

test("purchase allocations format both references and discard stale parent or line context", () => {
	const {frappe, refresh} = setup();
	const table = "custom_source_allocations";
	const requestField = "material_request_item";
	const orderField = "purchase_order_item";
	const columns = {[requestField]: {}, [orderField]: {}};
	const row = {name: "allocation", material_request: "MR-1", [requestField]: "mr-ref", [orderField]: "po-ref"};
	const doc = {name: "PO-1", company: "AKI", [table]: [row]};
	const grid = {doctype: "Purchase Order Source Detail", get_docfield: name => columns[name]};
	const expanded = {[orderField]: {}};
	frappe.meta.docfield_copy[grid.doctype] = {[row.name]: expanded};
	doc.__onload = {aki_source_lines: {name: doc.name, company: doc.company, groups: {
		[`${table}.${requestField}`]: {rows: {[row.name]: {line: "mr-ref", status: "resolved", idx: 3,
			item_code: "A", context: {material_request: "MR-1", purchase_order_item: "po-ref"}}}},
		[`${table}.${orderField}`]: {rows: {[row.name]: {line: "po-ref", status: "resolved", idx: 1, item_code: "A"}}},
	}}};
	const frm = {doc, doctype: "Purchase Order", wrapper: {addEventListener() {}},
		is_new: () => false, fields_dict: {[table]: {grid}}};
	refresh(frm);
	assert.match(columns[requestField].formatter(null, null, null, row), /Row 3 · A/);
	assert.match(expanded[orderField].formatter(null, null, null, row), /Row 1 · A/);
	for (const changed of [{material_request: "MR-2"}, {[orderField]: "other"}]) {
		const label = columns[requestField].formatter(null, null, null, {...row, ...changed});
		assert.match(label, /Source line unavailable/);
		assert.doesNotMatch(label, /Row 3|mr-ref/);
	}
	assert.match(columns[orderField].formatter(null, null, null, {...row, [orderField]: ""}), /—/);
});

test("changing the shortage source clears the selected stored row", async () => {
	const {frappe, forms} = setup();
	const row = {source_row: "previous", source_name: "STE-2"};
	const changes = [];
	frappe.get_doc = () => row;
	frappe.model = {set_value: async (doctype, name, field, value) => {
		changes.push([doctype, name, field, value]);
		row[field] = value;
	}};
	const doctype = "Material Request Source Detail";
	await forms.get(doctype).source_name({}, doctype, "child");
	await forms.get(doctype).source_doctype({}, doctype, "child");
	assert.deepEqual(changes, [[doctype, "child", "source_row", ""]]);
});

test("source document undo and redo restore the matching line as one edit", async () => {
	const {frappe, forms, refresh} = setup();
	const doctype = "Material Request Source Detail";
	const table = "custom_shortage_source_allocations";
	const row = {doctype, name: "child", parentfield: table, source_doctype: "Stock Entry", source_name: "STE-1",
		item_code: "ITEM-A", source_row: "line-1"};
	frappe.get_doc = () => row;
	const history = {undo_stack: [], _apply_change() { assert.fail("source undo should restore both fields"); }};
	const frm = {doc: {[table]: [row], company: "AKI", docstatus: 0}, doctype: "Material Request",
		fields_dict: {}, undo_manager: history, get_docfield: () => null, wrapper: {addEventListener() {}}};
	const source = forms.get(doctype);
	frappe.model = {set_value: async (_doctype, _name, field, value) => {
		const changes = typeof field === "string" ? {[field]: value} : field;
		Object.assign(row, changes);
		for (const name of Object.keys(changes)) await source[name]?.(frm, doctype, row.name);
	}};
	refresh(frm);
	for (const [field, next, before] of [["source_name", "STE-2", "STE-1"], ["source_doctype", "Work Order", "Stock Entry"]]) {
		const entry = {doctype, docname: row.name, fieldname: field, is_child: true, old_value: before, new_value: next};
		history.undo_stack.push(entry);
		await frappe.model.set_value(doctype, row.name, field, next);
		assert.equal(row.source_row, "");
		await history._apply_change(history.undo_stack.pop());
		assert.equal(row[field], before);
		assert.equal(row.source_row, "line-1");
		await history._apply_change({...entry, old_value: next, new_value: before});
		assert.equal(row[field], next);
		assert.equal(row.source_row, "");
		await history._apply_change(entry);
	}
});

test("the expanded draft keeps an empty picker visible while preserving field permissions", () => {
	const {frappe, refresh} = setup();
	const field = "material_request_item";
	const row = {name: "item", material_request: "MR-1"};
	const df = {fieldname: field, permlevel: 0};
	const expanded = {fieldname: field, permlevel: 0};
	const grid = {doctype: "Sales Order Item", get_docfield: name => name === field ? df : null, is_editable: () => true};
	frappe.meta.docfield_copy[grid.doctype] = {[row.name]: {[field]: expanded}};
	frappe.boot = {sysdefaults: {hide_empty_read_only_fields: 1}};
	frappe.model = {get_doc: () => row};
	let status = "Read";
	frappe.perm = {get_field_display_status: () => status};
	let writable = true;
	const frm = {doc: {items: [row], docstatus: 0}, doctype: "Sales Order", wrapper: {addEventListener() {}},
		is_new: () => true, get_perm: () => writable, fields_dict: {items: {grid}}};
	refresh(frm);
	const control = {df: expanded, doctype: grid.doctype, docname: row.name};
	assert.equal(expanded.get_status(control), "Read");
	assert.match(expanded.formatter(null, expanded, null, row), /Select Source Line/);
	status = "None";
	assert.equal(expanded.get_status(control), "None");
	status = "Read";
	writable = false;
	assert.equal(expanded.get_status(control), "None");
	assert.doesNotMatch(expanded.formatter(null, expanded, null, row), /aki-source-row-picker/);
});
