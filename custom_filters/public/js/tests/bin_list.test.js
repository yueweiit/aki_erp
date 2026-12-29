const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "..", "bin_list.js"), "utf8");
const company = ["Bin", "company", "=", "AKI"];
const warehouse = ["Bin", "warehouse", "in", ["FG - AKI", "FG2 - AKI"]];
const legacy_id = ["Bin", "name", "like", "%136820%"];
const full_column = (name, doctype = "Bin") => `\`tab${doctype}\`.\`${name}\``;

function make_bin_list({
	exact = "", saved = [], advanced = [], configured_columns = [], sort_by = "name", view = "List",
	hidden_field = "", values = true,
} = {}) {
	const listview_settings = {};
	const meta = {fields: [...new Set(["item_code", "warehouse", "actual_qty", "company", "ordered_qty", ...configured_columns])]
		.map(fieldname => fieldname === "ordered_qty" ? {fieldname, label: "Ordered Qty"} : {fieldname})};
	const header_titles = new Map();
	const unsortable_headers = new Set();
	const sort_labels = new Map();
	const result_handlers = new Map();
	const calls = [];
	const messages = [];
	let settings_dialog;
	class Filter {
		constructor(filter_list, fieldname) {
			this.filter_list = filter_list;
			this.fieldname = fieldname;
			this.make_select();
		}
		make_select() {
			const fields = Object.fromEntries(meta.fields.map(field => [field.fieldname, field]));
			this.fieldselect = {
				fields_by_name: {Bin: fields},
				options: [
					{doctype: "Bin", fieldname: "ordered_qty", label: fields.ordered_qty.label},
					{doctype: "Sales Order Item", fieldname: "ordered_qty", label: "Ordered Qty"},
				],
				awesomplete: {},
				set_value(doctype, fieldname) {
					this.selected_doctype = doctype;
					this.selected_fieldname = fieldname;
					this.input_label = this.options.find(field =>
						field.doctype === doctype && field.fieldname === fieldname)?.label;
				},
			};
			this.fieldselect.set_value("Bin", this.fieldname);
		}
	}
	const frappe = {
		boot: {aki_inventory: {values}},
		listview_settings,
		utils: {escape_html: value => String(value)
			.replaceAll("&", "&amp;").replaceAll('"', "&quot;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")},
		format: value => String(value),
		get_meta: () => meta,
		model: {
			with_doctype: (_doctype, callback) => callback(),
			get_full_column_name: full_column,
		},
		meta: {get_docfield: (_doctype, fieldname) => ({
			fieldname, label: fieldname, permlevel: Number(fieldname === hidden_field),
		})},
		perm: {has_perm: (_doctype, permlevel) => permlevel === 0},
		ui: {Filter},
		async xcall(method, args, type, options) {
			calls.push({method, args, type, options});
			return this.count_result;
		},
		msgprint: options => messages.push(options),
	};
	vm.runInNewContext(source, {
		frappe, format_number: String,
		__: (value, args = []) => value.replace(/\{(\d+)\}/g, (match, index) => args[index] ?? match),
	});
	const settings = listview_settings.Bin;

	const fields_dict = {
		item_code: {
			df: {fieldtype: "Link", match_type: exact ? "=" : undefined},
			get_value: () => exact,
			$wrapper: {parent: () => ({}), remove() {}},
		},
		company: {_inventory_company_filter_installed: true},
	};
	let value;
	let input;
	const page = {
		fields_dict,
		wrapper: {find: () => ({length: 1})},
		add_field(df) {
			const control = {
				df,
				$wrapper: {prependTo() {}},
				$input: {on: (_event, handler) => {input = handler;}},
				set_input: incoming => {value = incoming;},
				get_input_value: () => value,
				get_value: () => value,
			};
			fields_dict[df.fieldname] = control;
			return control;
		},
	};
	const filter_list = {
		filters: [],
		add(filter) {
			this.filters.push({
				field: {df: {fieldname: filter[1]}},
				get_value: () => [...filter],
				remove() {this.field = null;},
			});
		},
		get_filter(field) {
			return this.filters.find(filter => filter.field?.df.fieldname === field);
		},
		update_filters() {
			this.filters = this.filters.filter(filter => filter.field);
		},
	};
	advanced.forEach(filter => filter_list.add(filter));
	const filter_area = {
		filter_list,
		set_standard_filter(filters) {return structuredClone(filters);},
		get_standard_filters() {
			const {df} = fields_dict.item_code;
			if (!value) return [company];
			const term = df.match_type === "like" && !value.includes("%") ? "%" + value + "%" : value;
			return [["Bin", "item_code", df.match_type, term], company];
		},
		get() {
			return [...filter_list.filters.filter(filter => filter.field).map(filter => filter.get_value()),
				...this.get_standard_filters()];
		},
	};
	const listview = {
		view,
		doctype: "Bin",
		page,
		filter_area,
		meta,
		settings,
		sort_selector: {
			sort_by,
			labels: {},
			wrapper: {find: selector => ({text: value => sort_labels.set(selector, value)})},
		},
		list_view_settings: {
			disable_auto_refresh: 1,
			fields: JSON.stringify(configured_columns.map(fieldname => meta.fields.find(field => field.fieldname === fieldname))),
		},
		view_user_settings: {filters: saved},
		data: [],
		count_upper_bound: 1001,
		$result: {
			css() {},
			on: (event, selector, handler) => result_handlers.set(event, {selector, handler}),
			find: selector => ({
				removeAttr(attributes) {
					if (attributes.split(" ").includes("data-sort-by")) unsortable_headers.add(selector);
					return this;
				},
				attr(name, value) {
					if (name === "title") header_titles.set(selector, value);
					return this;
				},
			}),
		},
		get_filters_for_args: () => filter_area.get(),
		get_count_str: async () => "native count",
		get_subject_element(row) {
			const attributes = {"data-doctype": "Bin"};
			const link = {
				href: `/desk/bin/${row.name}`,
				dataset: {name: row.name},
				setAttribute: (key, value) => {attributes[key] = value;},
				removeAttribute: key => {delete attributes[key];},
			};
			return {link, attributes, querySelector: () => link};
		},
		get_call_args() {
			return {
				method: "frappe.desk.reportview.get",
				args: {
					doctype: "Bin",
					filters: filter_area.get(),
					fields: [...new Set(["name", "warehouse", "actual_qty", "reserved_qty", ...configured_columns])]
						.filter(fieldname => fieldname !== hidden_field).map(fieldname => full_column(fieldname)),
				},
			};
		},
		setup_columns() {
			this.columns = configured_columns.map(fieldname => ({
				type: "Field",
				df: meta.fields.find(field => field.fieldname === fieldname),
			}));
		},
		show_list_settings() {
			frappe.model.with_doctype("Bin", () => {
				settings_dialog = {meta: frappe.get_meta("Bin"), settings: this.list_view_settings};
			});
		},
		render_header() {},
	};
	settings.onload(listview);

	return {
		settings, filter_area, fields_dict, filter_list, listview, frappe,
		header_titles, sort_labels, unsortable_headers, result_handlers, calls, messages,
		get settings_dialog() {return settings_dialog;},
		type(term) {value = term; input();},
	};
}

test("the inventory list counts its own rows and leaves the report view on native counting", async () => {
	const {listview, frappe, calls} = make_bin_list();
	frappe.count_result = 6;
	listview.data = [{name: "BIN-A"}, {name: "BIN-B"}];
	assert.equal(await listview.get_count_str(), "2 of 6");
	assert.equal(listview.total_count, 6);
	assert.equal(calls[0].method, "custom_filters.custom_filters.warehouse.get_inventory_detail_count");
	assert.deepEqual(structuredClone(calls[0].args), {
		doctype: "Bin", filters: listview.get_call_args().args.filters, limit: 1001, distinct: false,
	});
	assert.equal(calls[0].type, "GET");
	assert.equal(calls[0].options.cache, true);

	frappe.count_result = 1001;
	assert.equal(await listview.get_count_str(), "2 of 1000+");
	listview.count_upper_bound = 0;
	listview.data = [];
	frappe.count_result = 0;
	assert.equal(await listview.get_count_str(), "0 of 0");
	assert.equal(calls.at(-1).type, "POST");

	const report = make_bin_list({view: "Report"});
	assert.equal(await report.listview.get_count_str(), "native count");
	assert.deepEqual(report.calls, []);
});

test("a quantity-only inventory row opens an escaped stock preview and keeps ordinary form links", () => {
	const {listview, messages, result_handlers} = make_bin_list({hidden_field: "reserved_qty"});
	const row = {
		name: "BIN-B", inventory_read_only: true, item_code: '<Lens & "Housing">',
		company: "AKI", warehouse: "FG - AKI", inventory_stock_location: "Shelf 1",
		stock_uom: "Pcs", actual_qty: 0, reserved_qty: 63748, ordered_qty: 2, stock_value: 125000,
	};
	listview.data = [row];
	const {link, attributes} = listview.get_subject_element(row);
	assert.equal(link.href, "#");
	assert.equal(attributes["aria-haspopup"], "dialog");
	assert.equal(attributes["data-doctype"], undefined);
	const native = listview.get_subject_element({name: "BIN-A", inventory_read_only: false});
	assert.equal(native.link.href, "/desk/bin/BIN-A");
	assert.equal(native.attributes["data-doctype"], "Bin");

	const {handler} = result_handlers.get("click");
	const event = {
		target: {closest: () => link},
		currentTarget: {closest: () => ({querySelector: () => link})},
		preventDefault() {this.prevented = true;},
		stopPropagation() {this.stopped = true;},
	};
	handler({...event, target: {closest: () => ({})}});
	assert.equal(messages.length, 0);
	handler(event);
	assert.equal(event.prevented && event.stopped, true);
	assert.equal(messages[0].title, "Inventory Details");
	assert.match(messages[0].message, /&lt;Lens &amp; &quot;Housing&quot;&gt;/);
	assert.match(messages[0].message, /Shelf 1/);
	assert.match(messages[0].message, /<dd class="col-6">0<\/dd>/);
	assert.match(messages[0].message, /In-transit Qty/);
	assert.doesNotMatch(messages[0].message, /(?:63748|125000)/);
});

test("Bin starts with an item code prefix filter and keeps exact route filters", () => {
	const {settings, fields_dict, filter_area, type} = make_bin_list({exact: "1368201108-v0"});

	assert.equal(settings.hide_name_filter, true);
	assert.equal(fields_dict.item_code.df.fieldtype, "Data");
	assert.deepEqual(filter_area.get_standard_filters(), [["Bin", "item_code", "=", "1368201108-v0"], company]);

	type("136820");
	assert.deepEqual(filter_area.get_standard_filters(), [["Bin", "item_code", "like", "136820%"], company]);

	type("136820%");
	assert.deepEqual(filter_area.get_standard_filters(), [["Bin", "item_code", "like", "136820%"], company]);

	type("");
	assert.deepEqual(filter_area.get_standard_filters(), [company]);
});

test("Bin promotes its restored prefix so changing it replaces the old predicate", () => {
	const prefix = ["Bin", "item_code", "like", "136820%"];
	const saved = [legacy_id, prefix, company, warehouse];
	const {fields_dict, filter_area, type} = make_bin_list({saved, advanced: [legacy_id, prefix, warehouse]});

	assert.equal(fields_dict.item_code.get_value(), "136820");
	assert.deepEqual(filter_area.get(), [warehouse, prefix, company]);

	type("100120");
	assert.deepEqual(filter_area.get(), [warehouse, ["Bin", "item_code", "like", "100120%"], company]);

	type("");
	assert.deepEqual(filter_area.get(), [warehouse, company]);
});

test("Bin replaces the restored ID search and retains deliberate advanced filters", () => {
	const contains = ["Bin", "item_code", "like", "%v0%"];
	const {filter_area, filter_list, type} = make_bin_list({saved: [legacy_id], advanced: [legacy_id, contains]});
	assert.deepEqual(filter_area.get(), [legacy_id, contains, company]);

	type("136820");
	const prefix = ["Bin", "item_code", "like", "136820%"];
	assert.deepEqual(filter_area.get(), [contains, prefix, company]);

	filter_list.add(legacy_id);
	type("100120");
	assert.deepEqual(filter_area.get(), [contains, legacy_id, ["Bin", "item_code", "like", "100120%"], company]);
});

test("Bin decodes prefix patterns while keeping explicitly routed conditions", () => {
	const {filter_area} = make_bin_list();
	const prefix = ["Bin", "item_code", "like", "AKI\\_MODEL%"];
	assert.deepEqual(filter_area.set_standard_filter([prefix, legacy_id, warehouse]), [
		["Bin", "item_code", "like", "AKI_MODEL"], legacy_id, warehouse,
	]);
	const exact = ["Bin", "item_code", "=", "1368201108-v0"];
	const item_subset = ["Bin", "item_code", "in", ["1368201108-v0", "1001201000-v0"]];
	assert.deepEqual(filter_area.set_standard_filter([exact, item_subset, warehouse]), [exact, item_subset, warehouse]);
});

test("Bin hides the company column and retains the saved position of in-transit among additional columns", () => {
	const {listview, filter_area} = make_bin_list({
		configured_columns: ["company", "projected_qty", "ordered_qty", "planned_qty", "actual_qty"],
	});

	listview.setup_columns();
	const fields = Array.from(listview.columns, column => column.df?.fieldname).filter(Boolean);
	assert.deepEqual(fields, [
		"item_code", "warehouse", "inventory_stock_location", "actual_qty", "inventory_total_qty",
		"reserved_qty", "inventory_projected_available_qty", "stock_uom", "stock_value",
		"projected_qty", "ordered_qty", "planned_qty",
	]);
	assert.deepEqual(filter_area.get(), [company]);
});

test("warehouse users never request valuation columns from stale saved settings", () => {
	const {listview, settings} = make_bin_list({
		values: false, configured_columns: ["stock_value", "valuation_rate", "planned_qty"],
	});
	listview.setup_columns();
	const names = listview.columns.map(column => column.df?.fieldname);
	assert.ok(names.includes("actual_qty") && names.includes("planned_qty"));
	for (const field of ["stock_value", "valuation_rate"]) {
		assert.equal(names.includes(field), false);
		assert.equal(settings.add_fields.includes(field), false);
		assert.equal(listview.get_call_args().args.fields.includes(full_column(field)), false);
	}
});

test("Bin list settings exclude company from options and previously selected fields", () => {
	const fixture = make_bin_list({configured_columns: ["warehouse", "company", "ordered_qty"]});
	const {listview, frappe} = fixture;
	const original_get_meta = frappe.get_meta;
	const original_settings = listview.list_view_settings;

	listview.show_list_settings();

	assert.deepEqual(fixture.settings_dialog.meta.fields.map(field => field.fieldname), [
		"item_code", "warehouse", "actual_qty", "ordered_qty",
	]);
	assert.equal(fixture.settings_dialog.meta.fields.find(field => field.fieldname === "ordered_qty").label, "In-transit Qty");
	assert.deepEqual(JSON.parse(fixture.settings_dialog.settings.fields), [
		{fieldname: "warehouse"}, {fieldname: "ordered_qty", label: "In-transit Qty"},
	]);
	assert.equal(fixture.settings_dialog.settings.disable_auto_refresh, 1);
	assert.equal(frappe.get_meta, original_get_meta);
	assert(frappe.get_meta("Bin").fields.some(field => field.fieldname === "company"));
	assert.equal(listview.list_view_settings, original_settings);
});

test("Bin uses the in-transit label and explains the quantity while keeping the original field", () => {
	const {listview, frappe, header_titles, sort_labels} = make_bin_list({
		configured_columns: ["ordered_qty"], sort_by: "ordered_qty",
	});
	const ordered_qty = listview.columns.find(column => column.df?.fieldname === "ordered_qty").df;

	assert.equal(ordered_qty.label, "In-transit Qty");
	assert.match(header_titles.get('[data-sort-by="ordered_qty"]'), /awaiting supplier shipment/);
	assert.equal(listview.sort_selector.labels.ordered_qty, ordered_qty.label);
	assert.equal(sort_labels.get('.option[data-value="ordered_qty"]'), ordered_qty.label);
	assert.equal(sort_labels.get(".dropdown-text"), ordered_qty.label);
	assert.equal(frappe.get_meta("Bin").fields.find(field => field.fieldname === "ordered_qty").label, "Ordered Qty");
});

test("Bin totals actual and in-transit quantities even when the in-transit column is hidden", () => {
	const {listview, settings, header_titles, unsortable_headers} = make_bin_list({
		configured_columns: ["actual_qty"],
	});
	const total_stock = listview.columns.find(column => column.df?.fieldname === "inventory_total_qty").df;
	const format_total = listview.settings.formatters.inventory_total_qty;
	const selector = '[data-sort-by="inventory_total_qty"]';

	assert.equal(total_stock.label, "Total Stock Qty");
	assert.equal(listview.columns.some(column => column.df?.fieldname === "ordered_qty"), false);
	assert(!settings.add_fields.includes("ordered_qty"));
	assert(listview.get_call_args().args.fields.includes(full_column("ordered_qty")));
	assert.equal(format_total("", total_stock, {actual_qty: 60, ordered_qty: 40}), "100");
	assert.equal(format_total("", total_stock, {actual_qty: -2, ordered_qty: "3.5"}), "1.5");
	assert.equal(format_total("", total_stock, {actual_qty: 12, ordered_qty: null}), "12");
	assert.match(format_total("", total_stock, {actual_qty: 60}), /—/);
	assert.match(format_total("", total_stock, {actual_qty: "XXXXXXXX", ordered_qty: 40}), /—/);
	assert.equal(header_titles.get(selector), "Actual stock plus the quantity in transit.");
	assert(unsortable_headers.has(selector));
});

test("Bin shows projected availability after sales reservations, including a shortage", () => {
	const {listview, header_titles, unsortable_headers} = make_bin_list();
	const fieldname = "inventory_projected_available_qty";
	const projected = listview.columns.find(column => column.df?.fieldname === fieldname).df;
	const format_projected = listview.settings.formatters[fieldname];
	const selector = `[data-sort-by="${fieldname}"]`;
	const row = {actual_qty: 60, ordered_qty: "40", reserved_qty: 70, projected_qty: 135};

	assert.equal(projected.label, "Projected Available Qty");
	assert(listview.get_call_args().args.fields.includes(full_column("ordered_qty")));
	assert(listview.get_call_args().args.fields.includes(full_column("reserved_qty")));
	assert.equal(format_projected("", projected, row), "30");
	assert.equal(format_projected("", projected, {...row, reserved_qty: 100}), "0");
	assert.equal(format_projected("", projected, {...row, reserved_qty: "100.25"}), "-0.25");
	assert.equal(format_projected("", projected, {...row, reserved_qty: null}), "100");
	assert.match(format_projected("", projected, {...row, reserved_qty: undefined}), /—/);
	assert.match(format_projected("", projected, {...row, reserved_qty: "XXXXXXXX"}), /—/);
	assert.equal(header_titles.get(selector), "Actual stock plus the quantity in transit minus the sales reserved quantity.");
	assert(unsortable_headers.has(selector));
});

test("Bin keeps the configured decimal precision for fractional inventory totals", () => {
	const {listview, frappe} = make_bin_list();
	const formatted = [];
	frappe.format = (value, _df, options) => {
		formatted.push([value, Boolean(options?.always_show_decimals)]);
		return String(value);
	};
	const {inventory_total_qty, inventory_projected_available_qty} = listview.settings.formatters;
	const row = {actual_qty: 0, ordered_qty: 1e-7, reserved_qty: 2e-7};

	inventory_total_qty("", {}, row);
	inventory_projected_available_qty("", {}, row);
	inventory_projected_available_qty("", {}, {actual_qty: 100, ordered_qty: 20, reserved_qty: 50});

	assert.deepEqual(formatted, [[1e-7, true], [-1e-7, true], [70, false]]);
});

test("Bin only requests the in-transit operand for permitted inventory rows", () => {
	const transit = full_column("ordered_qty");
	const projected = "inventory_projected_available_qty";
	const report = make_bin_list({view: "Report"});
	assert(!report.settings.add_fields.includes("ordered_qty"));
	assert(!report.listview.get_call_args().args.fields.includes(transit));
	assert(!report.listview.settings.formatters?.[projected]);

	for (const hidden_field of ["actual_qty", "ordered_qty"]) {
		const denied = make_bin_list({hidden_field}).listview;
		assert(!denied.get_call_args().args.fields.includes(transit));
		assert(!denied.columns.some(column => column.df?.fieldname === "inventory_total_qty"));
		assert(!denied.columns.some(column => column.df?.fieldname === projected));
	}

	const without_sales_reserved = make_bin_list({hidden_field: "reserved_qty"}).listview;
	assert(without_sales_reserved.columns.some(column => column.df?.fieldname === "inventory_total_qty"));
	assert(!without_sales_reserved.columns.some(column => column.df?.fieldname === projected));

	const {listview} = make_bin_list({configured_columns: ["ordered_qty"]});
	assert.equal(listview.get_call_args().args.fields.filter(field => field === transit).length, 1);
});

test("Bin relabels an advanced filter on creation and reopening within Inventory Details", () => {
	const {listview, frappe} = make_bin_list();
	const filter = new frappe.ui.Filter(listview, "ordered_qty");
	const option_label = instance => instance.fieldselect.options[0].label;

	assert.equal(option_label(filter), "In-transit Qty");
	assert.equal(filter.fieldselect.input_label, "In-transit Qty");
	assert.equal(filter.fieldselect.fields_by_name.Bin.ordered_qty.label, "In-transit Qty");
	assert.equal(filter.fieldselect.awesomplete.list, filter.fieldselect.options);
	assert.equal(filter.fieldselect.options[1].label, "Ordered Qty");

	filter.make_select();
	assert.equal(filter.fieldselect.input_label, "In-transit Qty");
	assert.equal(option_label(new frappe.ui.Filter({doctype: "Bin", view: "Report"}, "ordered_qty")), "Ordered Qty");
	assert.equal(frappe.get_meta("Bin").fields.find(field => field.fieldname === "ordered_qty").label, "Ordered Qty");
});

test("Bin displays location beneath its actual warehouse and keeps the stored location filter", () => {
	const {listview} = make_bin_list();
	const {warehouse, inventory_stock_location} = listview.settings.formatters;
	const row = {
		warehouse: "AC-01-07 - AKI",
		inventory_warehouse_group: "成品仓 - AKI",
		inventory_warehouse_label: "成品仓库",
		inventory_stock_location: "AC-01-07",
	};

	assert.equal(warehouse(row.warehouse, {}, row), '<span class="ellipsis" title="成品仓库">成品仓库</span>');
	assert.match(inventory_stock_location("AC-01-07", {}, row), /data-filter="warehouse,=,AC-01-07 - AKI">AC-01-07/);
	assert.match(warehouse("成品 - AKI", {}, {}), /data-filter="warehouse,=,成品 - AKI"/);
	assert.match(
		warehouse("成品 - AKI", {}, {inventory_warehouse_label: "成品仓库"}),
		/data-filter="warehouse,=,成品 - AKI">成品仓库<\/a>/
	);
	assert.match(inventory_stock_location(null, {}, {}), /—/);
	assert.deepEqual(structuredClone(listview.get_call_args()), {
		method: "custom_filters.custom_filters.warehouse.get_inventory_detail_rows",
		args: {
			doctype: "Bin",
			filters: [company],
			fields: ["name", "warehouse", "actual_qty", "reserved_qty", "ordered_qty"].map(fieldname => full_column(fieldname)),
		},
	});
});

test("Bin distinguishes warehouses with the same business name until a company is selected", () => {
	const {listview, filter_area} = make_bin_list();
	const {warehouse} = listview.settings.formatters;
	const standard_filters = filter_area.get_standard_filters;
	filter_area.get_standard_filters = () => [];
	listview.render_header();

	const row = {
		warehouse: "A01 - AKI",
		inventory_warehouse_group: "成品 - AKI",
		inventory_warehouse_label: "成品仓库",
		inventory_stock_location: "A01",
	};
	assert.match(warehouse(row.warehouse, {}, row), />成品仓库 · 成品 - AKI<\/span>/);
	assert.match(warehouse("A01 - TEST", {}, {...row, inventory_warehouse_group: "成品仓库 - TEST"}),
		/>成品仓库 - TEST<\/span>/);
	assert.match(
		warehouse("成品 - TEST", {}, {inventory_warehouse_label: "成品仓库"}),
		/data-filter="warehouse,=,成品 - TEST">成品仓库 · 成品 - TEST<\/a>/
	);

	filter_area.get_standard_filters = standard_filters;
	listview.render_header();
	assert.match(warehouse(row.warehouse, {}, row), />成品仓库<\/span>/);
});

test("Bin leaves an inaccessible warehouse blank and still shows its authorized location", () => {
	const {listview} = make_bin_list();
	const {warehouse, inventory_stock_location} = listview.settings.formatters;
	const row = {
		warehouse: "AC-01-07 - AKI",
		inventory_warehouse_group: null,
		inventory_stock_location: "AC-01-07",
	};

	assert.equal(warehouse(row.warehouse, {}, row), '<span class="text-muted">—</span>');
	assert.match(inventory_stock_location(row.inventory_stock_location, {}, row), />AC-01-07<\/a>/);
});
