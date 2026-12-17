const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(
	require.resolve("../../../client_akivision/page/aki_fulfilment_tasks/aki_fulfilment_tasks.js"),
	"utf8",
);

function openTasksPage() {
	const calls = [];
	const routes = [];
	const wrapper = {};
	let changeCompany;
	let refresh;
	let input = "";

	function element(markup) {
		const node = {
			markup,
			children: [],
			events: {},
			text(value) { this.label = value; return this; },
			append(child) { this.children.push(child); return this; },
			appendTo(parent) { parent.append(this); return this; },
			empty() { this.children = []; return this; },
			on(event, callback, delegated) {
				this.events[delegated ? event + callback : event] = delegated || callback;
				return this;
			},
		};
		for (const method of ["attr", "hide", "addClass", "toggle", "prop"]) node[method] = () => node;
		return node;
	}

	const company = {
		$input: element(),
		$wrapper: element(),
		get_value: () => input,
		set_input: (value) => { input = value; },
	};
	const search = { $input: element(), get_value: () => "" };
	const body = element();
	const frappe = {
		pages: { "aki-fulfilment-tasks": {} },
		ui: { make_app_page: () => ({
			body,
			add_field(df) {
				if (df.fieldname !== "company") return search;
				changeCompany = df.change;
				return company;
			},
			set_secondary_action(label, callback) { refresh = callback; },
		}) },
		utils: { debounce: (callback) => callback },
		router: { slug: (value) => value },
		call: (request) => new Promise((resolve) => calls.push({ request, resolve })),
		set_route: (...args) => routes.push(args),
	};
	vm.runInNewContext(source, { frappe, $: element, __: (value) => value });
	frappe.pages["aki-fulfilment-tasks"].on_page_load(wrapper);
	wrapper.on_page_show();
	const [, , list] = body.children[0].children;

	function find(node, label) {
		if (node.label === label) return node;
		for (const child of node.children) {
			const match = find(child, label);
			if (match) return match;
		}
	}

	return {
		calls, routes, refresh,
		find: (label) => find(list, label),
		search: () => search.$input.events.input(),
		clear() {
			input = "";
			company.$wrapper.events["click.btn-clear"]();
		},
		type(value) {
			input = value;
			company.$input.events.input();
		},
		confirm(value) {
			input = value;
			changeCompany();
		},
		async respond(call, name, taskName = "REQUEST-A") {
			calls[call].resolve({ message: { company: name, role: "buying", roles: ["buying"], tasks: [{
				name: taskName, doctype: "Material Request", stage: "confirm_purchase", action: "claim_purchase", items: [],
			}] } });
			await new Promise(setImmediate);
		},
	};
}

test("clearing or typing a company removes tasks and discards a stale response", async () => {
	const page = openTasksPage();
	assert.equal(Object.hasOwn(page.calls[0].request.args, "company"), false);
	await page.respond(0, "Company A");
	const oldAction = page.find("Take Over Purchase Draft");
	assert.ok(oldAction);

	page.refresh();
	page.clear();
	page.search();
	await page.respond(1, "Company A");
	await oldAction.events.click.call(oldAction);
	assert.equal(page.calls.length, 2);
	assert.ok(page.find("Select a company to view fulfilment tasks."));
	assert.equal(page.find("REQUEST-A"), undefined);

	page.type("Company");
	assert.equal(page.calls.length, 2);
	page.confirm("Company B");
	assert.equal(page.calls[2].request.args.company, "Company B");
	assert.equal(page.calls[2].request.args.page, 1);
	await page.respond(2, "Company B", "REQUEST-B");
	assert.ok(page.find("REQUEST-B"));
});

test("a purchase draft response cannot navigate after company selection is invalidated", async () => {
	const page = openTasksPage();
	await page.respond(0, "Company A");
	const action = page.find("Take Over Purchase Draft");
	const pending = action.events.click.call(action);
	assert.equal(page.calls[1].request.args.material_request, "REQUEST-A");
	page.type("Company B");
	page.confirm("Company A");
	await page.respond(2, "Company A");
	page.calls[1].resolve({ message: "ORDER-A" });
	await pending;
	assert.deepEqual(page.routes, []);
});
