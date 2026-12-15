const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(
	require.resolve("../../../client_akivision/page/sales_products/sales_products.js"), "utf8",
);

function setup() {
	const handlers = [];
	const filters = [];
	const item_code = { fieldname: "item_code" };
	const purpose = { fieldname: "is_sales_item" };
	const model = { fieldname: "custom_internal_model", fieldtype: "Data", permlevel: 0 };
	const state = {};

	class ListView {
		constructor(options) {
			Object.assign(this, options);
			this.meta = { fields: [item_code, purpose, model] };
			this.$result = { on: (event, selector, handler) => handlers.push({ selector, handler }) };
			this.filter_area = {
				remove: async (fieldname) => { state.removed = fieldname; },
				add: async (rules) => filters.push(...rules),
			};
		}
		setup_columns() {
			this.columns = [
				{ type: "Subject" },
				{ type: "Tag" },
				{ type: "Field", df: item_code },
				{ type: "Field", df: purpose },
			];
		}
		setup_filterable() {
			this.$result.on("click", ".filterable", () => {});
		}
		get_filters_for_args() {
			return filters;
		}
		get_search_params() {
			return new URLSearchParams(this.get_filters_for_args().map(([, field, operator, value]) =>
				[field, operator === "=" ? value : JSON.stringify([operator, value])],
			));
		}
	}

	const frappe = {
		pages: { "sales-products": {} },
		ui: { make_app_page() {} },
		views: { ListView },
		perm: { has_perm: () => true },
		utils: { escape_html: value => value.replaceAll("&", "&amp;").replaceAll("<", "&lt;") },
		msgprint: message => { state.message = message; },
		hide_msgprint: () => { state.closed = true; },
		set_route: (...route) => { state.route = route; },
	};
	vm.runInNewContext(source, {
		frappe, window: { location: { search: "" } }, URLSearchParams, __: (text) => text,
	});
	const wrapper = { addEventListener() {} };
	frappe.pages["sales-products"].on_page_load(wrapper);
	return { view: wrapper.sales_product_listview, handlers, filters, state, model };
}

test("product columns escape the model text and preserve the default export columns", () => {
	const { view, model } = setup();
	view.setup_columns();
	const model_column = view.columns[3];
	assert.equal(model_column.df.fieldname, "custom_internal_model");
	assert.equal(model_column.df.formatter("MODEL-A&amp;<B"), "MODEL-A&amp;amp;&lt;B");
	assert.equal(model.formatter, undefined);
	assert.equal(view.columns.some(column => column.df?.fieldname === "is_sales_item"), false);
	assert.deepEqual(view.export_columns.filter(column => column.df).map(column => column.df.fieldname),
		["item_code", "is_sales_item"]);
});

test("clicking model identifiers passes their exact text to the filter before native parsing", async () => {
	const { view, handlers, filters, state } = setup();
	view.setup_filterable();
	assert.equal(handlers[0].selector, ".custom_internal_model .filterable");
	assert.equal(handlers[1].selector, ".filterable");

	for (const value of ["MODEL-A|B,C&amp;D", "Today"]) {
		let stopped = false;
		await handlers[0].handler({
			currentTarget: { dataset: { filter: "custom_internal_model,=," + value } },
			stopImmediatePropagation() { stopped = true; },
		});
		assert.equal(stopped, true);
		assert.equal(state.removed, "custom_internal_model");
		assert.deepEqual(Array.from(filters.at(-1)), ["Item", "custom_internal_model", "=", value]);
	}
});

test("product list settings explain the fixed columns and open the ordinary Item list", () => {
	const { view, state } = setup();
	view.show_list_settings();
	assert.match(state.message.message, /shows Internal Model and hides Purpose/);
	state.message.primary_action.action();
	assert.equal(state.closed, true);
	assert.deepEqual(state.route, ["List", "Item", "List"]);
});

test("a bracketed model filter is encoded as a literal in the product list URL", () => {
	const { view, filters } = setup();
	const value = "[MODEL-A|B,C&amp;D]";
	filters.push(["Item", "item_code", "=", "001"], ["Item", "custom_internal_model", "=", value]);
	const params = view.get_search_params();
	assert.deepEqual(params.getAll("custom_internal_model").map(JSON.parse), [["=", value]]);
	assert.equal(params.get("item_code"), "001");
	assert.equal(params.get("product_scope"), "all");
});
