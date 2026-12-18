const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../purchase_destination.js"), "utf8");

function form(doctype = "Material Request", extra = {}) {
	const handlers = {}, visible = {}, field = {};
	const grid = {
		get_docfield: () => field,
		toggle_display(name, show) { visible.row = show; },
		set_column_disp_in_list_view(name, show) { visible.column = show; },
	};
	const frm = {
		doc: {doctype, material_request_type: "Purchase", items: [{}], ...extra},
		fields_dict: {items: {grid}, set_warehouse: {}, custom_shortage_source_allocations: {}},
		toggle_display(name, show) { visible[name] = show; },
	};
	const frappe = {
		provide() {},
		ui: {form: {on(dt, handler) { handlers[dt] = handler; }}},
		meta: {get_docfield: () => ({})},
		model: {get_default_value: () => "Only Warehouse"},
		get_doc: (dt, name) => frm.doc.items.find(row => row.name === name),
	};
	vm.runInNewContext(source, {aki: {}, frappe});
	const events = handlers[doctype];
	events.setup(frm);
	events.onload(frm);
	events.refresh(frm);
	return {frm, events, visible, field, child: handlers[doctype + " Item"]};
}

test("a single warehouse permission never preselects a new purchase destination", () => {
	for (const dt of ["Material Request", "Request for Quotation", "Supplier Quotation", "Purchase Comparison", "Purchase Order"]) {
		const row = {doctype: dt + " Item", __islocal: 1, warehouse: "Only Warehouse"};
		const {frm, visible, child} = form(dt, {__islocal: 1, set_warehouse: "Only Warehouse", items: [row]});
		assert.equal(frm.doc.set_warehouse, null);
		assert.equal(row.warehouse, null);
		assert.equal(visible.column, false);
		const added = {...row, name: "new-row", warehouse: "Only Warehouse"};
		frm.doc.items.push(added);
		child.items_add(frm, added.doctype, added.name);
		assert.equal(added.warehouse, null);
		frm.doc.items.pop();
		child.items_add(frm, added.doctype, added.name);
	}
});

test("fixed, legacy and non-purchase destinations survive the form load", () => {
	for (const extra of [{}, {__islocal: 1, material_request_type: "Material Transfer"},
		{__islocal: 1, is_subcontracted: 1}, {__islocal: 1, auto_created_via_reorder: 1}]) {
		const {frm} = form("Material Request", {set_warehouse: "Only Warehouse", ...extra});
		assert.equal(frm.doc.set_warehouse, "Only Warehouse");
	}
	const row = {doctype: "Purchase Order Item", __islocal: 1, warehouse: "Only Warehouse", material_request_item: "old"};
	form("Purchase Order", {__islocal: 1, items: [row]});
	assert.equal(row.warehouse, "Only Warehouse");
});

test("new purchase forms hide empty destinations on header, grid and expanded row", () => {
	for (const dt of ["Material Request", "Request for Quotation", "Supplier Quotation",
		"Purchase Comparison", "Purchase Order", "Purchase Receiving Notice"]) {
		const {frm, visible, field} = form(dt);
		assert.equal(frm.defer_purchase_warehouse, true);
		assert.equal(visible.set_warehouse, false);
		assert.equal(visible.column, false);
		assert.equal(visible.row, false);
		assert.equal(field.hidden, 1);
	}
});

test("switching purchase to transfer restores locations without losing a manual choice", () => {
	const {frm, events, visible, field} = form();
	assert.equal(visible.custom_shortage_source_allocations, false);
	frm.doc.material_request_type = "Material Transfer";
	events.material_request_type(frm);
	assert.equal(frm.defer_purchase_warehouse, false);
	assert.equal(visible.column, true);
	assert.equal(visible.row, true);
	assert.equal(field.hidden, 0);
	frm.doc.items[0].warehouse = "Existing";
	frm.doc.material_request_type = "Purchase";
	events.material_request_type(frm);
	assert.equal(visible.set_warehouse, true);
	assert.equal(visible.column, true);
	assert.equal(frm.doc.items[0].warehouse, "Existing");
});

test("keep shortage provenance visible and preserve explicitly assigned and subcontract warehouses", () => {
	const {visible} = form("Material Request", {custom_shortage_source_allocations: [{}]});
	assert.equal(visible.custom_shortage_source_allocations, true);
	assert.equal(visible.column, false);
	for (const doc of [{set_warehouse: "Existing"}, {is_subcontracted: 1}, {is_return: 1}]) {
		const po = form("Purchase Order", doc);
		assert.equal(po.visible.column, true);
		assert.equal(po.visible.set_warehouse, true);
	}
});
