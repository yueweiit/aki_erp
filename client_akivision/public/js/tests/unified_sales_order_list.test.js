const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../unified_sales_order_list.js"), "utf8");

function mount_list(doctype, {
	number_format = "#,###", progress, deliveries, delivery_detail, read_po_no, views = {}, can_export = false,
	owner_export_total, export_total, export_source, history_unavailable, can_update = false,
} = {}) {
	const updates = [];
	const client_akivision = {
		sales_history: {render_order_detail() {}},
		open_list_export: args => updates.push(args),
	};
	const elements = [];
	const requests = [];
	const downloads = [];
	const confirmations = [];
	function make_element(tag, props = {}) {
		const element = {tag, props, events: {}};
		for (const method of ["add", "empty", "hide", "insertAfter", "insertBefore", "off",
			"removeAttr", "scrollTop", "scrollLeft", "show", "toggleClass"]) {
			element[method] = () => element;
		}
		element.prop = (key, value) => {
			if (value === undefined) return element.props[key];
			element.props[key] = value;
			return element;
		};
		element.appendTo = parent => {
			element.parent = parent;
			return element;
		};
		element.closest = () => element.parent;
		element.children = () => elements.filter(child => child.parent === element);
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
		window: {location: {search: ""}},
		open_url_post: (url, args) => downloads.push({url, args}),
		$: make_element,
		__: (text, values) => text.replace(/\{(\d+)\}/g, (match, index) => values?.[index] ?? match),
		document: {addEventListener() {}, removeEventListener() {}},
		fetch: async url => {
			requests.push(url);
			const rows = deliveries ?? [{
				source: "formal", number: "SO-TEST", indicator: {docstatus: 1, per_delivered: progress?.percent},
			}];
			const message = url.includes(".get_order_delivery_progress?") ? progress
				: url.includes(".get_delivery_detail?") ? delivery_detail
					: {rows, total: rows.length, page_size: 20, read_po_no, owner_export_total, export_total,
						export_source, history_unavailable};
			return {ok: true, json: async () => ({message})};
		},
		frappe: {
			provide() {}, boot: {aki_fulfilment_views: {[doctype]: views}}, dom: {get_unique_id: () => "test"},
			listview_settings: {[doctype]: {}},
			model: {can_export: () => can_export, can_import: () => can_update, can_write: () => can_update},
			datetime: {str_to_user: s => s}, has_route_options: () => false,
			confirm(message, action) { confirmations.push(message); action(); },
			utils: {
				escape_html: text => text.replaceAll("<", "&lt;"),
				get_form_link: (doctype, name) => "/desk/" + doctype.toLowerCase().replaceAll(" ", "-") + "/" + name,
			},
			ui: {Dialog: class {
				$wrapper = element;
				fields_dict = {detail: {$wrapper: element}};
				show() {}
				hide() {}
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
	return {list, settings, elements, requests, downloads, confirmations, updates};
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

test("the delivery register defaults to pending and combines customer PO and dispatch filters", () => {
	const {elements, requests} = mount_list("Delivery Note", {deliveries: []});
	assert.equal(new URL(requests[0], "http://localhost").searchParams.get("pending_only"), "1");
	elements.find(node => node.props.name === "po_no").val(" 001_% ");
	elements.find(node => node.props.name === "dispatch_status").val("Awaiting Dispatch");
	elements.find(node => node.tag === "<form>").events.submit({preventDefault() {}});
	const params = new URL(requests.at(-1), "http://localhost").searchParams;
	assert.equal(params.get("po_no"), "001_%");
	assert.equal(params.get("dispatch_status"), "Awaiting Dispatch");
	elements.find(node => node.props.text === "All deliveries").events.click();
	assert.equal(new URL(requests.at(-1), "http://localhost").searchParams.get("source"), "all");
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
	assert.deepEqual(columns.slice(1, 4), ["Delivery Note No", "Customer PO No", "System Order No"]);
	assert.deepEqual(columns.slice(-2), ["Dispatch Status", "Status"]);
	assert.equal(columns.length, 13);
	assert.deepEqual(elements.filter(element => element.tag === "<a>").map(({props}) => [props.text, props.href]), [
		["AKI20261217001", "/desk/delivery-note/MAT-DN-00001"],
		["CUSTOMER-001", "/desk/sales-order/SAL-ORD-001"],
		["SAL-ORD-001", "/desk/sales-order/SAL-ORD-001"],
		["SAL-ORD-002", "/desk/sales-order/SAL-ORD-002"],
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

test("task tabs retain the sales table, combine filters and show the header date only once", async () => {
	const {elements, requests} = mount_list("Sales Order", {
		views: {waiting: true, blocked: true},
		deliveries: [{
			source: "formal", number: "SO1", delivery_date: "2026-12-30", task_label: "Review", task_issue: "Issue",
			items: [{delivery_date: "2027-01-01"}, {delivery_date: "2027-01-05"}],
		}],
	});
	assert.ok(!elements.some(e => e.props.text === "My Pending Tasks"));
	elements.find(e => e.props.name === "sales_person").val("  an ");
	elements.find(e => e.props.name === "po_no").val("0001");
	elements.find(e => e.props.text === "Needs Attention").events.click();
	await new Promise(setImmediate);
	const params = new URL(requests.at(-1), "http://localhost").searchParams;
	assert.equal(params.get("sales_person"), "an");
	assert.equal(params.get("po_no"), "0001");
	assert.equal(params.get("task_view"), "blocked");
	assert.equal(params.get("source"), "formal");
	assert.equal(elements.filter(e => e.props.text === "2026-12-30").length, 1);
	assert.equal(elements.find(e => e.props.text === "2026-12-30").props.rowspan, 2);
	assert.ok(!elements.some(e => e.props.text === "2027-01-01"));
	assert.ok(elements.some(e => e.tag === "<th>" && e.props.text === "Current Task"));
	assert.ok(elements.some(e => e.props.text === "Issue"));
});

test("selection uses parent IDs once, ignores historical rows, and resets on a new search", async () => {
	const {elements, downloads} = mount_list("Delivery Note", {
		can_export: true, deliveries: [
			{source: "formal", number: "DN-1", items: [{}, {}]},
			{source: "archive", number: "DN-2", items: [{}]},
			{source: "formal", number: "DN-3", items: [{}]},
		],
	});
	await new Promise(setImmediate);
	const boxes = elements.filter(e => e.props.type === "checkbox");
	assert.equal(boxes.length, 3);
	boxes[1].prop("checked", true).events.change();
	assert.equal(boxes[0].props.indeterminate, true);
	boxes[0].prop("checked", true).events.change();
	elements.find(e => e.props.text === "Export (2)").events.click();
	assert.deepEqual(Array.from(downloads[0].args.names), ["DN-1", "DN-3"]);
	elements.find(e => e.props.text === "All deliveries").events.click();
	await new Promise(setImmediate);
	elements.find(e => e.props.text === "Export").events.click();
	assert.equal(downloads[1].args.filters.source, "all");
	assert.ok(!("names" in downloads[1].args));
	assert.ok(!("start" in downloads[1].args.filters));
});

test("read-only company deliveries open details and stay outside register export selections", async () => {
	const {elements, requests, downloads, confirmations} = mount_list("Delivery Note", {
		can_export: true, export_total: 1,
		deliveries: [
			{source: "formal", number: "DN-OWN", items: []},
			{source: "formal", number: "DN-OTHER", read_only: true, items: []},
		],
		delivery_detail: {display_number: "DN-OTHER", customer_name: "Optics customer", items: [{goods_name: "Lens", qty: 3}]},
	});
	await new Promise(setImmediate);
	assert.ok(elements.some(node => node.props.href === "/desk/delivery-note/DN-OWN"));
	assert.ok(!elements.some(node => node.props["aria-label"] === "Select DN-OTHER"));
	elements.find(node => node.tag === "<button>" && node.props.text === "DN-OTHER").events.click();
	await new Promise(setImmediate);
	assert.ok(requests.at(-1).includes(".get_delivery_detail?delivery_note=DN-OTHER"));
	assert.ok(elements.some(node => node.props.text === "Lens"));
	elements.find(node => node.props.text === "Export").events.click();
	assert.match(confirmations[0], /1 system documents within your export scope/);
	assert.equal(downloads[0].args.expected_total, 1);
});

test("order delivery progress opens a read-only company delivery", async () => {
	const {elements, requests} = mount_list("Sales Order", {
		progress: {source: "formal", percent: 50, items: [{
			deliveries: [{reference: {source: "formal", number: "DN-OTHER", read_only: true}, qty: 3}],
		}]},
		delivery_detail: {display_number: "DN-OTHER", items: []},
	});
	await new Promise(setImmediate);
	elements.find(node => node.tag === "<button>" && node.props.text === "50%").events.click();
	await new Promise(setImmediate);
	elements.find(node => node.tag === "<button>" && node.props.text === "DN-OTHER").events.click();
	assert.ok(requests.at(-1).includes(".get_delivery_detail?delivery_note=DN-OTHER"));
});

test("advanced list preserves the register filters and clears checked system records", async () => {
	const {elements, list, requests} = mount_list("Sales Order", {
		can_export: true, deliveries: [{source: "formal", number: "SO-1"}],
	});
	const control = text => elements.find(e => e.props.text === text);
	elements.find(e => e.props.name === "po_no").val("0009");
	control("All orders").events.click();
	await new Promise(setImmediate);
	const last_query = requests.at(-1);
	elements.find(e => e.props.type === "checkbox").prop("checked", true).events.change();
	assert.ok(control("Export (1)"));
	control("Advanced List").events.click();
	assert.equal(list._akiRegister.active, false);
	control("Return to sales order search").events.click();
	await new Promise(setImmediate);
	assert.equal(list._akiRegister.active, true);
	assert.equal(requests.at(-1), last_query);
	assert.equal(control("Export").props.disabled, false);
	elements.find(e => e.tag === "<form>").events["input change"]();
	assert.equal(control("Export").props.disabled, true);
});

test("a link carrying native filters starts in the advanced list", () => {
	for (const doctype of ["Sales Order", "Delivery Note"]) {
		const {list, requests} = mount_list(doctype);
		assert.equal(list._akiRegister.active, false);
		assert.equal(requests.length, 0);
	}
});

test("the server's calculated sales status takes precedence over the stored status", async () => {
	const {elements} = mount_list("Sales Order", {deliveries: [{
		source: "formal", number: "SO1", status: "To Deliver and Bill", display_status: "Overdue",
	}]});
	await new Promise(setImmediate);
	assert.ok(elements.some(e => e.props.text === "Overdue" && e.props.class.includes("red")));
	assert.ok(!elements.some(e => e.props.text === "To Deliver and Bill"));
});

test("owner exports confirm the permitted count, with explicit selections counted separately", async () => {
	const deliveries = [1, 2, 3].map(n => ({source: "formal", number: "DN-" + n}));
	const opts = {deliveries, can_export: true, owner_export_total: 2};
	const {elements, confirmations, downloads} = mount_list("Delivery Note", opts);
	const none = mount_list("Delivery Note", {...opts, owner_export_total: 0});
	await new Promise(setImmediate);
	assert.equal(none.elements.find(e => e.props.text === "Export").props.disabled, true);
	elements.find(e => e.props.text === "Export").events.click();
	assert.match(confirmations[0], /2 system documents you own out of 3/);
	assert.equal(downloads[0].args.expected_total, 2);
	elements.find(e => e.props["aria-label"] === "Select DN-1").prop("checked", true).events.change();
	elements.find(e => e.props.text === "Export (1)").events.click();
	assert.equal(downloads[1].args.expected_total, 1);
});

test("historical delivery failures still allow the formal export and update scope returned by the server", async () => {
	const options = {
		deliveries: [{source: "formal", number: "DN-OWN"}, {source: "formal", number: "DN-OTHER", read_only: true}],
		can_export: true, can_update: true, history_unavailable: true,
	};
	const formal = mount_list("Delivery Note", {...options, export_total: 1, export_source: "formal"});
	const blocked = mount_list("Delivery Note", options);
	const button = (view, label) => view.elements.find(e => e.tag === "<button>" && e.props.text === label);
	await new Promise(setImmediate);
	for (const view of [formal, blocked]) button(view, "All deliveries").events.click();
	await new Promise(setImmediate);
	assert.ok(formal.elements.some(e => e.props.text === "Historical deliveries are temporarily unavailable."));
	assert.equal(button(formal, "Export").props.disabled, false);
	button(formal, "Export").events.click();
	assert.match(formal.confirmations[0], /1 system documents within your export scope/);
	assert.equal(formal.downloads[0].args.expected_total, 1);
	assert.equal(formal.downloads[0].args.filters.source, "formal");
	formal.elements.find(e => e.props["aria-label"] === "Select DN-OWN").prop("checked", true).events.change();
	button(formal, "Update template").events.click();
	assert.equal(formal.updates[0].register_update.filters.source, "formal");
	assert.deepEqual(Array.from(formal.updates[0].get_checked_items()), ["DN-OWN"]);
	assert.equal(button(blocked, "Export").props.disabled, true);
	assert.equal(button(blocked, "Update template").props.disabled, true);
});

test("Desk hides the register before the hide event and restores both scroll offsets on return", async () => {
	for (const doctype of ["Sales Order", "Delivery Note"]) {
		const {list, requests} = mount_list(doctype, {deliveries: [{source: "formal", number: "DOC"}]});
		const grid = list._akiRegister.grid;
		const wrapper = list.page.wrapper;
		let visible = true;
		const offsets = {};
		grid[0] = {getClientRects: () => visible ? [{}] : []};
		for (const method of ["scrollTop", "scrollLeft"]) {
			grid[method] = value => {
				if (value === undefined) return visible ? offsets[method] : 0;
				offsets[method] = value;
				return grid;
			};
		}
		await new Promise(setImmediate);
		grid.scrollTop(240).scrollLeft(110);
		grid.events["scroll pointerdown keydown click"]();
		visible = false;
		wrapper.events["hide.akiUnifiedSalesOrders"]({target: wrapper[0]});
		grid.scrollTop(0).scrollLeft(0);
		visible = true;
		wrapper.events["show.akiUnifiedSalesOrders"]({target: wrapper[0]});
		await new Promise(setImmediate);
		assert.equal(requests.length, 2);
		assert.deepEqual(offsets, {scrollTop: 240, scrollLeft: 110});
	}
});
