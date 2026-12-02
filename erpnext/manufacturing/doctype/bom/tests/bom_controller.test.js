const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");

function setup(doc = {}) {
	const frm = {doc, cscript: {}};
	const handlers = {}, calls = [];
	const context = {
		__: value => value,
		cur_frm: frm,
		extend_cscript() {},
		frappe: {
			provide() {}, tour: {},
			call(options) { calls.push(options); return Promise.resolve({}); },
			ui: {form: {on(doctype, event, handler) {
				handlers[doctype] ||= {};
				if (typeof event === "object") Object.assign(handlers[doctype], event);
				else handlers[doctype][event] = handler;
			}}},
		},
		erpnext: {
			bom: {},
			taxes_and_totals: class {
				constructor(options) { Object.assign(this, options); }
			},
		},
	};
	vm.createContext(context);
	// Load both real implementations so the inherited no-argument call is covered.
	vm.runInContext(fs.readFileSync(path.resolve(__dirname, "../../../../public/js/controllers/transaction.js"), "utf8"), context);
	vm.runInContext(fs.readFileSync(path.resolve(__dirname, "../bom.js"), "utf8"), context);
	const controller = new context.erpnext.bom.BomController({frm});
	const applications = [];
	controller.apply_price_list = (...args) => applications.push(args);
	controller.set_dynamic_labels = () => {};
	controller.get_company_currency = () => "CNY";
	return {controller, frm, applications, handlers, calls};
}

test("the inherited same-currency callback reprices a Price List BOM without a document argument", () => {
	const {controller, applications} = setup({rm_cost_as_per: "Price List", price_list_currency: "CNY"});
	controller.price_list_currency();
	assert.deepEqual(applications, [[null, true]]);
});

test("omitted and undefined arguments resolve the current form document on every call", () => {
	const {controller, frm, applications} = setup({rm_cost_as_per: "Valuation Rate"});
	controller.plc_conversion_rate();
	assert.equal(applications.length, 0);
	frm.doc = {rm_cost_as_per: "Price List"};
	controller.plc_conversion_rate(undefined);
	assert.deepEqual(applications, [[null, true]]);
});

test("legacy callers can still supply an explicit document", () => {
	const {controller, applications} = setup({rm_cost_as_per: "Valuation Rate"});
	controller.plc_conversion_rate({rm_cost_as_per: "Price List"});
	assert.equal(applications.length, 1);
	controller.frm.doc.rm_cost_as_per = "Price List";
	controller.plc_conversion_rate({rm_cost_as_per: "Last Purchase Rate"});
	assert.equal(applications.length, 1);
});

test("Valuation Rate and Last Purchase Rate BOMs do not apply a price list", () => {
	for (const basis of ["Valuation Rate", "Last Purchase Rate"]) {
		const {controller, applications} = setup({rm_cost_as_per: basis, price_list_currency: "CNY"});
		controller.price_list_currency();
		assert.equal(applications.length, 0);
	}
});

test("the price-list recursion guard remains effective", () => {
	const {controller, applications} = setup({rm_cost_as_per: "Price List", price_list_currency: "CNY"});
	controller.in_apply_price_list = true;
	controller.price_list_currency();
	assert.equal(applications.length, 0);
});

test("foreign-currency lookup still updates the exchange rate and supports the legacy field callback", () => {
	const {controller, frm, applications} = setup({
		rm_cost_as_per: "Price List", price_list_currency: "USD", posting_date: "2026-12-02",
	});
	const changes = [];
	controller.get_exchange_rate = (date, from, to, callback) => {
		assert.deepEqual([date, from, to], ["2026-12-02", "USD", "CNY"]);
		callback(7.2);
	};
	frm.set_value = (field, value) => {
		changes.push([field, value]);
		frm.doc[field] = value;
		controller.plc_conversion_rate(frm.doc);
	};
	controller.price_list_currency();
	assert.deepEqual(changes, [["plc_conversion_rate", 7.2]]);
	assert.deepEqual(applications, [[null, true]]);
});

test("mapped documents keep the inherited no-lookup branch", () => {
	const {controller, applications} = setup({
		rm_cost_as_per: "Price List", price_list_currency: "USD", __onload: {load_after_mapping: true},
	});
	controller.get_exchange_rate = () => assert.fail("mapped rate must not be replaced");
	controller.price_list_currency();
	assert.deepEqual(applications, [[null, true]]);
});

test("form event arguments never cause preview costing to persist a BOM", async () => {
	const {frm, handlers, calls} = setup({name: "new-bom-preview", __islocal: 1});
	for (const argument of [undefined, false, "BOM", "true", 1]) {
		await handlers.BOM.update_cost(frm, argument, frm.doc.name);
		const request = calls.at(-1);
		assert.equal(request.doc, frm.doc);
		assert.equal(request.method, "update_cost");
		assert.equal(request.args.save, false);
	}
});

test("an explicit update-cost action still saves when requested", async () => {
	const {frm, handlers, calls} = setup({name: "BOM-SAVED"});
	await handlers.BOM.update_cost(frm, true);
	assert.equal(calls.at(-1).args.save, true);
});
