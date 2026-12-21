const assert = require("node:assert/strict");
const fs = require("node:fs");
const {test} = require("node:test");
const vm = require("node:vm");

const script = fs.readFileSync(require.resolve("../fulfilment_list.js"), "utf8");

function openList(doctype, fromHome = true) {
	const nodes = [], requests = [];
	function element(tag, attrs = {}) {
		const node = {
			0: {}, tag, attrs, events: {}, value: "",
			attr(key, value) { this.attrs[key] = value; return this; },
			on(event, fn) { this.events[event.split(".")[0]] = fn; return this; },
			trigger(event) { this.events[event]({target: this[0]}); },
			val(value) {
				if (value === undefined) return this.value;
				this.value = value;
				return this;
			},
		};
		for (const name of ["appendTo", "insertBefore", "insertAfter", "toggleClass", "hide", "toggle", "empty", "text"]) {
			node[name] = () => node;
		}
		nodes.push(node);
		return node;
	}
	const wrapper = element(), location = {search: ""};
	let route = ["List", doctype, "List"];
	const frappe = {
		boot: {aki_fulfilment_views: {[doctype]: {actionable: true}}},
		listview_settings: {},
		get_route: () => route,
		has_route_options: () => Boolean(Object.keys(frappe.route_options || {}).length),
		defaults: {get_user_default: () => "Company A"},
		ui: {form: {make_control: () => ({
			$input: element(), set_input(name) { this.name = name; }, get_value() { return this.name; },
		})}},
		utils: {debounce: fn => fn},
		call: ({args}) => new Promise(resolve => requests.push({args, resolve})),
	};
	const job_home = {take_view() { const take = fromHome; fromHome = false; return take; }};
	vm.runInNewContext(script, {
		frappe, window: {client_akivision: {job_home}, location}, document: {}, $: element, __: s => s,
	});
	const list = {
		doctype, page: {wrapper}, view_name: "List", render() {}, set_result_height() {},
		update_url_with_filters() { location.search = "?status=Draft"; },
	};
	frappe.listview_settings[doctype].onload(list);
	return {
		requests, list, frappe, location,
		active: () => nodes.find(n => n.attrs["aria-pressed"] === "true").attrs.text,
		click: text => nodes.find(n => n.attrs.text === text).trigger("click"),
		search: query => nodes.find(n => n.attrs.type === "search").val(query).trigger("input"),
		hide(...parts) { route = parts; wrapper.trigger("hide"); },
		show() { route = ["List", doctype, "List"]; wrapper.trigger("show"); },
		async respond(index, next_page = null) {
			requests[index].resolve({message: {tasks: [], next_page}});
			await new Promise(setImmediate);
		},
	};
}

test("returning from a task refreshes the same company, search and page", async () => {
	for (const doctype of ["Work Order", "Material Request", "Quality Inspection"]) {
		const flow = openList(doctype);
		flow.list.update_url_with_filters();
		assert.equal(flow.location.search, "");
		flow.search("ITEM-1");
		await flow.respond(1, 2);
		flow.click("Next");
		await flow.respond(2);
		flow.hide("Form", doctype, "DOC-1");
		flow.show();
		assert.equal(flow.active(), "My Pending Tasks");
		assert.equal(flow.requests.length, 4);
		assert.deepEqual(flow.requests[3].args, flow.requests[2].args);
		assert.equal(flow.requests[3].args.page, 2);
		assert.equal(flow.requests[3].args.query, "ITEM-1");
	}
});

test("explicit URL or route filters take precedence on the same visible list", async () => {
	for (const url of [true, false]) {
		const flow = openList("Work Order");
		if (url) flow.location.search = "?status=Draft";
		else flow.frappe.route_options = {status: "Draft"};
		flow.show();
		await flow.respond(0);
		assert.equal(flow.active(), "All Documents");
		assert.equal(flow.requests.length, 1);
		if (url) assert.equal(flow.location.search, "?status=Draft");
		else assert.equal(flow.frappe.route_options.status, "Draft");
	}
});

test("a manually selected task tab also yields to a filtered link", () => {
	const flow = openList("Quality Inspection", false);
	assert.equal(flow.requests.length, 0);
	flow.click("My Pending Tasks");
	assert.equal(flow.active(), "My Pending Tasks");
	flow.frappe.route_options = {docstatus: 0};
	flow.show();
	assert.equal(flow.active(), "All Documents");
	assert.equal(flow.requests.length, 1);
});

test("a filtered return from a form and an unrelated menu visit leave the login view", () => {
	for (const filtered of [true, false]) {
		const flow = openList("Material Request");
		if (filtered) {
			flow.hide("Form", "Material Request", "MR-1");
			flow.location.search = "?status=Pending";
		} else flow.hide("desktop");
		flow.show();
		assert.equal(flow.active(), "All Documents");
		assert.equal(flow.requests.length, 1);
		flow.list.update_url_with_filters();
		assert.equal(flow.location.search, "?status=Draft");
	}
});
