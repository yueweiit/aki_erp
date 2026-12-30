const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const { test } = require("node:test");
const vm = require("node:vm");

const script = readFileSync(require.resolve("../purchase_order_print.js"), "utf8");

function form({ format = "AKI Purchase Order", protection = false } = {}) {
	let handlers;
	const posts = [], nativeCalls = [], messages = [], buttons = {};
	const frm = {
		doc: { name: "PO-001", __onload: { aki_purchase_order_output: { xlsx: true } } },
		meta: { default_print_format: format }, fields_dict: {},
		is_new: () => false, is_dirty: () => false,
		print_doc() { nativeCalls.push(this.doc.name); },
		add_custom_button(label, action) { buttons[label] = action; },
	};
	vm.runInNewContext(script, {
		__: String,
		frappe: {
			ui: { form: { on(_doctype, events) { handlers = events; } } },
			boot: { aki_amount_protection: { enabled: protection } },
			toast: message => messages.push(message),
		},
		open_url_post: (url, { name, kind, inline }, newWindow) => posts.push([url, name, kind, inline, newWindow]),
	});
	handlers.setup?.(frm);
	handlers.refresh(frm);
	return { frm, buttons, nativeCalls, posts, messages };
}

const endpoint = "/api/method/client_akivision.utils.purchase_order_print.download";
const preview = [endpoint, "PO-001", "pdf", 1, true];

test("the default AKI format uses the controlled preview from native and custom print actions", () => {
	const { frm, buttons, nativeCalls, posts, messages } = form();
	frm.is_dirty = () => true;
	frm.print_doc();
	buttons["Print Purchase Order"]();
	buttons["Download PDF"]();
	buttons["Export Excel"]();
	assert.deepEqual(posts, [preview, preview, [endpoint, "PO-001", "pdf", 0, false], [endpoint, "PO-001", "xlsx", 0, false]]);
	assert.deepEqual(nativeCalls, []);
	assert.equal(messages.length, 2);
});

test("the form keeps the native print action for another default format or missing output permission", () => {
	const other = form({ format: "Supplier Format" });
	other.frm.print_doc();
	other.buttons["Print Purchase Order"]();
	assert.deepEqual(other.nativeCalls, ["PO-001"]);
	assert.deepEqual(other.posts, [preview]);

	const { frm, nativeCalls, posts } = form();
	frm.doc = { name: "PO-002", __onload: {} };
	frm.print_doc();
	assert.deepEqual(nativeCalls, ["PO-002"]);
	assert.deepEqual(posts, []);
});

test("temporary amount protection uses the same preview for an order with a server output grant", () => {
	const { frm, buttons, posts } = form({ protection: true });
	frm.print_doc();
	buttons["Print Purchase Order"]();
	assert.deepEqual(posts, [preview, preview]);
});
