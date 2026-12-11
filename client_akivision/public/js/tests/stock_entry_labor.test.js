const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

function renderStockEntry(doc, triggerSelectors = false) {
	let stockEntry;
	vm.runInNewContext(fs.readFileSync(require.resolve("../stock_entry_labor.js"), "utf8"), {
		$: () => ({ addClass() {} }),
		frappe: { ui: { form: { on(doctype, handlers) { if (doctype === "Stock Entry") stockEntry = handlers; } } } },
	});
	const fields = {};
	const frm = {
		doc,
		is_new: () => !doc.name && !doc.docstatus,
		fields_dict: {},
		layout: {},
		refresh_field() {},
		get_field() {},
		set_df_property(field, key, value) { (fields[field] ??= {})[key] = value; },
		toggle_display(fieldnames, visible) {
			for (const name of [].concat(fieldnames)) this.set_df_property(name, "hidden", !visible);
		},
	};
	stockEntry.refresh(frm);
	if (triggerSelectors) {
		stockEntry.custom_stock_direction(frm);
		return stockEntry.custom_stock_reason(frm).then(() => fields);
	}
	return fields;
}

test("a native work order return opens without the manual selectors and ignores their events", async () => {
	const doc = { purpose: "Material Transfer for Manufacture", is_return: 1, work_order: "WO-1",
		stock_entry_type: "Material Transfer for Manufacture", custom_stock_reason: "生产领料", custom_stock_direction: "出库" };
	const fields = await renderStockEntry(doc, true);
	assert.equal(doc.custom_aki_movement_reason, "Production Material Return");
	assert.equal(doc.custom_aki_movement_direction, "Stock Inbound");
	assert.equal(fields.custom_stock_reason.hidden, true);
	assert.equal(fields.custom_stock_direction.reqd, 0);
	assert.equal(fields.stock_entry_type.read_only, 1);
	assert.equal(fields.work_order.hidden, false);
	assert.equal(doc.purpose, "Material Transfer for Manufacture");
});

test("a generated quality release has a visible read-only transfer type and can pass mandatory checks", () => {
	const fields = renderStockEntry({
		purpose: "Material Transfer", stock_entry_type: "Material Transfer",
		custom_quality_inspection: "QI-TEST", items: [{ custom_aki_release_kind: "Accepted" }],
	});
	for (const name of ["custom_stock_direction", "custom_stock_reason"]) {
		assert.equal(fields[name].hidden, true);
		assert.equal(fields[name].reqd, 0);
	}
	assert.equal(fields.stock_entry_type.hidden, false);
	assert.equal(fields.stock_entry_type.read_only, 1);
});

test("manual entry and production receipt retain their movement selectors", () => {
	const manufacturing = { purpose: "Manufacture", custom_quality_inspection: "QI-TEST", custom_stock_reason: "生产入库" };
	for (const doc of [{}, manufacturing]) {
		const fields = renderStockEntry(doc);
		for (const name of ["custom_stock_direction", "custom_stock_reason"]) {
			assert.equal(fields[name].hidden, false);
			assert.equal(fields[name].reqd, 1);
		}
	}
});

test("a submitted automatic receipt hides empty manual selectors without hiding historical values", () => {
	const fields = renderStockEntry({
		docstatus: 1, purpose: "Material Receipt", stock_entry_type: "Material Receipt",
		custom_excel_source_row: 12, custom_excel_receipt_type: "Original type",
	});
	assert.equal(fields.custom_stock_direction.hidden, true);
	assert.equal(fields.custom_stock_reason.hidden, true);
	assert.equal(fields.custom_excel_receipt_type.hidden, false);
	assert.equal(fields.custom_stock_history_section.hidden, false);
});

test("production rows display signed stock quantities without changing the editable quantity", () => {
	const context = vm.createContext({
		frappe: {ui: {form: {on() {}}}},
		__: (message, args = []) => message.replace(/\{(\d+)\}/g, (_, index) => args[index]),
		flt: value => Number(value || 0), precision: () => 3,
		format_number: (qty, _format, digits) => qty.toFixed(digits),
	});
	vm.runInContext(fs.readFileSync(require.resolve("../stock_entry_labor.js"), "utf8"), context);
	const movement = (changes = {}, doc = {}) => context.manufacture_movement({
		item_code: "part", qty: 20, conversion_factor: 1, transfer_qty: 20, stock_uom: "Nos", uom: "Nos", ...changes,
	}, doc);
	assert.equal(movement({is_finished_item: 1, t_warehouse: "QC"}), "Finished goods receipt +20 Nos");
	assert.equal(movement({s_warehouse: "WIP"}), "Material consumption −20 Nos");
	assert.equal(movement({s_warehouse: "WIP", qty: 2.5, conversion_factor: 3}), "Material consumption −7.500 Nos");
	assert.equal(movement({s_warehouse: "WIP", qty: 0}), "Material consumption −0 Nos");
	assert.equal(movement({s_warehouse: "WIP", qty: 99}, {docstatus: 1}), "Material consumption −20 Nos");
	const headers = {from_warehouse: "WIP", to_warehouse: "QC"};
	const both = {s_warehouse: "WIP", t_warehouse: "QC"};
	assert.equal(movement(both), "Material consumption −20 Nos");
	assert.equal(movement({...both, is_finished_item: 1}), "Finished goods receipt +20 Nos");
	assert.equal(movement({...both, type: "Co-Product"}), "Co-product receipt +20 Nos");
	assert.equal(movement({}, headers), "Material consumption −20 Nos");
	assert.equal(movement({is_finished_item: 1}, headers), "Finished goods receipt +20 Nos");
	assert.equal(movement({t_warehouse: "QC"}, headers), "Select a source warehouse");
	assert.equal(movement({s_warehouse: "WIP", is_finished_item: 1}, headers), "Select a target warehouse");
	assert.equal(movement({t_warehouse: "QC", type: "By-Product"}), "By-product receipt +20 Nos");
	assert.equal(movement({t_warehouse: "QC", is_legacy_scrap_item: 1}), "Scrap receipt +20 Nos");
	assert.equal(movement({}), "Select a source warehouse");
	assert.equal(movement({s_warehouse: "WIP", uom: "Box", conversion_factor: 0}), "Waiting for stock unit");
});

test("warehouse edits refresh only mounted manufacture rows on each grid page", () => {
	let handlers;
	const sandbox = {
		frappe: {ui: {form: {on(dt, options) { if (dt === "Stock Entry") handlers = options; }}}},
		__: (text, args = []) => text.replace(/\{(\d+)\}/g, (_, i) => args[i]),
		flt: v => Number(v || 0), precision: () => 3, format_number: String,
	};
	vm.runInNewContext(fs.readFileSync(require.resolve("../stock_entry_labor.js"), "utf8"), sandbox);
	const labels = [];
	const makeRow = (idx, output) => ({
		doc: {idx, item_code: "ITEM", qty: 2, uom: "Nos", stock_uom: "Nos", is_finished_item: output},
		columns: {item_code: {children: () => ({length: 1, text: s => { labels[idx] = s; }})}},
	});
	const grid = {grid_rows: [], wrapper: {children: () => ({length: 1, text() {}})}};
	const frm = {fields_dict: {items: {grid}}, is_new: () => false,
		doc: {purpose: "Manufacture", from_warehouse: "WIP", to_warehouse: "QC"}};
	grid.grid_rows[50] = makeRow(51, false);
	handlers.from_warehouse(frm);
	assert.equal(labels[51], "Material consumption −2 Nos");
	frm.doc.from_warehouse = "";
	handlers.from_warehouse(frm);
	assert.equal(labels[51], "Select a source warehouse");
	delete grid.grid_rows[50];
	grid.grid_rows[0] = makeRow(1, true);
	handlers.to_warehouse(frm);
	assert.equal(labels[1], "Finished goods receipt +2 Nos");
});
