const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup(costs = false, quality = false) {
	const calls = [], controls = [], handlers = {};
	const wrapper = () => ({length: 0, find: () => wrapper(), prependTo() { return this; }, appendTo() { return this; }, on() { return this; }});
	const context = vm.createContext({
		$: wrapper, __: text => text, flt: value => Number(value || 0), setTimeout() {},
		frappe: {
			aki_customer_order: {
				mount(frm, row, parent, field) { calls.push([row.sales_order, field]); },
				loadMapped() {},
			},
			boot: {aki_permission_policy: {enabled: true, can_view_costs: costs}},
			user: {has_role: role => quality && role === "AKI Quality Work Order Reader"},
			model: {can_read: dt => dt === "BOM", can_select: dt => dt === "BOM", set_value: (...args) => calls.push(args)},
			db: {get_value: (...args) => { calls.push(args); return Promise.resolve({message: {custom_labor_hourly_rate: 25}}); }},
			ui: {form: {on(doctype, events) { handlers[doctype] = events; }, make_control(options) {
				const control = {options, set_input(value) { this.value = value; }, get_value() { return this.value; },
					set_value() { throw new Error("Refreshing a stored reference must not validate or change it"); }};
				controls.push(control); return control;
			}}},
		},
	});
	vm.runInContext(fs.readFileSync(path.join(__dirname, "../work_order.js"), "utf8"), context);
	return {context, calls, controls, wrapper, handlers};
}

test("quality work order viewers do not retain native production actions", () => {
	const {handlers, wrapper} = setup(false, true);
	const buttons = ["Start", "Finish", "Stop"];
	handlers["Work Order"].refresh({
		wrapper: wrapper(), doc: {docstatus: 1}, fields_dict: {sales_order: {}},
		is_new: () => false, is_dirty: () => false, has_perm: () => false,
		set_df_property() {},
		clear_custom_buttons() { buttons.length = 0; },
		add_custom_button(label) { buttons.push(label); },
		__live_state_reload_pending: true,
	});
	assert.deepEqual(buttons, []);
});

test("production totals remain visible when the user cannot open the existing draft", () => {
	const {context} = setup();
	const routes = [];
	let dialog, hidden;
	context.__ = (text, values = []) => text.replace(/\{(\d+)\}/g, (_match, index) => values[index]);
	context.frappe.set_route = (...route) => routes.push(route);
	context.frappe.utils = {escape_html: value => value};
	context.frappe.format = String;
	context.frappe.ui.Dialog = class {
		constructor(options) { dialog = options; hidden = false; }
		get_primary_btn() { return {hide() { hidden = true; }}; }
		show() {}
		hide() {}
	};
	const frm = {doc: {name: "WO-1"}};
	const totals = {planned_qty: 8, submitted_qty: 3, draft_qty: 2, remaining_qty: 3};
	context.show_production_receipt_dialog(frm, {...totals, entries: []}, "draft");
	assert.match(dialog.fields[0].options, /No production receipts are accessible/);
	assert.match(dialog.fields[0].options, /计划 8 \/ 已提交 3 \/ 草稿 2 \/ 待入库 3/);
	assert.equal(hidden, true);

	context.show_production_receipt_dialog(frm, {
		...totals, entries: [{name: "SE-1", docstatus: 0, qty: 2}],
	}, "draft");
	assert.equal(hidden, false);
	dialog.primary_action();
	assert.deepEqual(routes, [["Form", "Stock Entry", "SE-1"]]);
});

test("saved inspections link to the production work order approved by the server", () => {
	const buttons = new Map();
	const routes = [];
	let canRead = true;
	let refresh;
	const context = vm.createContext({
		$: () => ({addClass() {}}),
		__: text => text,
		flt: value => Number(value || 0),
		frappe: {
			model: {can_read: doctype => doctype === "Work Order" && canRead},
			ui: {form: {on(doctype, events) { if (doctype === "Quality Inspection") refresh = events.refresh; }}},
			set_route: (...parts) => routes.push(parts),
		},
	});
	vm.runInContext(fs.readFileSync(path.join(__dirname, "../quality_inspection_layout.js"), "utf8"), context);
	const frm = {
		doc: {custom_work_order: "UNVERIFIED"}, fields_dict: {}, page: {}, layout: {sections_dict: {}},
		is_new: () => false, toggle_display() {},
		add_custom_button(label, callback) { buttons.set(label, callback); },
	};
	refresh(frm);
	assert.equal(buttons.size, 0);
	frm.doc.__onload = {aki_quality_work_order: "WO-001"};
	canRead = false;
	refresh(frm);
	assert.equal(buttons.size, 0);
	canRead = true;
	refresh(frm);
	buttons.get("View Production Work Order")();
	assert.deepEqual(routes, [["Form", "Work Order", "WO-001"]]);
});

test("production hours do not fetch or overwrite hidden labor rates", () => {
	const {context, calls} = setup();
	const changes = [];
	const frm = {doc: {company: "A", custom_labor_details: [{hours: 2}, {hours: 3}]}, set_value: (...args) => changes.push(args)};
	context.set_default_labor_rate(frm);
	context.load_employee_rate(frm, {employee: "EMP"});
	context.calculate_preview(frm);
	context.calculate_labor_summary(frm);
	assert.deepEqual(calls, []);
	assert.deepEqual(changes, [["custom_actual_labor_hours", 5]]);
});

test("finance keeps native labor-rate entry", async () => {
	const {context, calls} = setup(true);
	const changes = [];
	context.set_default_labor_rate({doc: {company: "A"}, set_value: (...args) => changes.push(args)});
	await Promise.resolve();
	assert.equal(calls.length, 1);
	assert.deepEqual(changes, [["custom_labor_hourly_rate", 25]]);
});

test("restricted work-order references render without forbidden lookups or edits", () => {
	const {context, controls, wrapper, calls} = setup();
	const frm = {doctype: "Work Order", doc: {docstatus: 1, sales_order: "SO", project: "PRJ", bom_no: "BOM"},
		fields_dict: {sales_order: {df: {}}},
		layout: {tabs: [{df: {fieldname: "connections_tab"}, wrapper: {...wrapper(), length: 1}}]},
		is_new: () => false, has_perm: () => true, set_value() { throw new Error("No edit on refresh"); }};
	context.render_connections_tab(frm);
	assert.deepEqual(calls, [["SO", frm.fields_dict.sales_order]]);
	assert.equal(controls.length, 4);
	assert.equal(controls[0].options.df.fieldtype, "Data");
	assert.equal(controls[3].options.df.fieldtype, "Link");
	assert.ok(controls.every(c => c.options.doctype === "Work Order" && c.options.df.read_only));
	assert.equal(controls[0].value, "PRJ");
});
