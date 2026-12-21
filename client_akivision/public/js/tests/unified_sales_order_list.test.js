const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../unified_sales_order_list.js"), "utf8");

function mount_list(doctype, {number_format = "#,###", progress, deliveries, read_po_no} = {}) {
	const client_akivision = {sales_history: {render_order_detail() {}}};
	const elements = [];
	const requests = [];
	function make_element(tag, props = {}) {
		const element = {tag, props, events: {}};
		for (const method of ["add", "empty", "hide", "insertAfter", "insertBefore", "off",
			"prop", "removeAttr", "scrollTop", "show", "toggleClass"]) {
			element[method] = () => element;
		}
		element.appendTo = parent => {
			element.parent = parent;
			return element;
		};
		element.closest = () => element.parent;
		element.toggle = visible => {
			element.visible = visible;
			return element;
		};
		element.attr = (_key, value) => value === undefined ? "warning-id" : element;
		element.val = value => {
			if (value === undefined) return element.value ?? "";
			element.value = value;
			return element;
		};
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
		fetch: async url => {
			requests.push(url);
			const rows = deliveries ?? [{
				source: "formal", number: "SO-TEST", indicator: {docstatus: 1, per_delivered: progress?.percent},
			}];
			const message = url.includes(".get_order_delivery_progress?") ? progress
				: {rows, total: rows.length, page_size: 20, read_po_no};
			return {ok: true, json: async () => ({message})};
		},
		frappe: {
			provide() {}, boot: {}, dom: {get_unique_id: () => "test"},
			utils: {
				escape_html: text => text.replaceAll("<", "&lt;"),
				get_form_link: (doctype, name) => "/desk/" + doctype.toLowerCase().replaceAll(" ", "-") + "/" + name,
			},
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
	client_akivision.unified_sales_orders.mount(list, !progress && !deliveries, () => {});
	return {list, settings, elements, requests};
}

test("customer PO search combines filters, survives tab changes and clears with the form", () => {
	const {elements, requests} = mount_list("Sales Order", {progress: {percent: 0}});
	const input = name => elements.find(node => node.props.name === name);
	const click = label => elements.find(node => node.tag === "<button>" && node.props.text === label).events.click();
	const params = () => Object.fromEntries(new URL(requests.at(-1), "http://localhost").searchParams);
	input("keyword").val(" Buyer ");
	input("po_no").val(" 001_%&+ ");
	elements.find(node => node.props.type === "date").val("2026-12-01");
	elements.find(node => node.tag === "<form>").events.submit({preventDefault() {}});
	assert.deepEqual(params(), {
		keyword: "Buyer", po_no: "001_%&+", from_date: "2026-12-01", to_date: "", source: "formal", pending_only: "1", start: "0",
	});
	click("All orders");
	assert.equal(params().source, "all");
	assert.equal(params().pending_only, "0");
	assert.equal(params().po_no, "001_%&+");
	click("Clear Filters");
	assert.equal(input("po_no").val(), "");
	assert.equal(params().po_no, "");
	assert.equal(params().keyword, "");
	assert.equal(params().from_date, "");
	assert.equal(params().source, "all");
});

test("a restricted customer PO filter is hidden and stale input cannot suppress other matches", async () => {
	const {elements, requests} = mount_list("Sales Order", {progress: {percent: 0}, read_po_no: false});
	const po = elements.find(node => node.props.name === "po_no");
	elements.find(node => node.props.name === "keyword").val("Buyer");
	po.val("PO-Ⅱ-001");
	elements.find(node => node.tag === "<form>").events.submit({preventDefault() {}});
	await new Promise(setImmediate);
	assert.equal(po.parent.visible, false);
	assert.equal(po.val(), "");
	assert.equal(requests.length, 3);
	const params = new URL(requests.at(-1), "http://localhost").searchParams;
	assert.equal(params.get("po_no"), "");
	assert.equal(params.get("keyword"), "Buyer");
	assert.equal(params.get("pending_only"), "1");
});

test("the delivery note register keeps its original search fields and query", () => {
	const {elements, requests} = mount_list("Delivery Note", {deliveries: []});
	assert.equal(elements.some(node => node.props.name === "po_no"), false);
	elements.find(node => node.tag === "<form>").events.submit({preventDefault() {}});
	assert.equal(new URL(requests.at(-1), "http://localhost").searchParams.has("po_no"), false);
});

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
	const {list} = mount_list("Sales Order", {number_format: "#.###"});
	const {per_delivered} = list.settings.formatters;
	assert.match(per_delivered("0.5", {}, {docstatus: 1, per_delivered: "0.5"}), />0,50%<\/span>$/);
	assert.match(per_delivered(0.002, {}, {docstatus: 1, per_delivered: 0.002}), />&lt;0,01%<\/span>$/);
	assert.match(per_delivered(99.999, {}, {docstatus: 1, per_delivered: 99.999}), />99,99%<\/span>$/);
});

test("the formal delivery progress dialog uses the same percent label as the list", async () => {
	for (const [percent, label] of [[0.5, "0,50%"], [0.002, "<0,01%"]]) {
		const {elements} = mount_list("Sales Order", {
			number_format: "#.###", progress: {source: "formal", percent, items: []},
		});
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

test("the delivery register shows business numbers and opens the formal documents they refer to", async () => {
	const {elements, requests} = mount_list("Delivery Note", {deliveries: [{
		source: "formal", number: "MAT-DN-00001", original_number: "AKI20261217001",
		history: [{row: 12, source_hash: "delivery-archive"}],
		items: [
			{po_no: "CUSTOMER-001", order: {source: "formal", number: "SAL-ORD-001"}},
			{po_no: "", order: {source: "formal", number: "SAL-ORD-002"}},
			{po_no: "", review: true},
		],
	}, {
		source: "formal", number: "MAT-DN-00002", po_no: "HEADER-PO",
	}, {
		source: "formal", number: "MAT-DN-RET-0001", display_number: "MAT-DN-RET-0001",
		original_number: "AKI20261217001",
	}]});
	await new Promise(setImmediate);
	const columns = elements.filter(element => element.tag === "<th>").map(element => element.props.text);
	assert.deepEqual(columns.slice(0, 2), ["Delivery Note No", "Customer PO No"]);
	assert.equal(columns.length, 10);
	assert.deepEqual(elements.filter(element => element.tag === "<a>").map(({props}) => [props.text, props.href]), [
		["AKI20261217001", "/desk/delivery-note/MAT-DN-00001"],
		["CUSTOMER-001", "/desk/sales-order/SAL-ORD-001"],
		["Open Sales Order", "/desk/sales-order/SAL-ORD-002"],
		["MAT-DN-00002", "/desk/delivery-note/MAT-DN-00002"],
		["MAT-DN-RET-0001", "/desk/delivery-note/MAT-DN-RET-0001"],
	]);
	assert.ok(elements.some(({tag, props}) => tag === "<td>" && props.text === "HEADER-PO"));
	assert.ok(elements.some(({props}) => props.text === "Archive needs review"));
	elements.find(({props}) => props.text === "Historical delivery details").events.click();
	assert.ok(requests.some(url => url.includes(".get_archived_delivery?row=12&source_hash=delivery-archive")));
});

test("the delivery register opens historical delivery and order details from the same two columns", async () => {
	const {elements, requests} = mount_list("Delivery Note", {deliveries: [{
		source: "archive", original_number: "LEGACY-DN", history: [{row: 7, source_hash: "delivery-archive"}],
		items: [{po_no: "CUSTOMER-002",
			order: {source: "archive", number: "OLD-ORDER", row: 21, source_hash: "order-archive"}}],
	}]});
	await new Promise(setImmediate);
	elements.find(({props}) => props.text === "LEGACY-DN").events.click();
	elements.find(({props}) => props.text === "CUSTOMER-002").events.click();
	assert.ok(requests.some(url => url.includes(".get_archived_delivery?row=7&source_hash=delivery-archive")));
	assert.ok(requests.some(url => url.includes(".get_archived_order?row=21&source_hash=order-archive")));
});
