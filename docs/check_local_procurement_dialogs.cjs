// Exercise the real list action and shared form validators without saving documents.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const source = path.join(__dirname, "../client_akivision/public/js");

async function preview(requests) {
	const messages = [], calls = [], actions = new Map();
	let dialog;
	const chain = { addClass() { return this; }, find() { return this; }, css() { return this; } };
	const context = {
		client_akivision: { material_issue: {} },
		flt: (value) => Number(value) || 0, cint: (value) => Number(value) || 0,
		__: (text) => text, Promise,
		frappe: {
			provide() {}, listview_settings: {}, utils: { escape_html: String },
			msgprint: (value) => messages.push(value.message || value),
			require: () => Promise.resolve(),
			xcall: (_method, args) => Promise.resolve(requests.find((doc) => doc.name === args.name)),
			call: (args) => { calls.push(args); return Promise.resolve({ message: {} }); },
			ui: {
				form: { on() {} },
				Dialog: function(config) {
					dialog = this;
					Object.assign(this, config, {
						fields_dict: {}, $wrapper: chain, show() {}, hide() {}, get_value: () => [],
					});
				},
			},
		},
	};
	vm.createContext(context);
	for (const filename of ["material_request_workflow.js", "material_request_workflow_list.js"]) {
		vm.runInContext(fs.readFileSync(path.join(source, filename), "utf8"), context, { filename });
	}
	context.frappe.listview_settings["Material Request"].onload({
		page: { add_action_item: (label, action) => actions.set(label, action) },
		get_checked_items: () => requests.map((doc) => doc.name), refresh() {},
	});
	actions.get("Issue Materials")();
	await new Promise(setImmediate);
	assert(dialog, "The real batch list action must open the issue dialog");
	const tables = dialog.fields.filter((field) => field.fieldtype === "Table");
	return {
		tables, calls, messages,
		submit() { dialog.primary_action(Object.fromEntries(tables.map((field) => [field.fieldname, field.data]))); },
	};
}

function request(name, type = "Material Issue") {
	return {
		name, docstatus: 1, status: "Pending", material_request_type: type, per_ordered: 0,
		items: [1, 2].map((index) => ({
			name: `${name}-${index}`, item_code: "item", stock_qty: 5, qty: 5, ordered_qty: 0,
			conversion_factor: 1, uom: "Nos", stock_uom: "Nos", warehouse: "warehouse",
		})),
	};
}

(async () => {
	let test = await preview([request("first")]);
	test.tables[0].data[0].qty = 2;
	test.tables[0].data[1].qty = 0;
	test.submit();
	assert.equal(test.calls.length, 1);
	assert.equal(test.calls[0].args.items.first.length, 1);
	assert.equal(test.calls[0].args.items.first[0].qty, 2);

	test = await preview([request("skip"), request("keep")]);
	test.tables[0].data.forEach((row) => { row.qty = 0; });
	test.submit();
	assert.equal(test.calls.length, 1);
	assert.equal(JSON.stringify(test.calls[0].args.material_requests), JSON.stringify(["keep"]));
	assert.equal(test.calls[0].args.items.skip, undefined);

	test = await preview([request("zero")]);
	test.tables[0].data.forEach((row) => { row.qty = 0; });
	test.submit();
	assert.equal(test.calls.length, 0);
	assert(test.messages.includes("没有可发料的明细"));

	for (const change of [
		(row) => { row.qty = 6; },
		(row) => { row.s_warehouse = ""; },
	]) {
		test = await preview([request("invalid")]);
		change(test.tables[0].data[0]);
		test.submit();
		assert.equal(test.calls.length, 0);
		assert.equal(test.messages.length, 1);
	}

	test = await preview([request("transfer", "Material Transfer for Manufacture")]);
	test.tables[0].data[0].t_warehouse = "";
	test.submit();
	assert.equal(test.calls.length, 0);
	assert.equal(test.messages.length, 1);

	test = await preview([request("normal")]);
	test.submit();
	assert.equal(test.calls.length, 1);
	assert.equal(test.calls[0].args.items.normal.length, 2);
	console.log(JSON.stringify({ passed: true, checks: 7, scope: "batch list action and real form validation" }));
})().catch((error) => { console.error(error); process.exitCode = 1; });
