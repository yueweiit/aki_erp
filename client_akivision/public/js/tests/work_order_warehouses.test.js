const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

function noteField() {
	const label = {
		length: 1, value: "",
		text(value) { this.value = value; return this; },
		toggleClass() { return this; },
		remove() { this.value = ""; },
	};
	return {length: 1, label, children: () => label};
}

function workForm(doc) {
	let timer;
	const handlers = {};
	const states = {QC: "Quarantine", Reject: "Rejected", Main: "Available", WIP: "Available"};
	const sandbox = {
		setTimeout(fn) { timer = fn; return 1; }, clearTimeout() {},
		flt: v => Number(v || 0),
		__: (s, args = []) => s.replace(/\{(\d+)\}/g, (_, i) => args[i]),
		frappe: {
			ui: {form: {on(dt, events) { handlers[dt] = events; }}},
			model: {can_read: () => true, with_doctype: async () => {}},
			meta: {has_field: () => true},
			xcall: async (_method, args) => args.filters.name[1].map(name => ({name, custom_aki_stock_state: states[name]})),
		},
	};
	vm.runInNewContext(fs.readFileSync(require.resolve("../work_order_warehouses.js"), "utf8"), sandbox);
	const grid = {wrapper: noteField(), grid_rows: []};
	const frm = {doc: {name: "WO", company: "QA", ...doc}, fields_dict: {required_items: {grid}}};
	async function trigger(doctype, event) {
		handlers[doctype][event](frm);
		timer();
		await new Promise(setImmediate);
	}
	function mount(index, row) {
		const field = noteField();
		grid.grid_rows[index] = {doc: row, columns: {source_warehouse: field}};
		return field.label;
	}
	return {frm, grid, mount, trigger};
}

test("job cards warn on their effective source, including material rows on page two", async () => {
	const row = {idx: 51, item_code: "RAW-51", required_qty: 1, operation_row_id: 1,
		source_warehouse: "Main", include_item_in_manufacturing: 0};
	const op = {idx: 1, operation: "Assembly"};
	const {frm, mount, grid, trigger} = workForm({transfer_material_against: "Job Card",
		source_warehouse: "QC", wip_warehouse: "WIP", operations: [op], required_items: [row]});
	const note = mount(50, row);
	await trigger("Work Order", "refresh");
	assert.match(note.value, /QC \(Quarantine stock\)/);
	assert.match(grid.wrapper.label.value, /work order source warehouse QC/);

	op.source_warehouse = "Reject";
	await trigger("Work Order Operation", "source_warehouse");
	assert.match(grid.wrapper.label.value, /Operation 1 \(Assembly\) uses source warehouse Reject/);
	op.source_warehouse = "Main";
	await trigger("Work Order Operation", "source_warehouse");
	assert.equal(note.value, "Available stock");
	assert.equal(grid.wrapper.label.value, "");

	op.source_warehouse = null;
	frm.doc.source_warehouse = null;
	row.source_warehouse = "Reject";
	row.operation_row_id = 2;
	row.operation = "Assembly";
	delete grid.grid_rows[50];
	row.idx = 1;
	const first = mount(0, row);
	await trigger("Work Order Item", "required_items_move");
	assert.equal(first.value, "Rejected stock");
	assert.match(grid.wrapper.label.value, /Row 1 \(RAW-51\): Reject/);
	row.operation = "Other";
	await trigger("Work Order Item", "operation");
	assert.equal(grid.wrapper.label.value, "");
	assert.equal(first.value, "");
});

test("semi-finished backflush checks its WIP selection and direct consumption checks the card's source", async () => {
	const row = {idx: 1, item_code: "RAW", operation: "Assembly", required_qty: 1, source_warehouse: "Reject"};
	const op = {idx: 1, operation: "Assembly", source_warehouse: "Main", wip_warehouse: "QC",
		skip_material_transfer: 1, backflush_from_wip_warehouse: 1};
	const {frm, grid, mount, trigger} = workForm({track_semi_finished_goods: 1, skip_transfer: 1,
		from_wip_warehouse: 1, operations: [op], required_items: [row]});
	const note = mount(0, row);
	await trigger("Work Order", "refresh");
	assert.match(grid.wrapper.label.value, /Operation 1 \(Assembly\) uses WIP warehouse QC/);
	assert.match(note.value, /QC \(Quarantine stock\)/);
	frm.doc.wip_warehouse = "WIP";
	await trigger("Work Order", "wip_warehouse");
	assert.equal(grid.wrapper.label.value, "");
	assert.match(note.value, /WIP \(Available stock\)/);
	op.backflush_from_wip_warehouse = 0;
	frm.doc.wip_warehouse = "QC";
	await trigger("Work Order Operation", "backflush_from_wip_warehouse");
	assert.equal(grid.wrapper.label.value, "");
	assert.match(note.value, /Main \(Available stock\)/);
});
