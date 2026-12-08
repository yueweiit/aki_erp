const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

function setup(costs = false) {
	const calls = [], controls = [];
	const wrapper = () => ({length: 0, find: () => wrapper(), prependTo() { return this; }, appendTo() { return this; }, on() { return this; }});
	const context = vm.createContext({
		$: wrapper, __: text => text, flt: value => Number(value || 0),
		frappe: {
			aki_customer_order: {mount(frm, row, parent, field) { calls.push([row.sales_order, field]); }},
			boot: {aki_permission_policy: {enabled: true, can_view_costs: costs}},
			model: {can_read: dt => dt === "BOM", can_select: dt => dt === "BOM", set_value: (...args) => calls.push(args)},
			db: {get_value: (...args) => { calls.push(args); return Promise.resolve({message: {custom_labor_hourly_rate: 25}}); }},
			ui: {form: {on() {}, make_control(options) {
				const control = {options, set_input(value) { this.value = value; }, get_value() { return this.value; },
					set_value() { throw new Error("Refreshing a stored reference must not validate or change it"); }};
				controls.push(control); return control;
			}}},
		},
	});
	vm.runInContext(fs.readFileSync(path.join(__dirname, "../work_order.js"), "utf8"), context);
	return {context, calls, controls, wrapper};
}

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
