const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../list_identifier_columns.js"), "utf8");
const field = (fieldname, type = "Field") => ({
	type, df: { fieldname, fieldtype: "Data", label: fieldname === "name" ? "ID" : fieldname },
});
const names = view => view.columns.map(column => column.df?.fieldname || column.type);
const legacy = "custom_order_number";

function view(doctype, columns, autoname = "naming_series:") {
	class ListView {
		render_header(refresh = false) {
			if (refresh || !this.header) this.header = names(this);
			return this.header;
		}
		render_list() { this.render_header(); return this.columns; }
		setup_sort_selector() {
			if (this.hide_sort_selector) return;
			const options = ["name", legacy, "po_no"].map(fieldname => ({fieldname}));
			const wrapper = {find: selector => ({
				closest: () => ({remove: () => { this.removed_sort_option = selector; }}),
			})};
			this.sort_selector = {args: {options}, wrapper, sort_by: this.sort_by, sort_order: this.sort_order};
		}
		validate_filters(filters) {
			return filters.filter((f, i) => f[1] !== "unknown" && filters.findIndex(other => other[1] === f[1]) === i);
		}
		setup_filter_area() {
			if (this.hide_filters) return;
			const advanced = [];
			const quick = new Map();
			this.filter_area = {
				set_standard_filter: filters => {
					const non_standard_filters = [];
					for (const filter of filters) {
						if (filter[1] in this.page.fields_dict && filter[2] === "=") quick.set(filter[1], filter);
						else non_standard_filters.push(filter);
					}
					return { non_standard_filters, promise: Promise.resolve() };
				},
				add: async filters => {
					const { non_standard_filters, promise } = this.filter_area.set_standard_filter(filters);
					await promise;
					advanced.push(...non_standard_filters);
				},
				set: filters => this.filter_area.add(filters),
				get: () => {
					const filters = [...advanced, ...quick.values()];
					const value = this.page.fields_dict[legacy]?.get_value?.();
					if (value) filters.push(["Sales Order", legacy, "=", value]);
					return filters;
				},
				remove_filters: filters => filters,
			};
			if (this.filters?.length) return this.filter_area.set(this.filters);
		}
	}
	class Filter {
		make_select() {
			const options = [["Sales Order", "name"], ["Sales Order", legacy], ["Sales Order", "po_no"],
				["Sales Order Item", legacy]].map(([doctype, fieldname]) => ({doctype, fieldname}));
			this.fieldselect = {
				options, awesomplete: {list: options}, fields_by_name: {"Sales Order": {[legacy]: {}}},
			};
			this.selection = this.fieldname;
		}
	}
	const frappe = { views: { ListView }, ui: { Filter }, meta: { docfield_map: {} } };
	vm.runInNewContext(script, { frappe, __: text => text });
	return Object.assign(new ListView(), {
		frappe, doctype, columns, meta: { autoname }, data: [], settings: {}, view_name: "List", list_view_settings: {},
		page: { fields_dict: { name: {} } },
	});
}

test("Sales Order uses the native ID and keeps customer reference, product summary and subject", () => {
	const subject = field("customer_name", "Subject");
	const native = field("name");
	const v = view("Sales Order", [subject, field("custom_order_number"), field("sales_products"), field("po_no"), native]);
	v.render_list();
	assert.deepEqual(names(v), ["customer_name", "sales_products", "po_no", "name"]);
	assert.equal(v.columns[0], subject);
	assert.equal(v.columns.at(-1), native);
});

test("a saved legacy number sorts and filters on name at its chosen position", () => {
	const alias = field("custom_order_number");
	const original = [field("customer_name", "Subject"), alias, alias, field("po_no"), field("name")];
	const v = view("Sales Order", original);
	v.list_view_settings.fields = JSON.stringify([{ fieldname: "custom_order_number" }, { fieldname: "po_no" }]);
	v.render_list();
	v.render_list();
	assert.deepEqual(names(v), ["customer_name", "name", "po_no"]);
	assert.equal(v.columns[1].df.label, "ID");
	assert.equal(alias.df.fieldname, "custom_order_number");
	v.columns = [field("customer_name", "Subject"), alias];
	v.render_list();
	assert.deepEqual(names(v), ["customer_name", "name"]);
	v.columns = [field("name", "Subject"), alias, field("po_no")];
	v.render_list();
	assert.deepEqual(names(v), ["name", "po_no"]);
	assert.equal(v.columns[0].type, "Subject");
});

test("Item and product views retain one item code and honour a fresh column selection", () => {
	const code = field("item_code");
	const v = view("Item", [field("item_name", "Subject"), code, { type: "Tag" }, code, field("name")], "field:item_code");
	v.data = [{ name: "FG-01", item_code: "FG-01" }];
	v.render_list();
	assert.deepEqual(names(v), ["item_name", "item_code", "Tag"]);
	assert.equal(v.columns[1].df.label, "Item Code");
	v.columns = [field("name", "Subject"), code];
	v.render_list();
	assert.deepEqual(names(v), ["item_code"]);
	assert.equal(v.columns[0].type, "Subject");
	assert.equal(v.columns[0].df.label, "Item Code");
});

test("retain a master record's subject link and restore a differing or missing key on a later page", () => {
	const native = field("name", "Subject");
	const original = [native, { type: "Status" }, field("workstation_name")];
	const v = view("Workstation", original, "field:workstation_name");
	v.data = [{ name: "WS-1", workstation_name: "WS-1" }];
	v.render_list();
	assert.deepEqual(names(v), ["workstation_name", "Status"]);
	assert.deepEqual(v.header, names(v));
	assert.equal(v.columns[0].type, "Subject");
	assert.equal(v.columns[0].df.label, "workstation_name");
	for (const row of [{ name: "OLD-2", workstation_name: "WS-2" }, { name: "OLD-3" }]) {
		v.data = [{ name: "WS-1", workstation_name: "WS-1" }, row];
		v.render_list();
		assert.equal(v.columns, original);
		assert.deepEqual(v.header, ["name", "Status", "workstation_name"]);
	}
	v.data = [];
	v.render_list();
	assert.deepEqual(names(v), ["workstation_name", "Status"]);
	assert.equal(native.df.label, "ID");
});

test("translated, masked and link values keep their own columns even when the stored values match", () => {
	const columns = [field("uom_name", "Subject"), field("name")];
	const v = view("UOM", columns, "field:uom_name");
	v.data = [{ name: "Nos", uom_name: "Nos" }];
	v.settings.formatters = { uom_name: () => "个" };
	v.render_list();
	assert.equal(v.columns, columns);
	delete v.settings.formatters;
	v.meta.masked_fields = ["uom_name"];
	v.render_list();
	assert.equal(v.columns, columns);
	const serial = field("serial_no");
	serial.df.fieldtype = "Link";
	serial.df.options = "Serial No";
	const status_columns = [field("name", "Subject"), serial];
	const status = view("Finished Goods Status", status_columns, "field:serial_no");
	status.data = [{ name: "SN-1", serial_no: "SN-1" }];
	status.render_list();
	assert.equal(status.columns, status_columns);
});

test("independent business identifiers and specialised views keep their configured fields", () => {
	for (const [doctype, reference] of [["Delivery Note", "custom_excel_delivery_no"], ["Work Order", "bom_no"],
		["BOM", "custom_bom_code"], ["Customer", "custom_customer_code"]]) {
		const columns = [field("name", "Subject"), field(reference)];
		const v = view(doctype, columns);
		v.data = [{ name: "001", [reference]: "001" }];
		v.render_list();
		assert.equal(v.columns, columns);
	}
	const columns = [field("name", "Subject"), field("item_code")];
	const v = view("Item", columns, "field:item_code");
	v.view_name = "Report";
	v.render_list();
	assert.equal(v.columns, columns);
});

test("the first Sales Order header and a rebuilt header use the real ID before any rows arrive", () => {
	const alias = field(legacy);
	const v = view("Sales Order", [field("customer_name", "Subject"), alias, field("po_no"), field("name")]);
	v.data = undefined;
	assert.deepEqual(v.render_header(), ["customer_name", "po_no", "name"]);
	assert.deepEqual(v.render_header(), ["customer_name", "po_no", "name"]);
	v.list_view_settings.fields = JSON.stringify([{fieldname: legacy}]);
	v.columns = [field("customer_name", "Subject"), alias, field("name"), field("po_no")];
	assert.deepEqual(v.render_header(), ["customer_name", "name", "po_no"]);
	v.data = [{ name: "SO-1" }];
	v.render_list();
	assert.deepEqual(v.header, ["customer_name", "name", "po_no"]);
});

test("old Sales Order sorts, saved filters, route filters and advanced picker share the canonical field", async () => {
	for (const direction of ["asc", "desc"]) {
		const v = view("Sales Order", []);
		v.sort_by = legacy;
		v.sort_order = direction;
		v.setup_sort_selector();
		assert.equal(v.sort_by, "name");
		assert.equal(v.sort_selector.sort_by, "name");
		assert.equal(v.sort_selector.sort_order, direction);
		assert.deepEqual(v.sort_selector.args.options.map(o => o.fieldname), ["name", "po_no"]);
		assert.match(v.removed_sort_option, /data-value="custom_order_number"/);
	}
	const v = view("Sales Order", []);
	const old = Object.freeze(["Sales Order", legacy, "in", ["SO-1", "SO-2"], true]);
	const child = ["Sales Order Item", legacy, "!=", "customer reference"];
	const po = ["Sales Order", "po_no", "=", "PO-1"];
	const filters = Object.freeze([old, child, po]);
	v.filters = filters;
	const expected = ["Sales Order", "name", ...old.slice(2)];
	const plain = value => JSON.parse(JSON.stringify(value));
	await v.setup_filter_area();
	assert.deepEqual(plain(v.filter_area.get()), [expected, child, po]);
	assert.deepEqual(plain(v.filter_area.remove_filters(filters)), [expected, child, po]);
	assert.equal(old[1], legacy);
	const filter = Object.assign(new v.frappe.ui.Filter(), {doctype: "Sales Order", fieldname: legacy, filter_list: v});
	filter.make_select();
	assert.equal(filter.selection, "name");
	assert.deepEqual(filter.fieldselect.options.map(o => [o.doctype, o.fieldname]), [
		["Sales Order", "name"], ["Sales Order", "po_no"], ["Sales Order Item", legacy],
	]);
	assert.equal(filter.fieldselect.awesomplete.list, filter.fieldselect.options);
	assert.equal(filter.fieldselect.fields_by_name["Sales Order"][legacy], undefined);
});

test("combining a quick ID and an old advanced restriction retains both conditions", async () => {
	const v = view("Sales Order", []);
	v.setup_filter_area();
	const quick = ["Sales Order", "name", "=", "SO-1"];
	const old = ["Sales Order", legacy, "=", "SO-2", true];
	await v.filter_area.add([quick, old]);
	assert.deepEqual(JSON.parse(JSON.stringify(v.filter_area.get())), [
		quick, ["Sales Order", "name", "=", "SO-2", true],
	]);
	let pinned = "SO-3";
	v.page.fields_dict[legacy] = { get_value: () => pinned, set_value: value => { pinned = value; } };
	assert.deepEqual(Array.from(v.filter_area.get().at(-1)), ["Sales Order", "name", "=", "SO-3"]);
	v.filter_area.remove_filters([old]);
	assert.equal(pinned, "");
});

test("saved compound ID filters survive another visit with both predicates stored as name", async () => {
	const v = view("Sales Order", []);
	const first = ["Sales Order", "name", "=", "SO-1"];
	const second = ["Sales Order", "name", "=", "SO-2"];
	const po = ["Sales Order", "po_no", "=", "PO-1"];
	const saved = [first, po, ["Sales Order", "unknown", "=", "x"], second];
	v.filters = v.validate_filters(saved);
	assert.deepEqual(v.filters, [first, po, second]);
	await v.setup_filter_area();
	assert.deepEqual(v.filter_area.get(), [first, po, second]);
});

test("other list views and filter contexts keep their native options and selections", async () => {
	for (const [doctype, view_name] of [["Purchase Order", "List"], ["Sales Order", "Report"]]) {
		const v = view(doctype, []);
		v.view_name = view_name;
		v.sort_by = legacy;
		v.filters = [["Sales Order", legacy, "=", "SO-1"]];
		v.setup_sort_selector();
		assert.equal(v.sort_selector.sort_by, legacy);
		assert.equal(v.sort_selector.args.options.length, 3);
		await v.setup_filter_area();
		assert.deepEqual(v.filter_area.get(), v.filters);
		const filter = Object.assign(new v.frappe.ui.Filter(), {doctype, fieldname: legacy, filter_list: v});
		filter.make_select();
		assert.equal(filter.selection, legacy);
		assert.equal(filter.fieldselect.options.length, 4);
	}
});

test("repeated identifier fields are removed independently of name equality, formatting and masking", () => {
	const code = field("item_code");
	const id = field("name");
	const subject = field("name", "Subject");
	const same_label = field("other_business_code");
	same_label.df.label = "Item Code";
	const columns = [id, subject, code, same_label, code, subject];
	const v = view("Item", columns, "field:item_code");
	v.data = [{name: "historical", item_code: "new"}];
	v.render_list();
	assert.deepEqual(names(v), ["name", "item_code", "other_business_code"]);
	assert.equal(v.columns[0].type, "Subject");
	assert.deepEqual(v.columns.slice(0, 2).map(c => c.df.label), ["ID", "Item Code"]);
	v.data = [{name: "current", item_code: "current"}];
	v.render_list();
	assert.deepEqual(names(v), ["item_code", "other_business_code"]);
	assert.equal(v.columns[0].type, "Subject");
	v.meta.masked_fields = ["item_code"];
	v.render_list();
	assert.deepEqual(names(v), ["name", "item_code", "other_business_code"]);
	assert.equal(columns.length, 6);
});

test("a column-specific or metadata formatter on either identifier keeps its separate display", () => {
	for (const target of ["name", "item_group_name"]) {
		for (const source of ["column", "metadata"]) {
			const cols = [field("name", "Subject"), field("item_group_name")];
			const v = view("Item Group", cols, "field:item_group_name");
			const formatter = value => "formatted " + value;
			if (source === "column") cols.find(c => c.df.fieldname === target).df.formatter = formatter;
			else v.frappe.meta.docfield_map["Item Group"] = { [target]: { formatter } };
			v.data = [{name: "group", item_group_name: "group"}];
			v.render_list();
			assert.equal(v.columns, cols);
			assert.deepEqual(v.header, ["name", "item_group_name"]);
		}
	}
});
