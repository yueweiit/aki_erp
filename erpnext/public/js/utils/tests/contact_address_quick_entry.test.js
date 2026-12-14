const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

class QuickEntryForm {
	constructor(doctype, after_insert, init_callback, doc) {
		this.doc = doc;
		this.values = {};
	}

	get_value(fieldname) {
		return this.values[fieldname];
	}

	update_doc() {
		for (const [fieldname, value] of Object.entries(this.values)) {
			if (value) this.doc[fieldname] = value;
		}
		return this.doc;
	}
}

const forms = { QuickEntryForm };
const context = vm.createContext({
	frappe: { provide() {}, ui: { form: forms } },
	is_null: (value) => value == null || String(value).trim() === "",
});
for (const file of ["contact_address_quick_entry", "customer_quick_entry", "supplier_quick_entry"]) {
	vm.runInContext(readFileSync(path.join(__dirname, "..", file + ".js"), "utf8"), context);
}

test("customer and supplier snapshots use the contact and address fields accepted by the full form", () => {
	for (const type of ["Customer", "Supplier"]) {
		const entry = new forms[type + "QuickEntryForm"](type, null, null, { doctype: type });
		entry.values = {
			map_to_first_name: "Alex",
			map_to_last_name: "Lee",
			email_address: "alex@example.invalid",
			mobile_number: "13800000000",
			country_address: "China",
			address_line1: "Example street",
			city: "Dongguan",
		};
		assert.deepEqual(entry.update_doc(), {
			...entry.values,
			doctype: type,
			first_name: "Alex",
			last_name: "Lee",
			email_id: "alex@example.invalid",
			mobile_no: "13800000000",
			country: "China",
			address_line1: "Example street",
			city: "Dongguan",
		});
	}
});

test("clearing a contact alias after a save attempt uses the original value", () => {
	const entry = new forms.SupplierQuickEntryForm("Supplier", null, null, { country: "China" });
	entry.values = { email_address: "alex@example.invalid" };
	assert.equal(entry.update_doc().email_id, "alex@example.invalid");
	entry.values.email_address = "";
	const retried = entry.update_doc();
	assert.equal(retried.email_id, undefined);
	assert.equal(retried.country, "China");
});
