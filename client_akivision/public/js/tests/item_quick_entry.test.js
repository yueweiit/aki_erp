const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(require.resolve("../item_quick_entry.js"), "utf8");

function setup(setting = 1, blocked = []) {
	const meta = {
		has_serial_no: { fieldname: "has_serial_no", fieldtype: "Check", default: "0" },
		serial_no_series: { fieldname: "serial_no_series", fieldtype: "Data" },
	};
	class QuickEntryForm {
		constructor(doc, fields = [{ fieldname: "is_stock_item" }]) {
			this.doc = doc;
			this.docfields = fields;
			this.$wrapper = { on: (_event, _selector, handler) => (this.change_field = handler) };
			this.values = {};
		}

		render_dialog() {}
		get_field(name) { return this.docfields.find((field) => field.fieldname === name); }
		set_value(name, value) { this.values[name] = value; }
		set_values(values) { Object.assign(this.values, values); }
	}

	const context = {
		window: {},
		cint: (value) => Number(value) || 0,
		frappe: {
			user_defaults: { enable_serial_and_batch_no_for_item: setting },
			meta: { get_docfield: (_, name) => meta[name] },
			perm: { get_field_display_status: (field) => blocked.includes(field.fieldname) ? "Read" : "Write" },
			ui: { form: { QuickEntryForm } },
		},
	};
	vm.runInNewContext(source, context);
	return { meta, ItemQuickEntry: context.frappe.ui.form.ItemQuickEntryForm };
}

test("only new Item dialogs receive editable serial fields without duplicates", () => {
	const { meta, ItemQuickEntry } = setup();
	const entry = new ItemQuickEntry({ __islocal: 1 });
	entry.render_dialog();
	assert.deepEqual(entry.docfields.map((field) => field.fieldname), [
		"is_stock_item", "has_serial_no", "serial_no_series",
	]);
	assert.notEqual(entry.get_field("has_serial_no"), meta.has_serial_no);
	assert.equal(entry.get_field("has_serial_no").default, "0");

	const customized_entry = new ItemQuickEntry({ __islocal: 1 }, [
		{ fieldname: "is_stock_item" }, meta.has_serial_no,
	]);
	customized_entry.render_dialog();
	assert.equal(customized_entry.docfields.filter((field) => field.fieldname === "has_serial_no").length, 1);

	const edit = new ItemQuickEntry({ name: "EXISTING" });
	edit.render_dialog();
	assert.equal(edit.get_field("has_serial_no"), undefined);
});

test("the site setting and field permissions control availability", () => {
	for (const [setting, blocked] of [[0, []], [1, ["has_serial_no"]]]) {
		const { ItemQuickEntry } = setup(setting, blocked);
		const entry = new ItemQuickEntry({ __islocal: 1 });
		entry.render_dialog();
		assert.equal(entry.get_field("has_serial_no"), undefined);
		assert.equal(entry.get_field("serial_no_series"), undefined);
	}
});

test("turning off tracking or inventory clears the applicable options", () => {
	const { ItemQuickEntry } = setup();
	const entry = new ItemQuickEntry({ __islocal: 1 });
	entry.render_dialog();
	entry.values = { has_serial_no: 0, serial_no_series: "SAMPLE.#####" };
	entry.change_field({ target: { checked: false, dataset: { fieldname: "has_serial_no" } } });
	assert.deepEqual(entry.values, { has_serial_no: 0, serial_no_series: "" });

	entry.values = { has_serial_no: 1, serial_no_series: "SAMPLE.#####" };
	entry.change_field({ target: { checked: false, dataset: { fieldname: "is_stock_item" } } });
	assert.deepEqual(entry.values, { has_serial_no: 0, serial_no_series: "" });
});
