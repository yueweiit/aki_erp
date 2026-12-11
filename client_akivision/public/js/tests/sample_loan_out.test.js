const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../../../client_akivision/doctype/sample_loan_out/sample_loan_out.js"), "utf8");

test("changing the selected serials refreshes the order reference fields for their customers", async () => {
	let dialog, submission;
	class Dialog {
		constructor(options) { Object.assign(this, options); }
		show() { dialog = this; }
		refresh_dependency() { this.refreshed = true; }
	}
	const context = {
		registerSampleWarehouses() {},
		__: text => text,
		frappe: {
			ui: { Dialog, form: { on() {} } },
			utils: { escape_html: text => text },
			db: { get_value: async () => ({ message: { custom_aki_auto_delivery: 1 } }) },
			call: request => { submission = request.args; },
		},
	};
	vm.runInNewContext(source, context);
	await context.convert_to_sales({doc: {company: "Sample Company", items: [
		{customer: "A", serial_no: "SN-1"}, {customer: "B", serial_no: "SN-2"},
	]}});
	const [serials, first, second] = dialog.fields;
	const values = {serial_nos: ["SN-2"]};
	serials.onchange();
	assert.equal(dialog.refreshed, true);
	assert.equal(first.depends_on(values), false);
	assert.equal(first.mandatory_depends_on(values), false);
	assert.equal(second.depends_on(values), true);
	assert.equal(second.mandatory_depends_on(values), true);
	dialog.primary_action({serial_nos: ["SN-1", "SN-2"], po_no_0: " A-10 ", po_no_1: "B-20"});
	assert.deepEqual({...submission.customer_orders}, {A: "A-10", B: "B-20"});
});
