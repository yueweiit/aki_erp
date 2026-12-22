const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const parent = "Purchase Order";
const child = "Purchase Order Item";
const source = fs.readFileSync(path.join(__dirname, "../purchase_order_pricing.js"), "utf8");

function setup({ company = "A", docstatus = 0 } = {}) {
	const hooks = {}, events = {}, buttons = {}, pending = [], messages = [];
	const items = ["a", "b"].map((name, i) => ({ name, item_code: "Part", idx: i + 1, rate: 20 }));
	const locals = { [child]: { a: items[0], b: items[1] } };
	let timer;
	const label = {length: 1, remove() {}, text() {}, show() {}, hide() {}, html(value) { this.content = value; return this; }, empty() { return this; }};
	const $wrapper = {0: { addEventListener: (name, handler) => { events[name] = handler; } }, find: () => label};
	const grid = {grid_rows_by_docname: {}, get_selected_children: () => [items[0]]};
	const frm = {
		doctype: parent, perm: [{write: 1}], doc: {doctype: parent, company, docstatus, supplier: "S", items},
		fields_dict: {items: {$wrapper, grid}}, dirty() {}, refresh_field() {}, remove_custom_button() {},
		add_custom_button: (label, action) => { buttons[label] = action; },
	};
	const frappe = {
		boot: {aki_amount_protection: {enabled: true, purchase_entry: {[parent]: ["A"]}}},
		meta: {has_field: () => true}, utils: {escape_html: String},
		ui: {form: {on: (dt, handlers) => { hooks[dt] = handlers; }}},
		call: ({args}) => new Promise(resolve => pending.push({args, resolve})),
		msgprint: message => messages.push(message),
	};
	vm.runInNewContext(source, {
		frappe, locals, __: String, flt: Number, format_number: String, format_currency: String,
		setTimeout: (fn, delay) => { if (delay) timer = fn; else fn(); }, clearTimeout: () => { timer = null; },
	});
	hooks[parent].refresh(frm);
	const edit = (row, rate, type = "change") => {
		events[type]({type, target: {value: String(rate), matches: () => true, closest: () => ({dataset: {name: row.name}})}});
		row.rate = rate;
		hooks[child].rate(frm, child, row.name);
	};
	return {frm, hooks, pending, messages, items, edit, label, tick: () => timer(),
		restore: buttons["Restore Automatic Pricing"]};
}

const quote = (...names) => ({message: {
	row_updates: names.map(name => ({name, item_code: "Part", rate: 16, price_list_rate: 16, total_stock_qty: 5})),
}});

test("late quote cannot replace input, and quantity repricing skips negotiated lines", async () => {
	const {items: [a, b], edit, tick, pending, hooks, frm} = setup();
	hooks[child].qty(frm);
	const late = tick();
	edit(a, 12.75, "input");
	pending.shift().resolve(quote("a", "b"));
	await late;
	assert.equal(a.rate, 12.75);
	assert.equal(b.rate, 20);
	edit(a, 12.75);
	a.rate = 20;
	hooks[child].rate(frm, child, a.name);
	assert.equal(a.rate, 12.75);
	hooks[child].qty(frm);
	const changed = tick();
	pending.shift().resolve(quote("a", "b"));
	await changed;
	assert.equal(a.rate, 12.75);
	assert.equal(b.rate, 16);
});

test("restore only selected rows with a matching quote and reset choices on supplier change", async () => {
	const {items: [a, b], edit, restore, pending, messages, hooks, frm} = setup();
	edit(a, 11);
	edit(b, 12);
	const missing = restore();
	pending.shift().resolve(quote());
	await missing;
	assert.match(messages[0], /No matching/);
	assert.equal(a.custom_aki_manual_price, 1);
	const found = restore();
	const request = pending.shift();
	assert.equal(request.args.purchase_order.items[0].custom_aki_manual_price, 0);
	assert.equal(a.custom_aki_manual_price, 1);
	request.resolve(quote("a", "b"));
	await found;
	assert.equal(a.custom_aki_manual_price, 0);
	assert.equal(a.rate, 16);
	assert.equal(b.rate, 12);
	hooks[parent].supplier(frm);
	assert.equal(b.rate, 0);
	assert.equal(b.custom_aki_manual_price, 0);
});

test("submitted and unauthorized orders have no restore action or pricing requests", () => {
	for (const scenario of [{docstatus: 1}, {company: "Other"}]) {
		const {items: [a], restore, edit, pending} = setup(scenario);
		edit(a, 10);
		assert.equal(restore, undefined);
		assert.equal(a.custom_aki_manual_price, undefined);
		assert.equal(pending.length, 0);
	}
});

test("a tier lost during native repricing clears only the previous automatic price", async () => {
	const {items: [a, b], edit, tick, pending, hooks, frm} = setup();
	edit(b, 17);
	const priced = tick();
	const first = quote("a");
	first.message.row_updates[0].pricing_rules = '["PR-5"]';
	pending.shift().resolve(first);
	await priced;
	assert.equal(a.rate, 16);
	a.pricing_rules = "";
	a.qty = 2;
	hooks[child].qty(frm);
	const change = tick();
	const request = pending.shift();
	assert.equal(request.args.purchase_order.items[0].__aki_previous_rules, '["PR-5"]');
	request.resolve({message: {
		row_updates: [{name: a.name, item_code: a.item_code, rate: 0, price_list_rate: 0, pricing_rules: ""}],
		unmatched_rows: [a.name], warnings: ["No matching supplier price."],
	}});
	await change;
	assert.equal(a.rate, 0);
	assert.equal(a.price_list_rate, 0);
	assert.equal(a.__aki_previous_rules, "");
	assert.equal(b.rate, 17);
	assert.equal(b.custom_aki_manual_price, 1);
});

test("re-entering the same rate after changing item confirms the new pricing context", () => {
	const {items: [row], edit, hooks, frm} = setup();
	frm.doc.currency = "CNY";
	row.uom = "Nos";
	edit(row, 12.75);
	row.item_code = "Other";
	hooks[child].item_code(frm, child, row.name);
	assert.equal(row.__aki_price_context, undefined);
	assert.equal(row.rate, 0);
	edit(row, 12.75);
	assert.deepEqual(Array.from(row.__aki_price_context), ["A", "S", "CNY", "Other", "Nos"]);
	assert.equal(row.custom_aki_agreed_rate, 12.75);
});

test("price note separates unit rates while showing the total in stock units", async () => {
	const {items: [a, b], tick, pending, hooks, frm, label} = setup();
	Object.assign(a, {uom: "Nos", stock_uom: "Nos", rate: 19});
	Object.assign(b, {uom: "Box", stock_uom: "Nos", rate: 140});
	hooks[child].qty(frm);
	const change = tick();
	const result = quote("a", "b");
	result.message.row_updates[1].rate = 120;
	pending.shift().resolve(result);
	await change;
	assert.match(label.content, /5 Nos.*19\/Nos → 16\/Nos/);
	assert.match(label.content, /5 Nos.*140\/Box → 120\/Box/);
	assert.equal(label.content.match(/<li>/g).length, 2);
});
