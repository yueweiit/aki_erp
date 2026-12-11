const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

const script = fs.readFileSync(require.resolve("../sample_custody.js"), "utf8");

function form(type, load) {
	const handlers = {}, queries = {};
	const row = {doctype: type + " Item", name: "r"};
	const grid = {update_docfield_property() {}};
	const frm = {doc: {company: "A", docstatus: 0, items: [row]}, fields_dict: {items: {grid}},
		set_intro(message) { this.intro = message; }, refresh_field() {}, set_query(field, table, query) { queries[field] = query; }};
	const context = {__: s => s, locals: {[row.doctype]: {r:row}}, frappe: {
		xcall: (_, args) => load(args.company),
		ui: {form: {on(dt, methods) { handlers[dt] = methods; }}},
		model: {async set_value(dt, id, key, value) {
			for (const [field, current] of Object.entries(typeof key === "string" ? {[key]: value} : key)) {
				if (row[field] === current) continue;
				row[field] = current;
				await handlers[dt]?.[field]?.(frm, dt, id);
			}
		}}
	}};
	vm.runInNewContext(script, context);
	context.registerSampleWarehouses(type);
	handlers[type].setup(frm);
	return {frm, row, queries, events:handlers[type],
		set: (field, value) => context.frappe.model.set_value(row.doctype, row.name, field, value),
		fillOrigin: () => context.fillSampleRow(frm, row.doctype, row.name, "Sample Loan In Item", "loan_in_item")};
}

test("only the accessible physical warehouse defaults, preserving a choice when several are available", async () => {
	let stores = ["Storage A"];
	const {frm,row,queries,events} = form("Sample Loan Out", async () => ({storages:stores}));
	await events.refresh(frm);
	assert.equal(row.source_warehouse, "Storage A");
	assert.equal(row.loan_warehouse, undefined);
	stores = ["Storage A", "Storage B"];
	row.source_warehouse = "Storage B";
	await events.refresh(frm);
	assert.equal(row.source_warehouse, "Storage B");
	row.source_warehouse = "";
	await events.refresh(frm);
	assert.equal(row.source_warehouse, "");
	assert.equal(queries.source_warehouse().filters.custom_aki_is_sample_warehouse, 1);
	assert.equal(queries.item_code(null,row.doctype,"r").filters.warehouse, "");
});

test("late warehouse defaults cannot overwrite a row after its company changes", async () => {
	let finish;
	const {frm,row,events} = form("Sample Loan In", company => company === "A"
		? new Promise(resolve => {finish = resolve;}) : Promise.resolve({storages:["B only"]}));
	const first = events.refresh(frm);
	frm.doc.company = "B";
	await events.company(frm);
	finish({storages:["A only"]});
	await first;
	assert.equal(row.loan_warehouse, "B only");
});

test("a saved warehouse that lost its designation remains visible until the operator selects a replacement", async () => {
	for (const [type, field] of [["Sample Loan In", "loan_warehouse"], ["Sample Loan Out", "source_warehouse"]]) {
		const {frm, row, events, set} = form(type, async () => ({storages:["Storage A"]}));
		Object.assign(row, {[field]: "Storage B", sample_number: "00017", loan_in_item: "line-2"});
		await events.refresh(frm);
		assert.equal(row[field], "Storage B");
		assert.match(frm.intro, /no longer available/);
		await set(field, "Storage A");
		assert.equal(frm.intro, "");
		assert.equal(row.sample_number, "00017");
		assert.equal(row.loan_in_item, "line-2");
	}
});

test("scanning before choosing an item and defaulting the warehouse preserves the scanned number", async () => {
	const {frm, row, events, queries, set} = form("Sample Loan Out", async () => ({storages:["A"]}));
	await set("sample_number", "00017");
	await set("item_code", "ITEM");
	await events.refresh(frm);
	assert.equal(row.sample_number, "00017");
	const {filters} = queries.loan_in_item(null, row.doctype, row.name);
	assert.equal(filters.warehouse, "A");
	assert.equal(filters.sample_number, "00017");
	assert.equal(filters.onward, 1);
});

test("a late original row lookup cannot overwrite a newer scan or switch the selected item", async () => {
	let resolve;
	const {row, set, fillOrigin} = form("Sample Loan Out", () => new Promise(done => {resolve = done;}));
	Object.assign(row, {loan_in_item:"line", item_code:"I1", source_warehouse:"W", sample_number:"001"});
	const pending = fillOrigin();
	await set("sample_number", "002");
	resolve({item_code:"I2", sample_number:"001", serial_no:null});
	await pending;
	assert.equal(row.sample_number, "002");
	assert.equal(row.item_code, "I1");
	const next = fillOrigin();
	resolve({item_code:"I1", sample_number:null, serial_no:null});
	await next;
	assert.equal(row.sample_number, "002");
});
