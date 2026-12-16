const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../unified_sales_order_list.js"), "utf8");

function mount_list(doctype, number_format = "#,###", progress) {
	const client_akivision = {};
	const elements = [];
	function make_element(tag, props = {}) {
		const element = {tag, props, events: {}};
		for (const method of ["add", "appendTo", "empty", "hide", "insertAfter", "insertBefore", "off",
			"prop", "removeAttr", "scrollTop", "show", "toggle", "toggleClass"]) {
			element[method] = () => element;
		}
		element.attr = (_key, value) => value === undefined ? "warning-id" : element;
		element.on = element.one = (event, handler) => {
			element.events[event] = handler;
			return element;
		};
		element.text = text => {
			element.props.text = text;
			return element;
		};
		elements.push(element);
		return element;
	}
	const element = make_element("list");
	const settings = {formatters: {per_billed: () => "original billing formatter"}};
	const list = {
		doctype, settings, can_create: false, $frappe_list: element,
		page: {wrapper: element, page_form: element},
		set_result_height() {}, update_url_with_filters() {},
	};
	vm.runInNewContext(script, {
		client_akivision, AbortController, URLSearchParams,
		$: make_element,
		__: (text, values) => text.replace(/\{(\d+)\}/g, (match, index) => values?.[index] ?? match),
		document: {addEventListener() {}, removeEventListener() {}},
		fetch: async url => ({ok: true, json: async () => ({
			message: url.includes(".get_order_delivery_progress?") ? progress : {
				rows: [{source: "formal", number: "SO-TEST", indicator: {docstatus: 1, per_delivered: progress.percent}}],
				total: 1, page_size: 20,
			},
		})}),
		frappe: {
			provide() {}, boot: {}, dom: {get_unique_id: () => "test"},
			utils: {escape_html: text => text.replaceAll("<", "&lt;"), get_form_link: () => "/desk/sales-order/SO-TEST"},
			ui: {Dialog: class {
				$wrapper = element;
				fields_dict = {detail: {$wrapper: element}};
				show() {}
			}},
		},
		get_number_format: () => number_format,
		format_number(value, format, precision) {
			const text = value.toFixed(precision);
			if (format === "#,###" || format === "#.###") return text.split(".")[0];
			return format === "#.###,##" ? text.replace(".", ",") : text;
		},
	});
	client_akivision.unified_sales_orders.mount(list, !progress, () => {});
	return {list, settings, elements};
}

test("the native sales order formatter preserves zero and handles missing or unsubmitted progress", () => {
	const {list, settings} = mount_list("Sales Order");
	const {per_delivered, per_billed} = list.settings.formatters;
	assert.equal(per_billed, settings.formatters.per_billed);
	assert.equal(settings.formatters.per_delivered, undefined);
	assert.match(per_delivered("", {}, {docstatus: 1, per_delivered: 0}), />0%<\/span>$/);
	assert.match(per_delivered(100, {}, {docstatus: 1, per_delivered: 100}), />100%<\/span>$/);
	assert.match(per_delivered(50, {}, {docstatus: 0, per_delivered: 50}), />—<\/span>$/);
	assert.match(per_delivered("", {}, {docstatus: 1, per_delivered: null}), />—<\/span>$/);
});

test("the native sales order formatter shows partial quantities using the local decimal separator", () => {
	const {list} = mount_list("Sales Order", "#.###");
	const {per_delivered} = list.settings.formatters;
	assert.match(per_delivered("0.5", {}, {docstatus: 1, per_delivered: "0.5"}), />0,50%<\/span>$/);
	assert.match(per_delivered(0.002, {}, {docstatus: 1, per_delivered: 0.002}), />&lt;0,01%<\/span>$/);
	assert.match(per_delivered(99.999, {}, {docstatus: 1, per_delivered: 99.999}), />99,99%<\/span>$/);
});

test("the formal delivery progress dialog uses the same percent label as the list", async () => {
	for (const [percent, label] of [[0.5, "0,50%"], [0.002, "<0,01%"]]) {
		const {elements} = mount_list("Sales Order", "#.###", {source: "formal", percent, items: []});
		await new Promise(setImmediate);
		const button = elements.find(node => node.tag === "<button>" && node.props.text === label);
		assert.ok(button, "The list shows the formatted delivery progress");
		button.events.click();
		await new Promise(setImmediate);
		assert.equal(elements.find(node => node.tag === "<p>").props.text, `System delivered ${label}`);
	}
});

test("the delivery note keeps its native field formatters", () => {
	const {list, settings} = mount_list("Delivery Note");
	assert.equal(list.settings, settings);
});
