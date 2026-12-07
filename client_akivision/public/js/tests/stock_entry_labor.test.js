const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

function renderStockEntry(doc) {
	let stockEntry;
	vm.runInNewContext(fs.readFileSync(require.resolve("../stock_entry_labor.js"), "utf8"), {
		$: () => ({ addClass() {} }),
		frappe: { ui: { form: { on(doctype, handlers) { stockEntry = handlers; } } } },
	});
	const fields = {};
	stockEntry.refresh({
		doc,
		is_new: () => true,
		fields_dict: {},
		layout: {},
		refresh_field() {},
		get_field() {},
		set_df_property(field, key, value) { (fields[field] ??= {})[key] = value; },
		toggle_display(fieldnames, visible) {
			for (const name of [].concat(fieldnames)) this.set_df_property(name, "hidden", !visible);
		},
	});
	return fields;
}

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
