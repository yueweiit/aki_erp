const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const test = require('node:test');

function setup({mode = '自制', bom = 'BOM-B', fail = false, purchase = 1, plan = null,
    quantities = {}, refreshedPlan, defaultSource} = {}) {
    let dialog, html = '', calls = [], messages = [];
    const handlers = {};
    const checked = {};
    const row = {item_code: 'B', warehouse: 'W', item_name: '半成品', allocatable_qty: 3,
        required_qty: 3, available_qty: 0, shortage_qty: 3, pending_qty: 0, links: [],
        supply_mode: mode, bom_no: bom, is_purchase_item: purchase, plan, ...quantities};
    const setting = {item_code: 'B', warehouse: 'W', supply_mode: mode, default_source: defaultSource,
        default_create_work_order: mode === '自制' && !!bom,
        default_block_reason: mode === '自制' && !bom ? 'missing_manufacturing_bom' : ''};
    const context = {
        window: {}, __: (s, args = []) => s.replace(/\{(\d+)\}/g, (_, i) => args[i]),
        frappe: {
            utils: {escape_html: s => String(s), get_form_link: (dt, name) => name},
            msgprint: message => messages.push(message),
            ui: {form: {on(dt, handler) {handlers[dt] = handler;}}, Dialog: function(options) {
                dialog = this;
                this.options = options;
                this.$body = {html() {}};
                this.$wrapper = {find: selector => ({prop: () => !!checked[selector], val: () => checked[selector]})};
                this.fields_dict = {details: {$wrapper: {html: value => {html = value;}}}};
                this.show = this.hide = this.disable_primary_action = this.enable_primary_action = () => {};
            }},
            xcall: async (method, args) => {
                calls.push({method, args});
                if (method.endsWith('get_shortage_details')) return {work_order: 'WO-17', rows: [row], direct_component_supply: true};
                if (method.endsWith('get_direct_component_shortage_defaults')) {
                    if (fail) throw new Error('offline');
                    return {rows: [setting]};
                }
                if (refreshedPlan && JSON.parse(args.decisions)[0].plan_only) {
                    return {created: [], rows: [{...row, plan: refreshedPlan}]};
                }
                return {created: []};
            }
        }
    };
    vm.runInNewContext(fs.readFileSync(require.resolve('../layered_shortage_dialog.js'), 'utf8'), context);
    return {context, checked, calls, messages, handlers, get dialog() {return dialog;}, get html() {return html;},
        open: () => context.window.akivision_layered_shortage({doc: {}}, null)};
}

test('self-made defaults checked and displays Item supply mode', async () => {
    const h = setup();
    await h.open();
    assert.match(h.html, /data-create-work-order="0" checked/);
    assert.match(h.html, /自制/);
});

test('dialog switch waits for backdrop cleanup without deleting the wrapper', async () => {
    const h = setup();
    let hidden, closed = false;
    const dialog = {
        $wrapper: {length: 1, data: () => ({_isShown: true, _isTransitioning: false}),
            is: () => true, one: (event, callback) => {
                assert.equal(event, 'hidden.bs.modal');
                hidden = callback;
            }},
        hide() { closed = true; },
    };
    let completed = false;
    const pending = h.context.hide_shortage_dialog(dialog).then(() => { completed = true; });
    await Promise.resolve();
    assert.equal(closed, true);
    assert.equal(completed, false);
    hidden();
    await pending;
    assert.equal(completed, true);
});

test('closing during opening animation waits until Bootstrap accepts hide', async () => {
    const h = setup();
    const events = {};
    const modal = {_isShown: true, _isTransitioning: true};
    let closed = false;
    const dialog = {
        $wrapper: {length: 1, data: () => modal, is: () => true,
            one: (event, callback) => { events[event] = callback; }},
        hide() { closed = true; },
    };
    const pending = h.context.hide_shortage_dialog(dialog);
    assert.equal(closed, false);
    modal._isTransitioning = false;
    events['shown.bs.modal']();
    await Promise.resolve();
    assert.equal(closed, true);
    events['hidden.bs.modal']();
    await pending;
});

test('external supply defaults unchecked even with BOM', async () => {
    const h = setup({mode: '外购'});
    await h.open();
    assert.doesNotMatch(h.html, /data-create-work-order="0" checked/);
    await h.dialog.options.primary_action();
    assert.equal(JSON.parse(h.calls.at(-1).args.decisions)[0].create_work_order, false);
});

test('missing manufacturing BOM requires deliberate purchase confirmation', async () => {
    const h = setup({bom: null});
    await h.open();
    assert.match(h.html, /本次改为采购/);
    await h.dialog.options.primary_action();
    assert.equal(h.calls.length, 2);
    h.checked['[data-confirm-purchase="0"]'] = true;
    await h.dialog.options.primary_action();
    assert.equal(h.calls.length, 3);
    assert.equal(JSON.parse(h.calls.at(-1).args.decisions)[0].create_work_order, false);
});

test('default lookup failure cannot silently submit a purchase', async () => {
    const h = setup({fail: true});
    await h.open();
    assert.equal(h.dialog, undefined);
    assert.equal(h.calls.length, 2);
    assert.equal(h.messages[0].title, '缺料默认设置加载失败');
    assert.equal(typeof h.messages[0].primary_action.action, 'function');
});

test('non-purchase Item still blocks purchasing', async () => {
    const h = setup({mode: '外购', purchase: 0});
    await h.open();
    await h.dialog.options.primary_action();
    assert.equal(h.calls.length, 2);
    assert.match(h.messages[0], /不允许采购/);
});


test('submitted production receipts do not query work-order editing controls', async () => {
    const h = setup();
    await h.handlers['Stock Entry'].refresh({doc: {work_order: 'WO', purpose: 'Manufacture', docstatus: 1}});
    assert.deepEqual(h.calls, []);
});

test('a production operator can start a draft without reading company settings', async () => {
    const h = setup();
    h.context.frappe.model = {can_read: () => false};
    await h.handlers['Work Order'].onload({is_new: () => true, doc: {company: 'QA'}});
    assert.deepEqual(h.calls, []);
});

test('managed shortages require explicit eligible choices and include their revision', async () => {
    const h = setup({plan: {routes: ['Purchase'], revision: 'v2', status: 'Review', reason: 'Check source',
        work_shortage_qty: 3, expected_qty: 3}});
    await h.open();
    assert.match(h.html, /data-plan-route="0"/);
    assert.doesNotMatch(h.html, /data-create-work-order|value="Manufacture"/);
    await h.dialog.options.primary_action();
    assert.equal(h.calls.length, 2);
    h.checked['[data-plan-route="0"]'] = 'Purchase';
    await h.dialog.options.primary_action();
    assert.deepEqual(JSON.parse(h.calls.at(-1).args.decisions), [
        {item_code: 'B', warehouse: 'W', revision: 'v2', create_work_order: false},
    ]);
});

test('a partial issue previews the whole work order before choosing a supply method', async () => {
    const h = setup({plan: {routes: ['Purchase'], revision: 'v1', status: 'Choose Source',
        work_shortage_qty: 20, expected_qty: 20},
        quantities: {required_qty: 4, shortage_qty: 4, allocatable_qty: 4}});
    await h.open();
    assert.match(h.html, /Issue batch shortage.*Remaining work order shortage.*Arranged supply.*Expected replenishment quantity/);
    assert.match(h.html, /<td>4<\/td>\s*<td>20<\/td>\s*<td>0<br><\/td>\s*<td><strong>20<\/strong>/);
    assert.match(h.html, /whole work order/);
});

test('the remaining work order gap can be confirmed even if supply covers this issue batch', async () => {
    const h = setup({plan: {routes: ['Purchase'], revision: 'v3', status: 'Choose Source',
        work_shortage_qty: 20, expected_qty: 15}, quantities: {allocatable_qty: 0, pending_qty: 5}});
    await h.open();
    assert.match(h.html, /<strong>15<\/strong>/);
    h.checked['[data-plan-route="0"]'] = 'Purchase';
    await h.dialog.options.primary_action();
    assert.equal(JSON.parse(h.calls.at(-1).args.decisions)[0].revision, 'v3');
});

test('a resumed plan or cancelled supply refreshes before a separate explicit choice', async () => {
    const h = setup({mode: '外购', plan: {routes: [], status: 'Open', refresh_required: true},
        quantities: {allocatable_qty: 0},
        refreshedPlan: {routes: ['Purchase', 'Manufacture'], status: 'Choose Source', revision: 'fresh',
            work_shortage_qty: 6, expected_qty: 6}});
    await h.open();
    assert.equal(h.dialog.options.primary_action_label, 'Recalculate supply plan');
    assert.match(h.html, /Awaiting recalculation/);
    assert.doesNotMatch(h.html, /data-create-work-order|data-plan-route/);
    await h.dialog.options.primary_action();
    const sent = () => h.calls.filter(call => call.args.decisions).map(call => JSON.parse(call.args.decisions)[0]);
    assert.deepEqual(sent(), [{item_code: 'B', warehouse: 'W', plan_only: true}]);
    assert.match(h.html, /WO-17/);
    assert.match(h.html, /data-plan-route="0".*value="Purchase".*value="Manufacture"/);
    await h.dialog.options.primary_action();
    assert.equal(sent().length, 1);
    h.checked['[data-plan-route="0"]'] = 'Manufacture';
    await h.dialog.options.primary_action();
    assert.deepEqual(sent()[1], {item_code: 'B', warehouse: 'W', revision: 'fresh', create_work_order: true});
});

test('mismatched managed defaults cannot authorize a standalone purchase', async () => {
    const h = setup({mode: '外购', defaultSource: 'sales_plan'});
    await h.open();
    assert.equal(h.dialog, undefined);
    assert.equal(h.calls.length, 2);
});

test('managed review without a choice only refreshes, never defaults to purchasing', async () => {
    const h = setup({plan: {routes: [], status: 'Review', reason: 'Missing BOM'}});
    await h.open();
    assert.match(h.html, /Missing BOM/);
    await h.dialog.options.primary_action();
    assert.deepEqual(JSON.parse(h.calls.at(-1).args.decisions), [
        {item_code: 'B', warehouse: 'W', plan_only: true},
    ]);
});

test('result identifies actual drafts, previous orders and unresolved shortages', () => {
    const h = setup();
    const html = h.context.direct_shortage_result({
        created: [{doctype: 'Material Request', name: 'MR-1', item_code: 'B'}],
        existing: [{doctype: 'Purchase Order', name: 'PO-2', item_code: 'C'}],
        unresolved: [{item_code: 'D', warehouse: 'Stores', qty: 17, reason: 'Missing BOM'}],
        rows: [{item_code: 'D', warehouse: 'Stores', allocatable_qty: 17}],
    });
    assert.match(html, /New drafts.*Purchase requisition MR-1/);
    assert.match(html, /Existing supply documents.*Purchase Order PO-2/);
    assert.match(html, /Unplanned Shortage.*D.*17.*Missing BOM/);
    assert.equal(html.match(/Unplanned Shortage/g).length, 1);
    assert.doesNotMatch(html, /缺口已满足/);
    assert.match(h.context.direct_shortage_result({created: [], rows: [
        {item_code: 'D', warehouse: 'Stores', allocatable_qty: 5},
    ]}), /Unplanned Shortage.*5/);
});
