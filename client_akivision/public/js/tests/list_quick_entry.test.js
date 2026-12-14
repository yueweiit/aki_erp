const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../list_quick_entry.js"), "utf8");
const expanded_class = "aki-expanded-list-entry";

function setup(enabled = true, viewport) {
	class Dialog {
		constructor() {
			this.classes = new Set();
			this.properties = new Map();
			this.events = new Map();
			this.$wrapper = {
				0: {style: {
					setProperty: (key, value) => this.properties.set(key, value),
					removeProperty: (key) => this.properties.delete(key),
				}},
				addClass: (name) => this.classes.add(name),
				hasClass: (name) => this.classes.has(name),
				on: (event, callback) => {
					this.events.set(event, callback);
					return this.$wrapper;
				},
			};
		}
	}
	class QuickEntryForm extends Dialog {}
	class ListView {
		constructor(doctype = "Customer", view_name = "List") {
			this.doctype = doctype;
			this.view_name = view_name;
			this.can_create = true;
			this.$no_result = {
				find: (selector) => {
					assert.equal(selector, ".btn-new-doc");
					return {remove: () => { this.empty_create_removed = true; }};
				},
			};
		}

		setup_new_doc_event() {
			this.empty_create_bound = true;
		}

		make_new_doc(options, init_callback) {
			if (this.fail) throw new Error("List creation failed");
			return frappe.new_doc(this.doctype, options, init_callback);
		}
	}
	const native_new_doc = async function (doctype, options, init_callback) {
		await Promise.resolve();
		const entry = doctype === "User" ? {doctype} : new QuickEntryForm();
		if (entry instanceof QuickEntryForm) entry.is_visible = true;
		entry.defaults = options;
		init_callback?.call(entry, entry);
		return entry;
	};
	const routes = [];
	const frappe = {
		provide() {},
		boot: {aki_expand_list_quick_entry: enabled},
		ui: {form: {QuickEntryForm}},
		views: {ListView},
		new_doc: native_new_doc,
		model: {
			async with_doctype() {},
			get_new_doc(doctype, parent, parentfield, with_mandatory_children) {
				assert.ok(with_mandatory_children);
				const doc = {doctype, name: "new-item-test", ...frappe.route_options};
				frappe.route_options = null;
				return doc;
			},
		},
		async set_route(...route) {
			routes.push(route);
		},
	};
	const layout = {};
	const context = vm.createContext({
		frappe,
		client_akivision: {list_quick_entry: layout},
		window: {visualViewport: viewport},
	});
	vm.runInContext(script, context);
	return {frappe, ListView, Dialog, layout, native_new_doc, context, routes};
}

test("only list-created dialogs expand when native initialization is asynchronous", async () => {
	const {frappe, ListView, native_new_doc} = setup();
	const defaults = {customer_type: "Company"};
	const from_list = new ListView().make_new_doc(defaults);
	assert.equal(frappe.new_doc, native_new_doc);
	const from_other_list = new ListView("Supplier").make_new_doc();
	const direct = frappe.new_doc("Customer");
	const [customer, supplier, non_list_dialog] = await Promise.all([from_list, from_other_list, direct]);
	assert.ok(customer.classes.has(expanded_class));
	assert.ok(supplier.classes.has(expanded_class));
	assert.equal(customer.defaults, defaults);
	assert.equal(non_list_dialog.classes.size, 0);
});

test("full forms still run the caller callback with the original document", async () => {
	const {frappe, ListView, native_new_doc} = setup();
	let received;
	const doc = await new ListView("User").make_new_doc({}, function (value) {
		received = value;
		assert.equal(this, value);
	});
	assert.equal(doc, received);
	assert.equal(doc.doctype, "User");
	assert.equal(frappe.new_doc, native_new_doc);
});

test("the site preference controls both standard lists and the product dialog", async () => {
	const {frappe, ListView, Dialog, layout} = setup(false);
	assert.equal((await new ListView().make_new_doc()).classes.size, 0);
	const product = new Dialog();
	layout.expand_dialog(product);
	assert.equal(product.classes.size, 0);

	frappe.boot.aki_expand_list_quick_entry = true;
	layout.expand_dialog(product);
	assert.ok(product.classes.has(expanded_class));
	assert.equal((await new ListView("Customer", "Kanban").make_new_doc()).classes.size, 0);
});

test("the Item list opens a full form with list defaults under either dialog preference", async () => {
	for (const enabled of [true, false]) {
		const {frappe, ListView, native_new_doc, routes} = setup(enabled);
		let received;
		const pending = new ListView("Item").make_new_doc({item_group: "Materials"}, (doc) => {
			received = doc;
		});
		assert.equal(frappe.new_doc, native_new_doc);
		const link_dialog = await frappe.new_doc("Item");
		assert.equal(link_dialog.classes.size, 0);

		const doc = await pending;
		assert.deepEqual(doc, {doctype: "Item", name: "new-item-test", item_group: "Materials"});
		assert.equal(received, doc);
		assert.deepEqual(routes, [["Form", "Item", doc.name]]);
		assert.equal(frappe.route_options, null);
	}
});

test("full Item creation respects permission and read-only mode and excludes the product list", async () => {
	const {frappe, ListView, routes} = setup();
	const item_list = new ListView("Item");
	item_list.can_create = false;
	assert.equal(item_list.make_new_doc(), undefined);
	item_list.can_create = true;
	frappe.boot.read_only = true;
	assert.equal(item_list.make_new_doc(), undefined);

	frappe.boot.read_only = false;
	const product_list = new ListView("Item");
	product_list._sales_product_view = true;
	const dialog = await product_list.make_new_doc();
	assert.ok(dialog.classes.has(expanded_class));
	assert.deepEqual(routes, []);
});

test("the empty Item list only binds its create action when the site is writable", () => {
	const {frappe, ListView} = setup();
	const writable = new ListView("Item");
	writable.setup_new_doc_event();
	assert.ok(writable.empty_create_bound);
	assert.ok(!writable.empty_create_removed);

	frappe.boot.read_only = true;
	for (const product_view of [false, true]) {
		const readonly = new ListView("Item");
		readonly._sales_product_view = product_view;
		readonly.setup_new_doc_event();
		assert.ok(readonly.empty_create_removed);
		assert.ok(!readonly.empty_create_bound);
	}

	const other_list = new ListView("Customer");
	other_list.setup_new_doc_event();
	assert.ok(other_list.empty_create_bound);
	assert.ok(!other_list.empty_create_removed);
});

test("expanded dialogs follow the visible viewport only while open", async () => {
	const viewport = Object.assign(new EventTarget(), {height: 740, offsetTop: 0});
	const {ListView, Dialog, layout} = setup(true, viewport);
	const height = "--aki-list-entry-viewport-height";
	const top = "--aki-list-entry-viewport-top";
	const entry = await new ListView().make_new_doc();
	assert.equal(entry.properties.get(height), "740px");

	viewport.height = 460;
	viewport.dispatchEvent(new Event("resize"));
	assert.equal(entry.properties.get(height), "460px");
	viewport.offsetTop = 32;
	viewport.dispatchEvent(new Event("scroll"));
	assert.equal(entry.properties.get(top), "32px");

	entry.events.get("hidden.bs.modal")();
	viewport.dispatchEvent(new Event("resize"));
	assert.equal(entry.properties.size, 0);

	const product = new Dialog();
	layout.expand_dialog(product);
	assert.equal(product.properties.size, 0);
	product.events.get("show.bs.modal")();
	assert.equal(product.properties.get(height), "460px");
	product.events.get("hidden.bs.modal")();
	assert.equal(product.properties.size, 0);
});

test("list errors restore native creation and loading the asset again keeps one wrapper", () => {
	const {frappe, ListView, native_new_doc, context} = setup();
	const method = ListView.prototype.make_new_doc;
	vm.runInContext(script, context);
	assert.equal(ListView.prototype.make_new_doc, method);
	const list = new ListView();
	list.fail = true;
	assert.throws(() => list.make_new_doc(), /List creation failed/);
	assert.equal(frappe.new_doc, native_new_doc);
});
