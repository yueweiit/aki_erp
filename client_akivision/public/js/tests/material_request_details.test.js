const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../material_request_workflow.js"), "utf8");
const button = "custom_material_request_item_detail_button";
const itemType = "Material Request Item";
const sourceType = "Material Request Source Detail";

function form(extra = {}, userColumns = []) {
	const events = {}, field = {}, visible = {}, html = [];
	const fields = {[button]: field, item_code: {}, warehouse: {}};
	const doc = {
		material_request_type: "Purchase",
		items: [{doctype: itemType, name: "line", idx: 1, item_code: "A", qty: 7, uom: "kg"}],
		...extra,
	};
	const grid = {
		doctype: itemType,
		get_docfield: key => fields[key],
		__aki_default_docfield_properties: {[button]: {columns: 1}, item_code: {columns: 3}, warehouse: {columns: 3}},
		column_disp_overrides: {},
		set_column_disp_in_list_view(key, show) { this.column_disp_overrides[key] = Number(!show); },
		grid_rows: doc.items.map(row => {
			const input = {
				toggle(on) { this.visible = on; return this; },
				text(label) { this.label = label; return this; },
				attr(attrs) { this.attrs = attrs; return this; },
			};
			return {doc: row, input, columns: {[button]: {field: {$input: input}}}};
		}),
	};
	const frm = {
		doc, fields_dict: {items: {grid}, custom_item_details: {}}, custom_buttons: {},
		toggle_display(key, show) { visible[key] = show; },
		add_custom_button(label, show) { this.custom_buttons[label] = show; },
		remove_custom_button(label) { delete this.custom_buttons[label]; },
		scroll_to_field(key) { visible.scroll = key; },
		refresh_field(key) { visible.refreshed = key; },
	};
	const frappe = {
		provide() {}, defaults: {get_default: () => 3},
		get_user_settings: () => ({[itemType]: userColumns}),
		utils: {escape_html: value => value.replaceAll("<", "&lt;").replaceAll(">", "&gt;")},
		ui: {
			form: {on(type, handlers) { events[type] = handlers; }},
			Dialog: class {
				fields_dict = {details_html: {$wrapper: {append(content) { html.push(content); }}}};
				$wrapper = {addClass() {}};
				show() {}
			},
		},
	};
	vm.runInNewContext(script, {
		frappe, client_akivision: {material_issue: {}},
		locals: {[itemType]: Object.fromEntries(doc.items.map(i => [i.name, i]))},
		cint: Number, flt: Number, cstr: String, format_number: String,
		__: (text, args) => text.replace("{0}", args?.[0]),
		$: () => ({text() { return this; }, appendTo() {}}),
	});
	const update = () => events[itemType].item_code(frm);
	const open = (name = "line") => {
		html.length = 0;
		events[itemType][button](frm, itemType, name);
		return html.join("");
	};
	update();
	return {frm, doc, field, fields, visible, events, update, open, inputs: grid.grid_rows.map(row => row.input)};
}

test("ordinary purchases hide the empty column and table, issues retain the original controls", () => {
	const {doc, field, visible, update} = form();
	assert.equal(field.hidden, 1);
	assert.equal(visible.custom_item_details, false);
	doc.material_request_type = "Material Issue";
	update();
	assert.equal(field.hidden, 0);
	assert.equal(field.label, "Material Details");
	assert.equal(visible.custom_item_details, true);
});

test("shortage counts only current, matching sources and escapes the displayed data", () => {
	const detail = {item_code: "A", customer_order: "<unsafe>", work_qty: 10, work_uom: "Nos",
		bom_qty: 4, bom_uom: "kg", output_qty: 2, output_uom: "Nos", uom: "kg"};
	const {frm, inputs, doc, field, events, open} = form({
		custom_production_shortage_request: 1,
		custom_shortage_source_allocations: [{name: "a", item_code: "A", qty: 3}, {name: "b", item_code: "A", qty: 4}],
		__onload: {aki_material_sources: {line: [
			{...detail, allocation: "a"}, {...detail, allocation: "b"}, {...detail, item_code: "B"},
		]}},
	});
	assert.equal(inputs[0].label, "Requirement Details (2)");
	assert.equal(inputs[0].attrs["aria-label"], inputs[0].label);
	assert.equal(inputs[0].attrs["data-aki-detail-count"], 2);
	doc.custom_shortage_source_allocations[0].qty = 5;
	const html = open();
	assert.match(html, /5 kg/);
	assert.match(html, /10 Nos/);
	assert.match(html, /4 kg \/ 2 Nos/);
	assert.match(html, /&lt;unsafe&gt;/);
	assert.doesNotMatch(html, /<unsafe>/);
	assert.equal(doc.items[0].qty, 7);
	events[sourceType].source_name(frm, sourceType, "a");
	assert.equal(inputs[0].label, "Requirement Details (1)");
	doc.custom_shortage_source_allocations.pop();
	events[sourceType].custom_shortage_source_allocations_remove(frm);
	assert.equal(field.hidden, 1);
});

test("returning a shortage allocation to its saved source restores its requirement details", () => {
	const saved = {source_doctype: "Stock Entry", source_name: "STE-1", source_row: "first"};
	const {frm, doc, field, inputs, events} = form({
		company: "AKI", custom_production_shortage_request: 1,
		custom_shortage_source_allocations: [{name: "a", item_code: "A", qty: 2, ...saved}],
		__onload: {aki_material_sources: {line: [
			{allocation: "a", item_code: "A", uom: "kg", allocation_context: saved, allocation_company: "AKI"},
		]}},
	});
	const allocation = doc.custom_shortage_source_allocations[0];
	assert.equal(inputs[0].label, "Requirement Details (1)");
	allocation.source_name = "STE-2";
	events[sourceType].source_name(frm, sourceType, "a");
	assert.equal(field.hidden, 1);
	allocation.source_name = saved.source_name;
	events[sourceType].source_name(frm, sourceType, "a");
	assert.equal(field.hidden, 0);
	assert.equal(inputs[0].visible, true);
});

test("unlinked historical details stay accessible without counting them on every duplicate line", () => {
	const {frm, doc, inputs, visible, update} = form({
		items: [{name: "line", idx: 1, item_code: "A"}, {name: "second", idx: 2, item_code: "A"}],
		custom_item_details: [{item_code: "A"}, {item_code: "A", material_request_item: "second"}],
	});
	assert.equal(inputs[0].visible, false);
	assert.equal(inputs[1].label, "Requirement Details (1)");
	assert.equal(visible.custom_item_details, false);
	frm.custom_buttons["Original Material Details"]();
	assert.equal(visible.scroll, "custom_item_details");
	doc.custom_item_details[0].material_request_item_idx = 1;
	update();
	assert.equal(visible.custom_item_details, true);
	assert.equal(inputs[0].visible, true);
	assert.equal(inputs[0].label, "Requirement Details (1)");
});

test("header-only historical shortages show linked details until the item changes", () => {
	const {doc, inputs, update, open} = form({
		custom_production_shortage_request: 1,
		__onload: {aki_material_sources: {line: [{item_code: "A", work_order: "WO-1"}]}},
	});
	assert.equal(inputs[0].label, "Requirement Details (1)");
	assert.match(open(), /WO-1/);
	doc.items[0].item_code = "B";
	update();
	assert.equal(inputs[0].visible, false);
});

test("default column widths fit a counted button and respect saved grid columns", () => {
	const details = {custom_item_details: [{item_code: "A"}]};
	const {doc, fields, update} = form(details);
	const widths = () => [fields.item_code.columns, fields.warehouse.columns, fields[button].columns];
	assert.deepEqual(widths(), [2, 2, 2]);
	doc.custom_item_details = [];
	update();
	assert.deepEqual(widths(), [3, 3, 1]);
	const custom = form(details, [{fieldname: "item_code", columns: 4}]);
	custom.fields.item_code.columns = 4;
	custom.update();
	assert.equal(custom.fields.item_code.columns, 4);
});

test("changing the purchase unit does not relabel an allocation or an unknown historical unit", () => {
	const {doc, open} = form({
		custom_production_shortage_request: 1,
		custom_shortage_source_allocations: [{name: "s", item_code: "A", qty: 10}],
		__onload: {aki_material_sources: {line: [{allocation: "s", item_code: "A", uom: "Nos"}]}},
	});
	Object.assign(doc.items[0], {qty: 1, uom: "Box", conversion_factor: 10});
	assert.match(open(), /10 Nos/);
	assert.doesNotMatch(open(), /10 Box/);
	doc.__onload.aki_material_sources.line[0].uom = null;
	assert.match(open(), /10 Original UOM unconfirmed/);
});

test("moves a source on either warehouse edit and hides it when the row is ambiguous", () => {
	const {doc, frm, events, inputs, open, field} = form({
		items: [{name: "line", idx: 1, item_code: "A", warehouse: "W1"}, {name: "second", idx: 2, item_code: "A", warehouse: "W2"}],
		custom_production_shortage_request: 1,
		custom_shortage_source_allocations: [{name: "s", item_code: "A", warehouse: "W1", qty: 3}],
		__onload: {aki_material_sources: {line: [{allocation: "s", item_code: "A", work_order: "WO-A", uom: "Nos"}]}},
	});
	assert.deepEqual(inputs.map(input => input.visible), [true, false]);
	doc.custom_shortage_source_allocations[0].warehouse = "W2";
	events[sourceType].warehouse(frm);
	assert.deepEqual(inputs.map(input => input.visible), [false, true]);
	assert.match(open("second"), /WO-A/);
	assert.match(open("second"), /W2/);
	doc.items[0].warehouse = "W2";
	events[itemType].warehouse(frm);
	assert.equal(field.hidden, 1);
	doc.items[1].warehouse = "W1";
	events[itemType].warehouse(frm);
	assert.deepEqual(inputs.map(input => input.visible), [true, false]);
});

test("an explicit sales order line disambiguates the item before warehouse matching", () => {
	const {doc, frm, events, inputs} = form({
		items: [{name: "line", idx: 1, item_code: "A", sales_order_item: "SO-1", warehouse: "W1"},
			{name: "second", idx: 2, item_code: "A", sales_order_item: "SO-2", warehouse: "W2"}],
		custom_production_shortage_request: 1,
		custom_shortage_source_allocations: [{name: "s", item_code: "A", source_doctype: "Sales Order", source_row: "SO-1", warehouse: "W1", qty: 1}],
		__onload: {aki_material_sources: {line: [{allocation: "s", item_code: "A", uom: "Nos"}]}},
	});
	doc.custom_shortage_source_allocations[0].warehouse = "W2";
	events[sourceType].warehouse(frm);
	assert.deepEqual(inputs.map(input => input.visible), [true, false]);
});

test("an initially ambiguous source appears after a unique warehouse match, until the source is edited", () => {
	const {doc, frm, events, inputs, field} = form({
		items: [{name: "line", idx: 1, item_code: "A", warehouse: "W1"}, {name: "second", idx: 2, item_code: "A", warehouse: "W1"}],
		custom_production_shortage_request: 1,
		custom_shortage_source_allocations: [{name: "s", item_code: "A", warehouse: "W1", qty: 3}],
		__onload: {aki_unmatched_material_sources: [{allocation: "s", item_code: "A", uom: "Nos"}]},
	});
	assert.equal(field.hidden, 1);
	doc.items[0].warehouse = "W2";
	events[itemType].warehouse(frm);
	assert.deepEqual(inputs.map(input => input.visible), [false, true]);
	events[sourceType].source_name(frm, sourceType, "s");
	assert.equal(field.hidden, 1);
});

test("manual links follow row identity on move and never jump to a replacement after deletion", () => {
	for (const oldId of ["line", "expired", null]) {
		const {doc, events, frm, inputs, visible, field} = form({
			items: [{name: "line", idx: 1, item_code: "A"}, {name: "second", idx: 2, item_code: "A"}],
			custom_item_details: [{material_request_item: oldId, material_request_item_idx: 1, item_code: "A"}],
		});
		doc.items.reverse().forEach((row, i) => { row.idx = i + 1; });
		events[itemType].items_move(frm);
		assert.equal(doc.custom_item_details[0].material_request_item_idx, 2);
		assert.equal(doc.custom_item_details[0].material_request_item, "line");
		assert.equal(visible.refreshed, "custom_item_details");
		assert.deepEqual(inputs.map(input => input.visible), [true, false]);
		doc.items.pop();
		events[itemType].items_remove(frm);
		assert.equal(field.hidden, 1);
		assert.equal(doc.custom_item_details[0].material_request_item_idx, null);
	}
});
