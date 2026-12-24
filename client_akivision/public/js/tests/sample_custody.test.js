const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

const script = fs.readFileSync(require.resolve("../sample_custody.js"), "utf8");

test("sales sees only the handler, dates, quantities and status beside the loan number", () => {
	const source = fs.readFileSync(require.resolve("../sample_loan_list.js"), "utf8");
	const frappe = {boot:{aki_permission_policy:{}}, listview_settings:{}, meta:{
		get_docfield: (_,fieldname) => ({fieldname}),
	}};
	const ctx = vm.createContext({frappe, __:s=>s});
	vm.runInContext(source, ctx);
	const warehouse = {link_field_title_fields:{handled_by:"full_name", customer:"customer_name"}};
	frappe.listview_settings["Sample Loan Out"].onload(warehouse);
	assert.deepEqual(warehouse.link_field_title_fields, {customer:"customer_name"});
	assert.equal(warehouse.setup_columns, undefined);
	frappe.listview_settings = {};
	frappe.boot.aki_permission_policy.sales_samples = true;
	vm.runInContext(source, ctx);
	vm.runInContext(source, ctx);
	frappe.utils = {escape_html: value => value.replaceAll("<", "&lt;")};
	const out = frappe.listview_settings["Sample Loan Out"];
	assert.ok(out.add_fields.includes("loaned_by"));
	assert.match(out.formatters.handled_by("", {}, {loaned_by:"<old>"}), /&lt;old/);
	frappe.boot.user_info = {seller:{fullname:"Seller Name"}};
	assert.match(out.formatters.handled_by("seller", {}, {}), /Seller Name/);
	for (const [dt, handler] of [["Sample Loan In","loaned_by"],["Sample Loan Out","handled_by"]]) {
		const list = {setup_columns(){this.columns=[{type:"Subject",df:{fieldname:"name"}},{type:"Field",df:{fieldname:"phone"}}];}, render_header(){}};
		list.link_field_title_fields = {[handler]:"full_name"};
		frappe.listview_settings[dt].onload(list);
		assert.deepEqual(list.link_field_title_fields, {});
		list.setup_columns();
		assert.deepEqual(list.columns.map(col=>col.df.fieldname),
			["name",handler,"loan_date","expected_return_date","total_qty","returned_qty","status"]);
		assert.deepEqual([...frappe.listview_settings[dt+" Return"].add_fields],
			[dt === "Sample Loan Out" ? "sample_loan_out" : "sample_loan_in", "return_date", "return_qty", "status"]);
	}
});

test("read-only loans link to their returns without offering processing or changing a draft", async () => {
	for (const type of ["Sample Loan Out", "Sample Loan In"]) {
		const out = type.endsWith("Out");
		const handlers = [], buttons = new Map();
		let route;
		const frappe = {ui:{form:{on(dt, events){if(dt===type) handlers.push(events);}}},
			model:{can_read:()=>true,can_create:()=>true},set_route:(...args)=>{route=args;}};
		const ctx = vm.createContext({frappe, __:s=>s, flt:Number});
		const name = type.toLowerCase().replaceAll(" ","_");
		vm.runInContext(script,ctx);
		vm.runInContext(fs.readFileSync(require.resolve(`../../../client_akivision/doctype/${name}/${name}.js`),"utf8"),ctx);
		const frm = {doc:{company:"Co",name:"L-01",docstatus:0,status:"Loaned",total_qty:3,returned_qty:1,
			items:[{serial_no:"S-1"}]}, perm:[{write:0}], is_new:()=>false,
			fields_dict:{items:{grid:{update_docfield_property(){}}}},set_query(){},refresh_field(){},
			add_custom_button:(label,action)=>buttons.set(label,action)};
		for (const h of handlers) await h.refresh(frm);
		assert.equal(buttons.size,0);
		frm.doc.docstatus = 1;
		for (const h of handlers) await h.refresh(frm);
		assert.equal(buttons.size,1);
		buttons.get(out ? "View Sample Receipts" : "View Sample Returns")();
		assert.deepEqual(route.slice(0,2),["List", type+" Return"]);
		assert.deepEqual({...route[2]}, {[name]:"L-01"});
		frm.perm[0].write = 1;
		for (const h of handlers) await h.refresh(frm);
		assert.ok(buttons.has(out ? "Receive Lent Samples" : "Return to Original Lender"));
		assert.equal(buttons.has("Convert to Sales"),out);
		frappe.boot = {aki_amount_protection: {enabled: true}};
		buttons.clear();
		for (const h of handlers) await h.refresh(frm);
		assert.ok(buttons.has(out ? "Receive Lent Samples" : "Return to Original Lender"));
		assert.ok(buttons.has(out ? "View Sample Receipts" : "View Sample Returns"));
		assert.equal(buttons.has("Convert to Sales"),false);
	}
});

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
