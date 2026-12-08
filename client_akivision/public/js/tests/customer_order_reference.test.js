const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

function picker(xcall) {
	const frappe = {xcall};
	vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../customer_order_reference.js"), "utf8"), {
		frappe, $: () => ({find: () => ({each() {}})}),
	});
	return frappe.aki_customer_order;
}

function purchase(count) {
	return {
		doctype: "Purchase Order", is_new: () => true, has_perm: () => true, wrapper: {},
		doc: {company: "A", items: Array.from({length: count}, (_, i) => ({
			name: "row-" + i, item_code: "FG", sales_order: "SO-" + i, __islocal: 1,
		}))},
	};
}

function labels(sources) {
	return {numbers: Object.fromEntries(sources.map(r => [r.sales_order, "PO-" + r.name])), readable: []};
}

for (const failAt of [0, 1]) {
	test("mapped purchase rows retry a failed batch " + (failAt + 1) + " and every unstarted batch", async () => {
		const calls = [];
		let fail = true;
		const frm = purchase(205);
		const api = picker(async (_method, {sources}) => {
			calls.push(sources[0].name);
			if (fail && calls.length === failAt + 1) {
				fail = false;
				throw new Error("request interrupted");
			}
			return labels(sources);
		});
		await api.loadMapped(frm);
		await api.loadMapped(frm);
		await api.loadMapped(frm);
		assert.deepEqual(calls, failAt ? ["row-0", "row-100", "row-100", "row-200"] : ["row-0", "row-0", "row-100", "row-200"]);
		assert.equal(Object.keys(frm.doc.__onload.aki_customer_order_numbers).length, 205);
		assert.equal(frm.doc.__onload.aki_customer_order_numbers["SO-204"], "PO-row-204");
	});
}

test("stale mapped response cannot fill a different company and the original company can retry", async () => {
	let delivered;
	const calls = [];
	const frm = purchase(2);
	const api = picker((_method, {company, sources}) => {
		calls.push(company);
		if (calls.length === 1) return new Promise(resolve => { delivered = () => resolve(labels(sources)); });
		return Promise.resolve(labels(sources));
	});
	const pending = api.loadMapped(frm);
	await api.loadMapped(frm);
	frm.doc.company = "B";
	delivered();
	await pending;
	assert.equal(frm.doc.__onload, undefined);
	frm.doc.company = "A";
	await api.loadMapped(frm);
	assert.deepEqual(calls, ["A","A"]);
	assert.equal(frm.doc.__onload.aki_customer_order_numbers["SO-1"], "PO-row-1");
});

test("work order duplicate preserves origin and callbacks while a merged plan loses its orphan line", () => {
	const api = picker();
	const frm = {doc: {name: "WO"}, copy_doc(callback, amend) {
		assert.equal(this, frm);
		const copy = {sales_order_item: "line", sales_order: amend ? "SO" : null};
		callback(copy);
		return copy;
	}};
	api.enableCopy(frm);
	const wrapper = frm.copy_doc;
	api.enableCopy(frm);
	assert.equal(frm.copy_doc, wrapper);
	let called = 0;
	const copy = frm.copy_doc(() => { called++; });
	assert.equal(called, 1);
	assert.equal(copy.__aki_copy_source, "WO");
	assert.equal(copy.sales_order_item, null);
	const amend = frm.copy_doc(doc => { doc.amended_from = frm.doc.name; }, true);
	assert.equal(amend.__aki_copy_source, undefined);
	assert.equal(amend.sales_order_item, "line");
	assert.equal(amend.amended_from, "WO");
});
