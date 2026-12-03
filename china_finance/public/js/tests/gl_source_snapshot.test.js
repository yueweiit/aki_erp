const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
for (const [label, policy, expected] of [
 ['operational role', {enabled: true, can_view_costs: false}, 0],
 ['financial role', {enabled: true, can_view_costs: true}, 1],
 ['site without AKI policy', undefined, 1],
]) test(label + ' respects snapshot request permissions', () => {
 const handlers = {}, calls = [];
 vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../gl_source_snapshot.js'), 'utf8'), {
  frappe: {boot: {aki_permission_policy: policy}, ui: {form: {on: (dt, handler) => handlers[dt] = handler}}, call: args => calls.push(args)},
 });
 const frm = {doc: {docstatus: 1, name: 'SE'}, doctype: 'Stock Entry', fields_dict: {}, is_new: () => false,
  dashboard: {stats_area_row: {find: () => ({remove() {}})}}};
 handlers['Stock Entry'].refresh(frm);
 assert.equal(calls.length, expected);
 assert.ok(frm.ignore_doctypes_on_cancel_all.includes('China Accounting Voucher'));
});
