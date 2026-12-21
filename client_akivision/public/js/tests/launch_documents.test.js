const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

function form(doctype, extra = {}) {
	const handlers = {}, buttons = {}, uploads = [], messages = [], pages = [];
	const frm = {
		doctype, meta: {}, doc: {name: "QA 1 & 2", docstatus: 0, ...extra},
		is_new: () => false, is_dirty: () => false, has_perm: () => true,
		add_custom_button(label, click) { buttons[label] = click; },
	};
	const frappe = {
		ui: {
			form: {on(dt, events) { handlers[dt] = events; }},
			FileUploader: class { constructor(opts) { uploads.push(opts); } },
			Dialog: class {
				constructor(opts) { frappe.dialog = this; this.opts = opts; this.values = {component: "0"}; }
				get_value(key) { return this.values[key]; }
				set_value(key, value) { this.values[key] = value; }
				get_secondary_btn() { return {toggle: value => { this.cancel = value; }}; }
				show() {} hide() { this.closed = true; }
			},
		},
		user: {has_role: () => true}, boot: {lang: "zh"},
		model: {can_print: () => true},
		get_list: (dt, filters) => {
			assert.equal(dt, "Print Format");
			assert.equal(filters.doc_type, doctype);
			return [{name: "AKI Sales Contract"}, {name: "Customer B"}, {name: "Old", disabled: 1}, {name: "Raw", raw_printing: 1}];
		},
		prompt(fields, callback) { frappe.choice = fields[0]; frappe.choose = callback; },
		msgprint: message => messages.push(message), show_alert: message => messages.push(message),
	};
	const ctx = {frappe, cur_frm: frm, URLSearchParams, __: key => key, flt: Number,
		window: {cur_frm: frm, open: url => pages.push(new URL(url, "https://example.invalid"))}};
	const file = doctype === "Work Order" ? "material_watch" : "customer_documents";
	vm.runInNewContext(fs.readFileSync(require.resolve("../" + file + ".js"), "utf8"), ctx);
	const refresh = () => handlers[doctype].refresh(frm);
	refresh();
	return {frm, frappe, buttons, uploads, pages, messages, refresh};
}

test("delivery uses the current customer's enabled format and requires confirmation after fallback", () => {
	const ui = form("Delivery Note", {customer: "B", __onload: {
		aki_print_customer: "B", aki_delivery_print_format: "Customer B",
	}});
	const show = ui.buttons["Customer Delivery Note"];
	show();
	assert.equal(ui.frappe.choice.default, "Customer B");
	assert.equal(ui.frappe.choice.options.includes("Raw"), false);
	ui.frappe.choose({format: "Customer B"});
	assert.equal(ui.pages[0].searchParams.get("name"), ui.frm.doc.name);
	assert.equal(ui.pages[0].searchParams.get("format"), "Customer B");
	ui.frm.doc.__onload.aki_delivery_print_format = "Old";
	show();
	assert.equal(ui.frappe.choice.default, "Standard");
	assert.ok(ui.frappe.choice.description);
	ui.frappe.choose({format: "Old"});
	ui.frm.doc = {name: "Different"};
	ui.frappe.choose({format: "Standard"});
	assert.equal(ui.pages.length, 1);
});

test("an unverified delivery preference requires a manual choice, a verified blank uses the default", () => {
	const ui = form("Delivery Note", {customer: "B", __onload: {}});
	const show = ui.buttons["Customer Delivery Note"];
	for (const context of [{}, {aki_print_customer: "A", aki_delivery_print_format: "Customer B"}]) {
		ui.frm.doc.__onload = context;
		show();
		assert.equal(ui.frappe.choice.default, "");
		assert.equal(ui.frappe.choice.options[0], "");
		assert.match(ui.frappe.choice.description, /could not be verified/);
		ui.frappe.choose({format: ""});
		assert.equal(ui.pages.length, 0);
	}
	ui.frappe.choose({format: "Standard"});
	assert.equal(ui.pages[0].searchParams.get("format"), "Standard");
	ui.frm.doc.__onload = {aki_print_customer: "B"};
	show();
	assert.equal(ui.frappe.choice.default, "Standard");
	assert.equal(ui.frappe.choice.description, "");
});

test("inspection editing defaults the current user only on new manual inspections", () => {
	const handlers = {}, assignments = [];
	const frappe = {
		ui: {form: {on(dt, events) { handlers[dt] = events; }}},
		session: {user: "current"},
	};
	vm.runInNewContext(fs.readFileSync(require.resolve("../quality_inspection_layout.js"), "utf8"), {frappe});
	const validate = handlers["Quality Inspection"].validate;
	const frm = {
		doc: {docstatus: 0, custom_aki_purchase_receiving_draft: 1},
		is_new: () => false, set_value: (key, value) => assignments.push([key, value]),
	};
	validate(frm);
	handlers["Purchase Quality Inspection Item"].accepted_qty(frm);
	frm.doc.custom_aki_purchase_receiving_draft = 0;
	validate(frm);
	frm.is_new = () => true;
	frm.doc.inspected_by = "inspector";
	validate(frm);
	assert.equal(assignments.length, 0);
	frm.doc.inspected_by = "";
	validate(frm);
	assert.deepEqual(assignments, [["inspected_by", "current"]]);
});

test("only saved writable drafts offer private uploads and unsaved changes block print", () => {
	for (const [dt, action] of [["Sales Order", "Attach Customer Contract"], ["Quality Inspection", "Attach Inspection Files"]]) {
		const ui = form(dt);
		ui.buttons[action]();
		const [u] = ui.uploads;
		assert.equal(u.doctype, dt);
		assert.equal(u.docname, ui.frm.doc.name);
		assert.equal(u.make_attachments_public, false);
		assert.equal(u.allow_toggle_private, false);
		delete ui.buttons[action];
		ui.frm.has_perm = () => false;
		ui.refresh();
		assert.equal(ui.buttons[action], undefined);
		if (dt === "Sales Order") {
			ui.frm.is_dirty = () => true;
			ui.buttons["Sales Contract"]();
			assert.equal(ui.messages.length, 1);
			assert.equal(ui.pages.length, 0);
		}
	}
});

test("arrival choices are read with GET, switch thresholds by source and cancel only the selected one", async () => {
	const {frappe, frm, buttons} = form("Work Order", {docstatus: 1, status: "In Process"});
	const changes = [];
	frappe.xcall = async (method, args, type) => {
		assert.equal(type, "GET");
		assert.equal(args.work_order, frm.doc.name);
		return [{item_code: "P", warehouse: "A"}, {item_code: "P", warehouse: "B", qty: 5}];
	};
	frappe.call = async opt => { changes.push(opt); };
	await buttons["Material Arrival Alert"]();
	const dialog = frappe.dialog;
	assert.equal(dialog.cancel, false);
	await dialog.opts.primary_action();
	assert.equal(changes.length, 0);
	dialog.set_value("component", "1");
	dialog.opts.fields[0].onchange();
	assert.equal(dialog.get_value("qty"), 5);
	assert.equal(dialog.cancel, true);
	await dialog.opts.secondary_action();
	assert.equal(changes[0].type, "POST");
	assert.equal(changes[0].args.warehouse, "B");
	assert.equal(changes[0].args.qty, 0);
	assert.equal(dialog.closed, true);
});
