const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(
	require.resolve("../../../client_akivision/page/aki_fulfilment_settings/aki_fulfilment_settings.js"),
	"utf8",
);

test("save is blocked before a typed company is confirmed and recovers when switching is cancelled", async () => {
	const layerField = "custom_enable_layered_manufacturing";
	const snapshot = {
		company: "Company A",
		modified: "original",
		fields: {
			[layerField]: { label: "Layered Manufacturing", fieldtype: "Check", value: 0 },
		},
		missing_fields: [],
		checks: [],
	};
	const posts = [];
	let save;
	let changeCompany;
	let cancelSwitch;
	let editField;
	let inputEvent;
	let selectedCompany;
	let saveDisabled;

	function element() {
		const node = {};
		for (const method of ["addClass", "appendTo", "attr", "empty", "text", "toggle", "on", "prop"]) {
			node[method] = () => node;
		}
		return node;
	}

	const company = {
		$input: element(),
		$wrapper: element(),
		get_value: () => selectedCompany,
		set_input(value) {
			selectedCompany = value;
		},
	};
	company.$input.on = (event, callback) => {
		if (event === "input") inputEvent = callback;
	};

	const frappe = {
		pages: { "aki-fulfilment-settings": {} },
		ui: {
			make_app_page: () => ({
				add_field(df) {
					changeCompany = df.change;
					return company;
				},
				set_primary_action(label, callback) {
					save = callback;
					return { prop: (name, value) => { saveDisabled = value; } };
				},
				set_secondary_action() {},
			}),
			form: {
				make_control({ doc, df }) {
					editField = (value) => {
						doc[df.fieldname] = value;
						df.change();
					};
					return {};
				},
			},
		},
		confirm(message, proceed, cancel) {
			cancelSwitch = cancel;
		},
		async call({ method, args }) {
			if (method.endsWith(".get_settings")) return { message: snapshot };
			posts.push(JSON.parse(JSON.stringify(args)));
			return { message: snapshot };
		},
		show_alert() {},
	};
	vm.runInNewContext(source, { frappe, $: element, __: (value) => value, cint: Number });
	frappe.pages["aki-fulfilment-settings"].on_page_load({});
	await new Promise(setImmediate);

	editField(1);
	assert.equal(saveDisabled, false);
	selectedCompany = "Company B";
	inputEvent();
	assert.equal(saveDisabled, true);
	await save();
	assert.deepEqual(posts, []);

	changeCompany();
	cancelSwitch();
	assert.equal(selectedCompany, "Company A");
	assert.equal(saveDisabled, false);
	await save();
	assert.deepEqual(posts, [{ company: "Company A", modified: "original", values: { [layerField]: 1 } }]);
});
