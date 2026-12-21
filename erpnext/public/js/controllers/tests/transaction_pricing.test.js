const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

function form(doctype, items, enabled = true) {
	const erpnext = { payments: class {}, stale_rate_allowed: () => true };
	const frappe = {
		boot: { aki_order_pricing: enabled },
		scrub: (value) => value.toLowerCase().replaceAll(" ", "_"),
		get_doc: (_, key) => items[key] || items.find((d) => d.name === key),
		model: {
			round_floats_in() {},
			set_value(dt, name, field, value) {
				frappe.get_doc(dt, name)[field] = value;
			},
		},
	};
	const context = vm.createContext({
		erpnext, frappe, in_list: () => true, cint: Number, flt: (n) => Number(n) || 0, precision: () => 2,
		locals: { row: items }, $: { each: (rows, apply) => rows.forEach((r, i) => apply(i, r)) },
	});
	for (const file of ["../taxes_and_totals.js", "../transaction.js"]) {
		vm.runInContext(readFileSync(require.resolve(file), "utf8"), context);
	}
	const controller = new erpnext.TransactionController();
	controller.frm = { doctype, doc: { doctype, items } };
	return controller;
}

test("order lines keep their negotiated rate across batch, price list and quantity changes", () => {
	const row = { item_code: "X", batch_no: "B1", rate: 203, price_list_rate: 0 };
	const controller = form("Sales Order", [row]);
	let totals = 0;
	controller.calculate_taxes_and_totals = () => totals++;
	controller.batch_no(null, "row", 0);
	controller.price_list_rate(null, "row", 0);
	controller.apply_pricing_rule(row, true);
	assert.equal(totals, 2);
	assert.equal(row.use_serial_batch_fields, 1);
	assert.equal(row.rate, 203);
	assert.equal(controller._get_args().items.length, 0);
	assert.equal(form("Sales Order", [row], false)._get_args().items.length, 1);
	assert.equal(form("Purchase Order", [row])._get_args().items.length, 1);
});

test("mixed invoices and deliveries reprice only standalone lines", () => {
	for (const doctype of ["Delivery Note", "Sales Invoice"]) {
		const rows = [
			{ name: "one", item_code: "X", so_detail: "SOI1" },
			{ name: "two", item_code: "X" },
			{ name: "three", item_code: "X", sales_order: "SO1" },
		];
		const controller = form(doctype, rows);
		const requested = controller._get_args().items;
		assert.equal(requested.length, 1);
		assert.equal(requested[0].name, "two");
		assert.equal(controller._get_args(rows[0]).items.length, 0);
		assert.equal(form(doctype, rows, false)._get_args().items.length, 3);
	}
});

test("a late pricing response cannot reprice a row now linked to an order", () => {
	for (const doctype of ["Delivery Note", "Sales Invoice"]) {
		const row = { name: "one", item_code: "A", rate: 100 };
		const controller = form(doctype, [row]);
		controller.calculate_taxes_and_totals = () => {};
		const [request] = controller._get_args().items;
		row.so_detail = "SOI";
		controller._set_values_for_item_list([{ ...request, price_list_rate: 90, rate: 90 }]);
		assert.equal(row.rate, 100);
		assert.equal(row.price_list_rate, undefined);
	}
});

test("an explicitly entered discount uses the negotiated rate as its base", () => {
	const row = { item_code: "X", rate: 101, price_list_rate: 0, discount_percentage: 10 };
	const controller = form("Sales Order", [row]);
	controller.set_gross_profit = () => {};
	controller.price_list_rate = () => assert.equal(row.price_list_rate, 101);
	controller.apply_discount_on_item(null, "row", 0, "discount_percentage");
	assert.equal(row.price_list_rate, 101);
	assert.equal(row.discount_percentage, 10);
});

test("a promotion on another item cannot add or remove discounts on order lines", () => {
	for (const doctype of ["Delivery Note", "Sales Invoice"]) {
		const linked = { name: "order", item_code: "A", rate: 100, so_detail: "SOI", pricing_rules: "original" };
		const independent = { name: "manual", item_code: "B", rate: 100 };
		const controller = form(doctype, [linked, independent]);
		const promotion = {
			apply_rule_on_other_items: '["A","B"]', apply_rule_on: "item_code",
			pricing_rule_for: "Discount Percentage", price_or_product_discount: "Price",
			pricing_rules: "promotion", discount_percentage: 10,
		};
		controller.apply_rule_on_other_items({ manual: promotion });
		assert.equal(linked.pricing_rules, "original");
		assert.equal(linked.discount_percentage, undefined);
		assert.equal(independent.discount_percentage, 10);
		controller.remove_pricing_rule_for_item(linked);
		const triggered = [];
		controller.frm.script_manager = { trigger: (_, dt, name) => triggered.push(name) };
		controller.remove_pricing_rule({ applied_on_items: "A,B", apply_on: "item_code" });
		assert.equal(linked.pricing_rules, "original");
		assert.equal(independent.discount_percentage, 0);
		assert.deepEqual(triggered, ["manual"]);
		form(doctype, [linked], false).apply_rule_on_other_items({ manual: promotion });
		assert.equal(linked.discount_percentage, 10);
	}
});

test("foreign-currency totals are recalculated even when no item needs a price lookup", () => {
	for (const dt of ["Sales Order", "Delivery Note", "Sales Invoice"]) {
		const row = { item_code: "A", rate: 100, qty: 1, base_amount: 700 };
		if (dt !== "Sales Order") row.so_detail = "SOI";
		const controller = form(dt, [row]);
		Object.assign(controller.frm.doc, { currency: "USD", conversion_rate: 7.2, price_list_currency: "CNY" });
		controller.get_company_currency = () => "CNY";
		controller.frm.set_df_property = () => {};
		controller.frm.set_value = (key, value) => { controller.frm.doc[key] = value; };
		controller.calculate_taxes_and_totals = () => controller.calculate_item_values();
		controller.conversion_rate();
		assert.equal(row.base_amount, 720);
		assert.equal(row.rate, 100);
		assert.equal(row.amount, 100);
	}
});
