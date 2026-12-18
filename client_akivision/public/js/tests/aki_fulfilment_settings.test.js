const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(
	require.resolve("../../../client_akivision/page/aki_fulfilment_settings/aki_fulfilment_settings.js"),
	"utf8",
);

const layerField = "custom_enable_layered_manufacturing";

function companySettings() {
	return {
		company: "Company A",
		modified: "original",
		fields: {
			[layerField]: { label: "Layered Manufacturing", fieldtype: "Check", value: 0 },
		},
		missing_fields: [],
		checks: [],
	};
}

async function openSettingsPage(snapshot, postResponse = snapshot) {
	const posts = [];
	const controls = [];
	let save;
	let refresh;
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
				set_secondary_action(label, callback) {
					refresh = callback;
				},
			}),
			form: {
				make_control({ doc, df }) {
					controls.push(df.fieldname);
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
			return { message: postResponse };
		},
		show_alert() {},
	};
	vm.runInNewContext(source, { frappe, $: element, __: (value) => value, cint: Number });
	frappe.pages["aki-fulfilment-settings"].on_page_load({});
	await new Promise(setImmediate);

	return {
		posts,
		controls,
		save,
		editField,
		typeCompany(name) {
			selectedCompany = name;
			inputEvent();
		},
		cancelCompanySwitch() {
			changeCompany();
			cancelSwitch();
		},
		async refresh() {
			refresh();
			await new Promise(setImmediate);
		},
		get company() {
			return selectedCompany;
		},
		get saveDisabled() {
			return saveDisabled;
		},
	};
}

test("automatic receiving is the only receiving switch even with an older company snapshot", async () => {
	const snapshot = companySettings();
	const master = "custom_aki_auto_purchase_receiving";
	const retired = "custom_aki_direct_purchase_receipt";
	snapshot.fields = {
		[master]: {label: "Receiving", fieldtype: "Check", value: 0},
		[retired]: {label: "Legacy", fieldtype: "Check", value: 0},
	};
	const page = await openSettingsPage(snapshot);
	assert.deepEqual(page.controls, [master]);
	page.editField(1);
	await page.save();
	assert.deepEqual(page.posts[0].values, {[master]: 1});
});

test("save is blocked before a typed company is confirmed and recovers when switching is cancelled", async () => {
	const page = await openSettingsPage(companySettings());
	page.editField(1);
	assert.equal(page.saveDisabled, false);
	page.typeCompany("Company B");
	assert.equal(page.saveDisabled, true);
	await page.save();
	assert.deepEqual(page.posts, []);

	page.cancelCompanySwitch();
	assert.equal(page.company, "Company A");
	assert.equal(page.saveDisabled, false);
	await page.save();
	assert.deepEqual(page.posts, [{ company: "Company A", modified: "original", values: { [layerField]: 1 } }]);
});

test("a pending default can be retried after refreshing without changing fields", async () => {
	const snapshot = { ...companySettings(), defaults_pending: true, can_retry_defaults: false };
	const applied = { ...companySettings(), modified: "saved", defaults_pending: false };
	const page = await openSettingsPage(snapshot, applied);
	assert.equal(page.saveDisabled, true);

	snapshot.can_retry_defaults = true;
	await page.refresh();
	assert.equal(page.saveDisabled, false);
	await page.save();
	assert.deepEqual(page.posts, [{ company: "Company A", modified: "original", values: {} }]);
	assert.equal(page.saveDisabled, true);
});
