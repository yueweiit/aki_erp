const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../sales_order_list.js"), "utf8");
const fieldname = "custom_process_status";
const field = {fieldname, fieldtype: "Select", options: "\nPending\nFinished"};
const customer = {fieldname: "customer"};

function setup(df, {allowed = true, groups = [], existing = [customer]} = {}) {
	let loaded = false;
	const meta = {fields: df ? [df] : []};
	const settings = {};
	const frappe = {
		listview_settings: settings,
		get_meta: () => loaded ? meta : undefined,
		model: {async with_doctype() { loaded = true; }},
		perm: {has_perm: () => allowed},
		get_user_settings: () => ({group_by_fields: groups}),
	};
	vm.runInNewContext(script, {frappe, $: el => el, __: key => key === "Process Status" ? "流程状态" : key});
	settings["Sales Order"] = {custom_filter_configs: async () => existing};
	return settings["Sales Order"];
}

test("only accessible Select fields with usable options produce a filter", async () => {
	for (const [df, allowed] of [[undefined, true], [{...field, hidden: 1}, true],
		[{...field, options: "\n  \n"}, true], [{...field, fieldtype: "Data"}, true], [field, false]]) {
		const settings = setup(df, {allowed, existing: [customer, {fieldname}]});
		assert.deepEqual(Array.from(await settings.custom_filter_configs()), [customer]);
		settings.refresh({page: {fields_dict: {}}});
	}
});

test("uses the site label and real option values and preserves other filters", async () => {
	for (const [label, expected] of [[undefined, "流程状态"], ["审批进度", "审批进度"]]) {
		const settings = setup({...field, label}, {existing: [customer, {fieldname, custom: 1}]});
		const [first, status] = await settings.custom_filter_configs();
		assert.equal(first, customer);
		assert.equal(status.label, expected);
		assert.equal(status.placeholder, expected);
		assert.equal(status.options, "\nPending\nFinished");
		assert.equal(status.custom, 1);
	}
});

test("a standard or user-selected filter is created only by Frappe", async () => {
	for (const [df, groups] of [[{...field, in_standard_filter: 1}, []], [field, [fieldname]]]) {
		const settings = setup(df, {groups});
		assert.deepEqual(Array.from(await settings.custom_filter_configs()), [customer]);
	}
});

test("restored, route and advanced filters drop only an unavailable Sales Order status", async () => {
	const stale = ["Sales Order", fieldname, "=", "Pending"];
	const other = ["Sales Order", "customer", "=", "Customer A"];
	const child = ["Sales Order Item", fieldname, "=", "Pending"];
	for (const [df, allowed] of [[undefined, true], [{...field, hidden: 1}, true],
		[{...field, options: ""}, true], [field, false], [field, true]]) {
		const settings = setup(df, {allowed});
		await settings.custom_filter_configs();
		let value = "Pending";
		const control = {get_value: () => value, set_value: v => { value = v; }, wrapper: {hide() {}}};
		const chip = f => ({field: {}, get_value: () => f, remove() { this.removed = true; }});
		const restored = chip(stale), customerChip = chip(other), childChip = chip(child);
		const group = {filters: [restored, customerChip, childChip], update_filter_button() {}, toggle_empty_filters() {}};
		const area = {filter_list: group, get() { return [other, stale, child]; },
			set_standard_filter(filters) { assert.equal(this, area); return {non_standard_filters: filters, promise: Promise.resolve()}; }};
		const list = {filter_area: area, page: {fields_dict: {[fieldname]: control}}};
		settings.onload(list);
		const get = area.get;
		settings.onload(list);
		assert.equal(get, area.get);
		const expected = allowed && df === field ? [other, stale, child] : [other, child];
		assert.deepEqual(Array.from(area.get()), expected);
		const routed = area.set_standard_filter([other, stale, child]);
		await routed.promise;
		assert.deepEqual(Array.from(routed.non_standard_filters), expected);
		assert.equal(value, expected.length === 3 ? "Pending" : "");
		assert.equal(Boolean(restored.removed), expected.length === 2);
		assert.ok(group.filters.includes(customerChip) && group.filters.includes(childChip));
	}
});
