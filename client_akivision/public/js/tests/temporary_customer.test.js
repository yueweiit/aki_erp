const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function orderPicker() {
	const dialogs = [];
	const writes = [];
	const titles = [];
	const nativeOption = { value: "native-action" };
	const ControlLink = { link_options: () => [nativeOption] };
	let refresh;
	const ui = {};
	const frappe = {
		provide() {},
		boot: { aki_temporary_customers: true },
		model: { can_create: () => true },
		ui: { form: { ControlLink, on(doctype, handlers) { if (doctype === "Sales Order") refresh = handlers.refresh; } } },
		utils: { add_link_title: (...args) => titles.push(args) },
	};
	const span = { addClass() { return this; }, text() { return [{ outerHTML: "" }]; } };
	const source = fs.readFileSync(path.join(__dirname, "../temporary_customer.js"), "utf8");
	vm.runInNewContext(source, { frappe, client_akivision: { temporary_customer: ui }, __: s => s, $: () => span });
	ui.create = (typed, select) => dialogs.push({ typed, select });
	const control = {
		frm: { doctype: "Sales Order", doc: { customer: "AC001" } },
		df: { fieldname: "customer" },
		input: new EventTarget(),
		$input: {},
		awesomplete: { close() {} },
		display: "New short name",
		get_label_value() { return this.display; },
		input_matches_item() { return false; },
		set_formatted_input(value) { this.display = value; },
		set_value(value) { writes.push(value); this.frm.doc.customer = value; },
	};
	control.frm.fields_dict = { customer: control };
	refresh(control.frm);
	function choose(option, keyCode) {
		const event = new Event("awesomplete-select", { cancelable: true });
		event.text = option;
		event.originalEvent = { keyCode, preventDefault() {} };
		control.input.dispatchEvent(event);
		return event.defaultPrevented;
	}
	return { control, options: () => ControlLink.link_options(control), choose, dialogs, writes, titles, frappe };
}

test("opening or cancelling preserves the order customer, and only a confirmed choice writes it", () => {
	const { control, options, choose, dialogs, writes, titles } = orderPicker();
	control.input.dispatchEvent(new Event("input"));
	control.display = "AC001";
	const action = options()[1];
	options();
	assert.equal(choose(action), true);
	assert.equal(dialogs.length, 1);
	assert.equal(dialogs[0].typed, "New short name");
	assert.equal(control.display, "AC001");
	assert.equal(control.frm.doc.customer, "AC001");
	assert.deepEqual(writes, []);
	choose(action);
	dialogs[1].select("TMP-00001", "New short name");
	assert.deepEqual(writes, ["TMP-00001"]);
	assert.deepEqual(titles, [["Customer", "TMP-00001", "New short name"]]);
	choose(action);
	control.frm.doc = { customer: "AC002" };
	dialogs[2].select("TMP-00002", "Late response");
	assert.deepEqual(writes, ["TMP-00001"]);
});

test("native options, unmatched Tab and other links keep their usual selection behaviour", () => {
	const { control, options, choose, dialogs, frappe } = orderPicker();
	const [native, action] = options();
	assert.equal(choose(native), false);
	assert.equal(choose(action, 9), false);
	assert.equal(dialogs.length, 0);
	control.frm.doctype = "Purchase Order";
	assert.equal(options().length, 1);
	control.frm.doctype = "Sales Order";
	control.df.fieldname = "supplier";
	assert.equal(options().length, 1);
	control.df.fieldname = "customer";
	frappe.boot.aki_temporary_customers = false;
	assert.equal(options().length, 1);
});
