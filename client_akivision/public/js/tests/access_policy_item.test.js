const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

async function run() {
	let handler, button, dialog, selected;
	const messages = [];
	let rows = [{ name: "ROW-A", supplier: "SUPPLIER-A" }, { name: "ROW-B", supplier: "SUPPLIER-B" }];
	let calls = 0;
	const context = {
		__: (value) => value,
		open_item_supplier_pricing_dialog: (frm, row) => { selected = row; },
		frappe: {
			boot: { aki_permission_policy: { enabled: true } },
			user: { has_role: () => true },
			msgprint: (message) => messages.push(message),
			call: async () => { calls++; return { message: rows }; },
			ui: { form: { on: (dt, hooks) => { handler = hooks.refresh; } },
				Dialog: class {
					constructor(options) { dialog = this; this.options = options; }
					show() { this.visible = true; }
					hide() { this.visible = false; }
				},
			},
		},
	};
	vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../access_policy_item.js"), "utf8"), context);
	const frm = { doc: { name: "ITEM-A" }, is_new: () => false, is_dirty: () => false,
		add_custom_button: (label, action) => { button = action; } };
	handler(frm);
	assert.equal(typeof button, "function");
	await button();
	assert.equal(dialog.visible, true);
	dialog.options.primary_action({ supplier: "SUPPLIER-B" });
	assert.equal(selected.name, "ROW-B");
	frm.is_dirty = () => true;
	await button();
	assert.equal(calls, 1);
	assert.match(messages.at(-1), /Save the item/);
	frm.is_dirty = () => false;
	rows = [];
	await button();
	assert.match(messages.at(-1), /No supplier/);
	button = undefined;
	context.frappe.boot.aki_permission_policy.enabled = false;
	handler(frm);
	assert.equal(button, undefined);
	console.log("Supplier price entry UI: 4 scenarios passed");
}

run().catch((error) => { console.error(error); process.exitCode = 1; });
