const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../sales_product_item_list.js"), "utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));

function setup({is_sales_item = 1, read_only = false, aki_order_pricing = false, can_edit = true,
	can_maintain_items, can_view_stock = true} = {}) {
	const lookups = [];
	const saves = [];
	const messages = [];
	const alerts = [];
	let active_dialog;

	class Dialog {
		constructor({fields, primary_action}) {
			this.fields = fields;
			this.primary_action = primary_action;
			this.values = Object.fromEntries(fields.filter(field => field.default !== undefined)
				.map(field => [field.fieldname, field.default]));
			this.fields_dict = {detail: {$wrapper: {html: html => { this.html = html; }, on() {}}}};
		}

		show() {
			this.is_visible = true;
			active_dialog = this;
		}

		hide() {
			this.is_visible = false;
		}

		get_primary_btn() {
			return {prop: (key, disabled) => {
				assert.equal(key, "disabled");
				this.disabled = disabled;
			}};
		}

		get_value(key) {
			return this.values[key];
		}

		async set_value(key, value) {
			this.values[key] = value;
		}

		select_price_list(name) {
			this.values.price_list = name;
			this.fields.find(field => field.fieldname === "price_list").onchange();
		}

		save() {
			return this.primary_action({...this.values});
		}
	}

	const window = {};
	const frappe = {
		boot: {read_only, aki_order_pricing, aki_permission_policy: {can_maintain_items}},
		listview_settings: {},
		ui: {Dialog},
		utils: {escape_html: String},
		db: {
			get_value(doctype, price_list, fieldname) {
				assert.equal(doctype, "Price List");
				assert.equal(fieldname, "currency");
				return new Promise((resolve, reject) => {
					lookups.push({
						price_list,
						complete: currency => resolve({message: {currency}}),
						reject,
					});
				});
			},
		},
		async call({method, args}) {
			if (method.endsWith(".get_sales_product_detail")) {
				return {message: {
					can_edit, can_view_stock, product: {item_code: "ITEM", item_group: "成品", is_sales_item},
					prices: [{name: "PRICE-1", price_list: "Local", currency: "CNY", price_list_rate: 5}],
				}};
			}
			saves.push({method: method.split(".").at(-1), args: {...args}});
			return {message: {item_code: "ITEM"}};
		},
		msgprint: message => messages.push(message),
		show_alert: message => alerts.push(message),
		set_route() {},
	};
	vm.runInNewContext(script, {
		window,
		frappe,
		__: text => text,
		is_null: value => value == null || String(value).trim() === "",
		format_currency: String,
	});

	return {
		lookups, saves, messages, alerts,
		create() {
			window.client_akivision_create_sales_product({refresh() {}}, "成品");
			return active_dialog;
		},
		async detail() {
			await window.client_akivision_show_sales_product("ITEM", "all");
			return active_dialog;
		},
		async edit() {
			await window.client_akivision_show_sales_product("ITEM");
			active_dialog.save();
			if (!aki_order_pricing) active_dialog.select_price_list(active_dialog.values.price_list);
			return active_dialog;
		},
	};
}

test("purchase-only products without master access and read-only sites offer no product editor", async () => {
	for (const options of [{is_sales_item: 0}, {read_only: true}, {can_edit: false}]) {
		const dialog = await setup(options).detail();
		assert.equal(dialog.primary_action, undefined);
	}
});

test("a sales-only user cannot open product creation or edit, even with an old detail response", async () => {
	const sales = setup({can_maintain_items: false});
	assert.equal(sales.create(), undefined);
	assert.equal((await sales.detail()).primary_action, undefined);
});

test("master data can edit a non-selling finished item without seeing a fake stock balance", async () => {
	const master = setup({can_maintain_items: true, can_view_stock: false, is_sales_item: 0, aki_order_pricing: true});
	const detail = await master.detail();
	assert.doesNotMatch(detail.html, /授权仓库实际库存/);
	assert.equal(typeof detail.primary_action, "function");
	const editor = await master.edit();
	assert.equal(editor.fields.find(field => field.fieldname === "item_group").read_only, true);
	assert.match((await setup({can_view_stock: true}).detail()).html, /授权仓库实际库存/);
});

test("editing a sellable product retains its original group when read-only values are omitted", async () => {
	const form = setup({can_maintain_items: true, aki_order_pricing: true});
	const editor = await form.edit();
	assert.equal(editor.fields.find(field => field.fieldname === "item_group").read_only, true);
	delete editor.values.item_group;
	await editor.save();
	assert.equal(form.saves[0].args.item_group, "成品");
});

test("order pricing removes selling prices from both product editors", async () => {
	const form = setup({aki_order_pricing: true});
	for (const editor of [form.create(), await form.edit()]) {
		assert.equal(editor.fields.some(field => ["price_list", "price_name", "price", "currency"].includes(field.fieldname)), false);
		await editor.save();
	}
	assert.equal(form.lookups.length, 0);
	assert.equal(form.saves.length, 2);
	assert.equal(form.saves.some(save => "price" in save.args), false);
});

test("zero is a sales price and pricing can be omitted only as a pair", async () => {
	const {create, lookups, saves, messages} = setup();
	const dialog = create();
	dialog.values.price = 0;
	await dialog.save();
	assert.equal(saves.length, 0);
	assert.equal(messages.at(-1), "请先选择销售价目表。");

	delete dialog.values.price;
	dialog.select_price_list("Local");
	await flush();
	lookups[0].complete("CNY");
	await flush();
	await dialog.save();
	assert.equal(saves.length, 0);
	assert.equal(messages.at(-1), "请填写销售价格。");

	dialog.values.price = 0;
	await dialog.save();
	assert.equal(saves[0].args.price, 0);
	assert.equal(saves[0].args.currency, "CNY");

	await create().save();
	for (const field of ["price_list", "price", "currency"]) {
		assert.ok(!(field in saves[1].args));
	}
});

for (const form of ["create", "edit"]) {
	test(`${form} product cannot save while the newly selected currency is loading`, async () => {
		const context = setup();
		const dialog = await context[form]();
		if (form === "create") dialog.select_price_list("Local");
		await flush();
		context.lookups[0].complete("CNY");
		await flush();
		assert.equal(dialog.values.currency, "CNY");

		dialog.select_price_list("Export");
		dialog.values.price = 19.5;
		await flush();
		assert.equal(dialog.values.currency, "");
		assert.equal(dialog.disabled, true);
		await dialog.save();
		assert.equal(context.saves.length, 0);

		context.lookups[1].complete("USD");
		await flush();
		assert.equal(dialog.disabled, false);
		await dialog.save();
		const {method, args} = context.saves[0];
		assert.equal(method, form === "edit" ? "update_sales_product" : "create_sales_product");
		assert.equal(args.price_list, "Export");
		assert.equal(args.price, 19.5);
		assert.equal(args.currency, "USD");
	});
}

test("only the latest currency lookup wins when the same price list is reselected", async () => {
	const {create, lookups} = setup();
	const dialog = create();
	for (const list of ["Local", "Export", "Local"]) {
		dialog.select_price_list(list);
		await flush();
	}
	assert.deepEqual(lookups.map(request => request.price_list), ["Local", "Export", "Local"]);
	lookups[1].complete("USD");
	await flush();
	assert.equal(dialog.values.currency, "");
	assert.equal(dialog.disabled, true);
	lookups[2].complete("CNY");
	await flush();
	lookups[0].complete("EUR");
	await flush();
	assert.equal(dialog.values.currency, "CNY");
	assert.equal(dialog.disabled, false);
});

test("a failed lookup can be retried without submitting an unconfirmed price", async () => {
	const {create, lookups, saves, alerts} = setup();
	const dialog = create();
	dialog.select_price_list("Local");
	dialog.values.price = 8;
	await flush();
	lookups[0].reject(new Error("Network interrupted"));
	await flush();
	assert.equal(alerts[0].indicator, "red");
	assert.equal(dialog.disabled, false);

	await dialog.save();
	assert.equal(dialog.disabled, true);
	await flush();
	lookups[1].complete("CNY");
	await flush();
	assert.equal(saves.length, 0);
	assert.equal(dialog.disabled, false);

	await dialog.save();
	assert.equal(saves[0].args.currency, "CNY");
});
