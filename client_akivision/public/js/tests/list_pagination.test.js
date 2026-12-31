const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const test = require("node:test");

const source = fs.readFileSync(require.resolve("../list_pagination.js"), "utf8");
const bom_source = fs.readFileSync(require.resolve("../bom_list.js"), "utf8");
const sales_products_source = fs.readFileSync(
	require.resolve("../../../client_akivision/page/sales_products/sales_products.js"), "utf8"
);

// The DOM layout is exercised in Desk. This small stand-in lets the data and
// selection tests control the order in which native list/count promises resolve.
function element(target) {
	const nodes = new Map();
	const el = {
		0: { contains: () => false, isConnected: true },
		find(selector) {
			if (!nodes.has(selector)) nodes.set(selector, element());
			return nodes.get(selector);
		},
		closest(selector) {
			return this.find(selector);
		},
		text(value) {
			if (value === undefined) return this.content;
			this.content = value;
			return this;
		},
		val(value) {
			if (value === undefined) return this.value;
			this.value = value;
			return this;
		},
		prop(name, value) {
			this[name] = value;
			return this;
		},
		hasClass() {
			return false;
		},
		parent() {
			return this;
		},
	};
	for (const method of [
		"on",
		"attr",
		"append",
		"appendTo",
		"prepend",
		"show",
		"hide",
		"remove",
		"empty",
		"addClass",
		"removeClass",
		"scrollTop",
	]) {
		el[method] = () => {
			el.last_method = method;
			return el;
		};
	}
	if (target?.dataset?.pageRoute) {
		el.on = (event, callback) => {
			(target.events ||= new Map()).set(event, callback);
			return el;
		};
	}
	return el;
}

function deferred() {
	let resolve, reject;
	const promise = new Promise((done, fail) => {
		resolve = done;
		reject = fail;
	});
	return { promise, resolve, reject };
}

function setup({
	total = 235,
	size = 20,
	saved,
	disable_count = false,
	doctype = "Item",
	kind = "List",
	route,
	virtual = false,
} = {}) {
	const state = {
		total,
		calls: [],
		counts: [],
		selection: [],
		route: route ?? "List/" + doctype + "/" + kind,
	};
	const history = {
		state: null,
		replaceState(value) {
			this.state = value;
		},
	};
	class ListView {
		constructor() {
			this.doctype = doctype;
			this.view_name = kind;
			this.parent = { dataset: { pageRoute: state.route } };
			this.meta = { is_virtual: virtual };
			this.page_name = state.route;
			this.page_length = size;
			this.start = 0;
			this.view_user_settings = { aki_page_size: saved };
			this.list_view_settings = { disable_count };
			this.sort_selector = { sort_by: "modified", sort_order: "desc" };
			this.filters = [[doctype, "disabled", "=", 0]];
			this.page = { page_form: element(), page_head: element() };
			this.$frappe_list = element();
			this.$result = element();
			this.$no_result = element();
			this.data = [];
			this.menu_items = [{ label: "Export", action() {} }];
			this.group_by_control = {};
			this.filter_area = { trigger_refresh: true, debounced_refresh_list_view() {} };
			this.settings = {};
		}
		get $checks() {
			return state.selection;
		}
		clear_checked_items() {
			state.selection = [];
		}
		setup_page() {}
		setup_gallery() {
			state.gallery_setups = (state.gallery_setups || 0) + 1;
			this.gallery = { items: this.items, images_map: this.images_map };
		}
		render_image_view() {
			this.items = this.data;
			state.cards = this.items.map((row) => row.name);
		}
		on_row_checked() {
			state.selection = [];
		}
		get_checked_items() {
			return (this.datatable?.rowmanager.getCheckedRows() || []).map((i) => this.data[i]);
		}
		setup_paging_area() {
			this.native_paging = true;
		}
		process_document_refreshes() {
			this.native_realtime = true;
		}
		get_url_with_filters() {
			return "http://test.localhost/desk/item";
		}
		avoid_realtime_update() {
			return Boolean(this.disable_list_update || state.editing_filter);
		}
		debounced_refresh() {
			state.retry_realtime = () => this.process_document_refreshes();
		}
		setup_realtime_updates() {
			this.pending_document_refreshes = [];
			if (!this.list_view_settings.disable_auto_refresh) {
				this.realtime_events_setup = true;
				state.realtime_view = this;
			}
		}
		disable_realtime_updates() {
			this.unsubscribed = true;
			this.realtime_events_setup = false;
			if (state.realtime_view === this) state.realtime_view = null;
		}
		get_unique_cdt_in_view() {
			return state.children || [];
		}
		get_call_args() {
			return { method: "frappe.desk.reportview.get", args: this.get_args() };
		}
		get_args() {
			return {
				doctype: this.doctype,
				start: this.start,
				page_length: this.page_length,
				filters: [...this.filters],
				order_by: this.sort_selector.sort_by + " " + this.sort_selector.sort_order,
				...state.query,
			};
		}
		prepare_data({ message }) {
			assert.equal(this.start, 0);
			this.data = message.values.map(([name]) => ({ name }));
		}
		before_render() {
			frappe.model.user_settings.save(this.doctype, "last_view", "List");
			this.save_view_user_settings({ filters: this.filters });
		}
		save_view_user_settings(settings) {
			return frappe.model.user_settings.save(this.doctype, "List", settings);
		}
	}
	for (const method of [
		"toggle_result_area",
		"render",
		"after_render",
		"render_header",
		"update_checkbox",
		"update_url_with_filters",
		"apply_styles_basedon_dropdown",
		"set_result_height",
	]) {
		ListView.prototype[method] = () => {};
	}
	function response(args) {
		const length = Math.max(0, Math.min(args.page_length, state.total - args.start));
		return {
			message: {
				keys: ["name"],
				values: Array.from({ length }, (_, i) => ["item-" + (args.start + i + 1)]),
			},
		};
	}
	const frappe = {
		views: { ListView },
		boot: { lang: "en" },
		request: { url: "/" },
		report_utils: {
			get_export_dialog(_name, fields, submit) {
				state.export_fields = fields;
				return {
					show: () => {
						state.submit_export = submit;
					},
					hide() {},
				};
			},
		},
		session: { user: "test@example.com" },
		get_route_str: () => state.route,
		model: {
			get_full_column_name: (field, dt) => "tab" + dt + "." + field,
			user_settings: {
				save(dt, key, value) {
					if (state.save_settings) return state.save_settings(dt, key, value);
					if (key === "List") {
						if (state.save) return state.save(value);
						state.saved = value;
					}
					return Promise.resolve();
				},
			},
		},
		listview_settings: {},
		call({ method, args }) {
			if (method.endsWith("get_attached_images")) {
				return state.attachments
					? state.attachments(args.names)
					: Promise.resolve({ message: {} });
			}
			if (method.endsWith("count_report_rows")) {
				state.counts.push(args);
				return Promise.resolve({ message: state.total });
			}
			state.calls.push(args);
			return state.read ? state.read(args) : Promise.resolve(response(args));
		},
		db: {
			count(doctype, options) {
				state.counts.push(options);
				return state.count
					? state.count(options)
					: Promise.resolve(
							options.limit ? Math.min(state.total, options.limit) : state.total
					  );
			},
		},
	};
	const preferences = new Map();
	const window = {
		frappe,
		history,
		location: { href: "http://test.localhost/desk/item" },
		localStorage: {
			getItem: (key) => preferences.get(key),
			setItem: (key, value) => preferences.set(key, value),
		},
	};
	vm.runInNewContext(source, {
		window,
		frappe,
		$: element,
		document: {},
		open_url_post: (_url, args) => {
			state.exported = JSON.parse(JSON.stringify(args));
		},
		format_number: String,
		__: (key, args) => key.replace(/\{(\d+)\}/g, (_, index) => args[index]),
		ResizeObserver: class {
			constructor(callback) {
				state.resized = callback;
				state.observed = new Set();
			}
			observe(node) {
				state.observed.add(node);
			}
			disconnect() {
				state.observed.clear();
			}
		},
	});
	const view = new ListView();
	frappe.container = { page: view.parent };
	view.setup_page();
	view.setup_paging_area();
	view.setup_realtime_updates();
	return {
		state,
		view,
		pager: view.aki_pager,
		response,
		ListView,
		history,
		frappe,
		PagePager: window.client_akivision.PagePager,
	};
}

test("resize the active list when its filters, header, footer or viewport changes", () => {
	const { state, view, pager } = setup();
	const footer = pager.footer[0];
	assert.deepEqual(
		state.observed,
		new Set([
			view.page.page_form[0],
			view.page.page_head[0],
			footer,
			view.$frappe_list.closest(".main-section")[0],
		])
	);
	footer.offsetHeight = 44;
	let layouts = 0;
	view.set_result_height = () => layouts++;
	state.resized();
	assert.equal(layouts, 1);
	state.route = "Form/Item/item-1";
	state.resized();
	assert.equal(layouts, 1);
	footer.isConnected = false;
	state.resized();
	assert.equal(state.observed.size, 0);
});

test("235 records use offsets, per-user size, page replacement and current-page selection", async () => {
	const { view, pager, state } = setup();
	await view.refresh();
	assert.equal(pager.last_page, 12);
	assert.equal(state.calls[0].page_length, 21);
	assert.equal(state.calls[0].order_by, "modified desc, tabItem.name desc");
	assert.deepEqual(state.counts[0].filters, state.calls[0].filters);
	state.selection = ["item-2"];
	await pager.go(2);
	assert.equal(state.calls.at(-1).start, 20);
	assert.equal(view.data.length, 20);
	assert.equal(view.data[0].name, "item-21");
	assert.equal(pager.$range.content, "Rows 21–40 of 235");
	assert.deepEqual(state.selection, []);
	assert.equal(state.counts.length, 1);
	state.selection = ["item-21"];
	await view.refresh();
	assert.equal(pager.page, 2);
	assert.deepEqual(state.selection, ["item-21"]);
	await pager.go(12);
	assert.equal(view.data.length, 15);
	assert.equal(pager.has_next, false);
	await pager.load({ size: 100 });
	assert.equal(pager.page, 1);
	assert.equal(pager.last_page, 3);
	assert.equal(state.saved.aki_page_size, 100);
	await pager.load({ size: 500 });
	assert.equal(pager.last_page, 1);
	assert.equal(pager.$nav.hidden, true);
	assert.equal(state.saved.aki_page_size, 500);
	assert.equal(setup({ saved: 500 }).pager.size, 500);
	assert.equal(setup({ saved: 2500, size: 100 }).pager.size, 100);
	assert.equal(pager.load({ size: 2500 }), undefined);
});

test("scoped automatic and exact counts use the same query as the displayed list", async () => {
	const {state, view, pager} = setup({
		doctype: "Purchase Order", route: "List/Purchase Order/List/subcontracting", total: 1225,
	});
	const get_call_args = view.get_call_args.bind(view);
	view.get_call_args = () => {
		const call = get_call_args();
		call.args.aki_subcontracting = 1;
		return call;
	};
	const counts = [];
	view.aki_get_record_count = async (args, limit) => {
		counts.push({args, limit});
		return limit || 1225;
	};
	await view.refresh();
	assert.equal(pager.capped, true);
	await pager.count(true);
	assert.equal(pager.total, 1225);
	assert.deepEqual(counts.map(({limit}) => limit), [1001, 0]);
	assert(counts.every(({args}) => args.aki_subcontracting === state.calls[0].aki_subcontracting));
	assert.deepEqual(counts[1].args.filters, state.calls[0].filters);
	assert.equal(state.counts.length, 0);
});

test("filters and sort reset page; a superseded row or count response cannot replace newer data", async () => {
	const { state, view, pager, response } = setup();
	const count = deferred();
	state.count = () => count.promise;
	await view.refresh();
	const old = deferred();
	state.read = (args) => (args.start ? old.promise : response(args));
	const old_page = pager.go(3);
	state.total = 4;
	view.filters = [["Item", "item_group", "=", "new"]];
	await view.refresh();
	count.resolve(235);
	old.resolve({ message: { keys: ["name"], values: [["stale"]] } });
	await old_page;
	assert.equal(pager.page, 1);
	assert.equal(pager.total, 4);
	assert.equal(view.data.length, 4);
	assert.equal(view.data[0].name, "item-1");

	state.read = null;
	state.total = 235;
	await view.refresh();
	await pager.go(3);
	view.sort_selector = { sort_by: "name", sort_order: "asc" };
	await view.refresh();
	assert.equal(state.calls.at(-1).order_by, "name asc");
	assert.equal(state.calls.at(-1).start, 0);
});

test("switching a size back while its first save is pending persists the last choice", async () => {
	const { state, view, pager } = setup({ saved: 20 });
	await view.refresh();
	const first = deferred();
	let stored = 20;
	const changes = [];
	state.save = async ({ aki_page_size }) => {
		if (aki_page_size === stored) return;
		changes.push(aki_page_size);
		if (aki_page_size === 100) await first.promise;
		stored = aki_page_size;
	};
	await pager.load({ size: 100 });
	await pager.load({ size: 20 });
	assert.deepEqual(changes, [100]);
	first.resolve();
	await view.save_view_user_settings({});
	assert.deepEqual(changes, [100, 20]);
	assert.equal(stored, 20);
});

test("a pending or failed new filter cannot navigate or act on the old rows", async () => {
	const { state, view, pager, response } = setup();
	const old_count = deferred();
	state.count = () => old_count.promise;
	await view.refresh();
	await pager.go(2);
	state.selection = [view.data[0].name];
	view.$checkbox_cursor = { name: view.data[0].name };
	const filtered = deferred();
	state.read = () => filtered.promise;
	view.filters = [["Item", "name", "=", "item-1"]];
	const pending = view.refresh();
	assert.equal(view.data.length, 0);
	assert.equal(view.$result.find(".list-row-container").last_method, "remove");
	assert.deepEqual(state.selection, []);
	assert.equal(view.$checkbox_cursor, null);
	assert.equal(pager.$nav.hidden, true);
	assert.equal(pager.go(2), pending);
	assert.equal(view.refresh(), pending);
	await pager.count(true);
	assert.equal(state.counts.length, 1);
	assert.deepEqual(
		state.calls.map((a) => a.start),
		[0, 20, 0]
	);
	old_count.resolve(235);
	filtered.reject(new Error("offline"));
	await pending;
	assert.match(pager.$feedback.content, /try again/);
	assert.equal(pager.total, null);
	assert.equal(pager.go(2), undefined);
	assert.equal(view.data.length, 0);
	state.total = 1;
	state.read = response;
	await view.refresh();
	assert.equal(view.data[0].name, "item-1");
	assert.equal(pager.page, 1);
	assert.equal(pager.total, 1);
});

test("a product view switch preserves the visible page on failure and applies its filters on retry", async () => {
	const { state, view, pager, response } = setup({ route: "sales-products" });
	await view.refresh();
	await pager.go(2);
	const previous_rows = view.data;
	state.selection = [previous_rows[0].name];

	const filters = [...view.filters, ["Item", "is_sales_item", "in", [1]]];
	const filter_change = { filters, apply: () => { view.filters = filters; } };
	const failed = deferred();
	state.read = () => failed.promise;
	const pending = pager.load({ filter_change });
	assert.equal(view.data, previous_rows);
	assert.equal(pager.page, 2);
	assert.notEqual(view.filters, filters);
	failed.reject(new Error("offline"));
	await pending;
	assert.match(pager.$feedback.content, /try again/);
	assert.equal(view.data, previous_rows);
	assert.deepEqual(state.selection, [previous_rows[0].name]);
	assert.notEqual(view.filters, filters);

	state.read = response;
	await pager.load({ filter_change });
	assert.equal(state.calls.at(-1).start, 0);
	assert.equal(view.filters, filters);
	assert.equal(pager.page, 1);
	assert.deepEqual(state.selection, []);
	assert.equal(view.data[0].name, "item-1");
});

test("a filter retires the in-flight old page during the native debounce, before any new read", async () => {
	const { state, view, pager, response } = setup();
	await view.refresh();
	const old = deferred();
	state.read = () => old.promise;
	const page_two = pager.go(2);
	state.selection = ["item-2"];
	view.filters = [["Item", "name", "=", "item-1"]];
	view.filter_area.debounced_refresh_list_view();
	assert.deepEqual(state.selection, []);
	assert.equal(view.data.length, 0);
	assert.equal(pager.$nav.hidden, true);
	old.resolve(response({ start: 20, page_length: 21 }));
	await page_two;
	assert.equal(view.data.length, 0);
	assert.equal(pager.go(3), undefined);
	assert.equal(state.calls.length, 2);
	state.total = 1;
	state.read = response;
	await view.refresh();
	assert.equal(pager.page, 1);
	assert.equal(view.data[0].name, "item-1");
});

test("page, size and sort changes drop even an unchecked Shift anchor; failed jumps retain it", async () => {
	const { state, view, pager } = setup();
	await view.refresh();
	view.$checkbox_cursor = { name: "item-4" };
	await pager.go(2);
	assert.equal(view.$checkbox_cursor, null);
	const anchor = { name: "item-22" };
	view.$checkbox_cursor = anchor;
	state.selection = [anchor.name];
	state.read = () => Promise.reject(new Error("offline"));
	await pager.go(3);
	assert.equal(view.$checkbox_cursor, anchor);
	assert.deepEqual(state.selection, [anchor.name]);
	state.read = null;
	await pager.load({ size: 100 });
	assert.equal(view.$checkbox_cursor, null);
	view.$checkbox_cursor = { name: "item-50" };
	view.sort_selector = { sort_by: "name", sort_order: "asc" };
	const sorted = view.refresh();
	assert.equal(view.$checkbox_cursor, null);
	await sorted;
});

test("native last_view and List writes share a DocType queue which recovers from failure", async () => {
	const { state, view, pager, frappe } = setup({ saved: 20 });
	const blocked = deferred();
	const cache = {
		Item: { last_view: "Report", List: { aki_page_size: 20, columns: ["name"] } },
	};
	const started = [];
	state.save_settings = async (dt, key, value) => {
		const old = cache[dt] || {};
		const snapshot = {
			...old,
			[key]: key === "List" ? { ...old[key], ...value } : value,
		};
		if (JSON.stringify(old) === JSON.stringify(snapshot)) return;
		started.push([dt, key]);
		if (started.length === 1) await blocked.promise;
		cache[dt] = snapshot;
	};
	await view.refresh();
	await pager.load({ size: 100 });
	const columns = ["name", "item_code"];
	const columns_saved = view.save_view_user_settings({ columns });
	columns.pop();
	await frappe.model.user_settings.save("Customer", "last_view", "Kanban");
	assert.deepEqual(started, [
		["Item", "last_view"],
		["Customer", "last_view"],
	]);
	blocked.resolve();
	await columns_saved;
	await view.save_view_user_settings({});
	assert.equal(cache.Item.last_view, "List");
	assert.equal(cache.Item.List.aki_page_size, 100);
	assert.deepEqual(Array.from(cache.Item.List.columns), ["name", "item_code"]);
	assert.equal(cache.Customer.last_view, "Kanban");
	const failed = deferred();
	let writes = 0;
	state.save_settings = () => (++writes === 1 ? failed.promise : Promise.resolve("saved"));
	const save = (value) => frappe.model.user_settings.save("Item", "last_view", value);
	const earlier = save("Report");
	const later = save("List");
	failed.reject(new Error("offline"));
	await assert.rejects(earlier, /offline/);
	assert.equal(await later, "saved");
});

test("browser reload restores a matching history entry, scoped to its user, DocType, size, sort and filters", async () => {
	const original = setup();
	await original.view.refresh();
	await original.pager.go(4);
	const saved = original.history.state.aki_list_page;
	for (const overrides of [
		{},
		{ user: "another" },
		{ doctype: "Customer" },
		{ size: 500 },
		{ order: "name asc" },
	]) {
		const { history, view, pager } = setup();
		history.state = { aki_list_page: { ...saved, ...overrides } };
		await view.refresh();
		assert.equal(pager.page, Object.keys(overrides).length ? 1 : 4);
	}
	const filtered = setup();
	filtered.history.state = { aki_list_page: saved };
	filtered.view.get_url_with_filters = () => "http://test.localhost/desk/item?disabled=1";
	await filtered.view.refresh();
	assert.equal(filtered.pager.page, 1);
});

test("large lists cap the automatic count, retain the cap across pages and count exactly on demand", async () => {
	const { state, view, pager } = setup({ total: 2235 });
	await view.refresh();
	assert.equal(pager.total, null);
	assert.equal(pager.capped, true);
	assert.equal(pager.$range.content, "Rows 1–20 of 1000+");
	await pager.go(25);
	assert.equal(state.counts.length, 1);
	await pager.count(true);
	assert.equal(state.counts.at(-1).limit, 0);
	assert.equal(pager.last_page, 112);
	await pager.go(112);
	assert.equal(pager.$range.content, "Rows 2221–2235 of 2235");
});

test("count timeouts, disabled counts and invalid jumps keep navigation usable and preserve selection", async () => {
	for (const disable_count of [false, true]) {
		const { state, view, pager } = setup({ total: 50, disable_count });
		state.count = () => Promise.resolve(null);
		await view.refresh();
		assert.equal(pager.$range.content, "Rows 1–20");
		await pager.go(2);
		state.selection = ["item-21"];
		for (const page of [0, "-3", "2.5", "abc", "1e6", Number.MAX_SAFE_INTEGER]) pager.go(page);
		assert.equal(state.calls.length, 2);
		await pager.go(200);
		assert.equal(pager.page, 2);
		assert.match(pager.$feedback.content, /no records/);
		assert.deepEqual(state.selection, ["item-21"]);
		await pager.count(true);
		state.read = () => Promise.reject(new Error("offline"));
		await pager.go(3);
		assert.equal(pager.page, 2);
		assert.match(pager.$feedback.content, /try again/);
		assert.equal(view.data[0].name, "item-21");
		assert.deepEqual(state.selection, ["item-21"]);
		state.read = null;
		await pager.go(3);
		assert.equal(pager.has_next, false);
		assert.equal(pager.total, disable_count ? null : 50);
		assert.equal(state.counts.length, disable_count ? 0 : 2);
	}
});

test("refresh after a bulk deletion recovers the last non-empty page even with counts disabled", async () => {
	const { state, view, pager } = setup({ total: 235, disable_count: true });
	await view.refresh();
	await pager.go(12);
	state.total = 42;
	await view.refresh();
	assert.equal(pager.page, 3);
	assert.equal(view.data.length, 2);
	assert.equal(pager.has_next, false);
	assert.ok(state.calls.some((args) => args.page_length === 1));
	state.total = 0;
	await view.refresh();
	assert.equal(pager.page, 1);
	assert.equal(pager.$range.content, "0 records");
	assert.equal(pager.$nav.hidden, true);
	assert.equal(state.counts.length, 0);
});

test("inactive routes discard pending data; realtime reloads offsets only on active unselected standard lists", async () => {
	const { state, view, pager, ListView, response } = setup();
	await view.refresh();
	const pending = deferred();
	state.read = () => pending.promise;
	const a = pager.go(2);
	const b = pager.go(2);
	assert.equal(a, b);
	state.route = "Form/Item/test";
	pending.resolve(response({ start: 20, page_length: 21 }));
	await a;
	assert.equal(pager.page, 1);
	state.read = null;
	view.pending_document_refreshes = [{}];
	view.process_document_refreshes();
	assert.equal(view.unsubscribed, true);
	state.route = view.page_name;
	await pager.go(2);
	state.selection = ["item-21"];
	view.pending_document_refreshes = [{}];
	const n = state.calls.length;
	view.process_document_refreshes();
	assert.equal(state.calls.length, n);
	state.selection = [];
	view.pending_document_refreshes = [{}];
	await view.process_document_refreshes();
	assert.equal(state.calls.at(-1).start, 20);

	for (const kind of ["Calendar", "Kanban", "Dashboard"]) {
		const visual = new ListView();
		visual.view_name = kind;
		visual.setup_paging_area();
		visual.process_document_refreshes();
		assert.ok(visual.native_paging && visual.native_realtime);
	}
	const embedded = new ListView();
	embedded.page_name = "custom-page";
	embedded.parent = { dataset: {} };
	embedded.setup_paging_area();
	assert.ok(embedded.native_paging);
	view.setup_paging_area();
	assert.equal(view.aki_pager, pager);
});

test("switching between two purchase lists releases the hidden subscription and rebinds the visible one", async () => {
	const {state, view: scoped, ListView} = setup({
		doctype: "Purchase Order", route: "List/Purchase Order/List/subcontracting",
	});
	await scoped.refresh();
	assert.equal(state.realtime_view, scoped);
	scoped.pending_document_refreshes.push({name: "PO-1"});
	const hide_scoped = scoped.parent.events.get("hide.akiListPager");
	hide_scoped({target: {}});
	assert.equal(scoped.realtime_events_setup, true);

	state.route = "List/Purchase Order/List";
	hide_scoped({target: scoped.parent});
	assert.equal(scoped.realtime_events_setup, false);
	assert.equal(scoped.pending_document_refreshes.length, 0);
	assert.equal(scoped.avoid_realtime_update(), true);

	const general = new ListView();
	general.setup_paging_area();
	await general.refresh();
	assert.equal(state.realtime_view, general);
	// A late callback on the old list cannot drop the active DocType room.
	scoped.pending_document_refreshes.push({name: "PO-2"});
	scoped.process_document_refreshes();
	assert.equal(state.realtime_view, general);

	state.route = scoped.page_name;
	general.parent.events.get("hide.akiListPager")({target: general.parent});
	await scoped.refresh();
	assert.equal(general.realtime_events_setup, false);
	assert.equal(state.realtime_view, scoped);
	assert.equal(scoped.avoid_realtime_update(), false);
});

test("notifications arriving during a read coalesce after it, including during the follow-up", async () => {
	const { state, view, pager, response } = setup();
	await view.refresh();
	const gates = [deferred(), deferred(), deferred()];
	const started = gates.map(() => deferred());
	let reads = 0;
	state.read = async (args) => {
		const i = reads++;
		started[i].resolve();
		await gates[i].promise;
		const result = response(args);
		result.message.values[0][0] = "revision-" + i;
		return result;
	};
	const first = pager.go(2);
	view.pending_document_refreshes.push({ name: "A" }, { name: "B" });
	assert.equal(view.process_document_refreshes(), first);
	assert.equal(view.pending_document_refreshes.length, 2);
	gates[0].resolve();
	await started[1].promise;
	assert.equal(view.pending_document_refreshes.length, 0);
	view.pending_document_refreshes.push({ name: "C" });
	// The native debounce has not yet invoked process_document_refreshes.
	gates[1].resolve();
	await started[2].promise;
	gates[2].resolve();
	await first;
	assert.equal(view.data[0].name, "revision-2");
	assert.deepEqual(
		state.calls.map((a) => a.start),
		[0, 20, 20, 20]
	);
	assert.equal(pager.request, null);
	view.pending_document_refreshes.push({ name: "D" });
	for (const guard of ["edit", "bulk", "selection"]) {
		state.editing_filter = guard === "edit";
		view.disable_list_update = guard === "bulk";
		state.selection = guard === "selection" ? ["item-21"] : [];
		view.process_document_refreshes();
		assert.equal(reads, 3);
		assert.equal(view.pending_document_refreshes.length, 1);
	}
	state.read = response;
	state.selection = [];
	await state.retry_realtime();
	assert.equal(view.pending_document_refreshes.length, 0);
	assert.deepEqual(
		state.calls.map((a) => a.start),
		[0, 20, 20, 20, 20]
	);
	view.pending_document_refreshes.push({ name: "E" });
	view.list_view_settings.disable_auto_refresh = true;
	view.process_document_refreshes();
	assert.equal(view.pending_document_refreshes.length, 0);
	assert.equal(view.realtime_events_setup, false);
	assert.equal(reads, 3);
});

test("BOM recomputes representative versions for every page, size, refresh and count", async () => {
	const { state, view, pager, frappe, history } = setup({ doctype: "BOM", total: 140 });
	vm.runInNewContext(bom_source, { frappe });
	frappe.listview_settings.BOM.onload(view);
	let revision = 1;
	let preflights = 0;
	let next_preflight;
	const representatives = () =>
		Array.from({ length: state.total }, (_, i) => "BOM-" + (i + 1) + "-V" + revision);
	const call = frappe.call.bind(frappe);
	frappe.call = (options) => {
		if (typeof options !== "string") return call(options);
		assert.equal(options, "client_akivision.client_akivision.api.bom.get_bom_list_entries");
		preflights++;
		if (next_preflight) {
			const gate = next_preflight;
			next_preflight = null;
			return gate.promise;
		}
		return Promise.resolve({ message: representatives() });
	};
	state.read = ({ filters, start, page_length }) => {
		assert.deepEqual(filters[0], view.filters[0]);
		const [dt, field, op, names] = filters[1];
		assert.deepEqual([dt, field, op], ["BOM", "name", "in"]);
		return {
			message: {
				keys: ["name"],
				values: names
					.filter(Boolean)
					.slice(start, start + page_length)
					.map((n) => [n]),
			},
		};
	};
	await view.refresh();
	assert.equal(view.data[0].name, "BOM-1-V1");
	revision++;
	await pager.go(2);
	assert.equal(pager.page, 2);
	assert.equal(view.data[0].name, "BOM-21-V2");
	assert.deepEqual(state.counts.at(-1).filters, state.calls.at(-1).filters);
	assert.equal(view.filters.length, 1);
	assert.doesNotMatch(JSON.stringify(history.state), /BOM-21/);
	revision++;
	await pager.load({ size: 100 });
	assert.equal(pager.size, 100);
	assert.equal(view.data[0].name, "BOM-1-V3");
	const stale = (next_preflight = deferred());
	const raced = pager.go(2);
	revision++;
	await pager.go(1);
	const reads = state.calls.length;
	stale.resolve({ message: ["stale"] });
	await raced;
	assert.equal(state.calls.length, reads);
	assert.equal(view.data[0].name, "BOM-1-V4");
	const failure = (next_preflight = deferred());
	const failed = pager.go(2);
	failure.reject(new Error("unavailable"));
	await failed;
	assert.equal(state.calls.length, reads);
	assert.match(pager.$feedback.content, /try again/);
	await pager.go(2);
	state.total = 8;
	view.pending_document_refreshes.push({ name: "BOM-1" });
	await view.process_document_refreshes();
	assert.equal(preflights, 8);
	assert.equal(pager.page, 1);
	assert.equal(view.data.length, 8);
	state.total = 0;
	await view.refresh();
	assert.deepEqual(Array.from(state.calls.at(-1).filters[1][3]), [""]);
	assert.equal(pager.total, 0);
});

test("globally sorted virtual lists use one lookahead read per page", async () => {
	const { state, view, pager } = setup({ virtual: true, doctype: "Recorder", total: 45 });
	await view.refresh();
	const first = new Set(view.data.map((row) => row.name));
	await pager.go(2);
	assert.ok(view.data.every((row) => !first.has(row.name)));
	assert.deepEqual(
		state.calls.map((a) => [a.start, a.page_length]),
		[
			[0, 21],
			[20, 21],
		]
	);
	assert.equal(state.calls[0].order_by, "modified desc");
	await pager.go(3);
	assert.equal(view.data.length, 5);
	assert.equal(pager.total, 45);
});

test("other BOM views receive their original refresh options and current version filters", async () => {
	const { frappe } = setup();
	vm.runInNewContext(bom_source, { frappe });
	let names = ["V1"];
	frappe.call = async () => ({ message: names });
	const original_filter = ["BOM", "item", "=", "A"];
	const view = {
		get_filters_for_args: () => [original_filter],
		refresh(header) {
			return { header, filters: this.get_filters_for_args() };
		},
	};
	frappe.listview_settings.BOM.onload(view);
	assert.deepEqual(Array.from((await view.refresh()).filters[1][3]), ["V1"]);
	names = [];
	const result = await view.refresh(true);
	assert.equal(result.header, true);
	assert.deepEqual(result.filters[0], original_filter);
	assert.deepEqual(Array.from(result.filters[1][3]), [""]);
});

test("a full Desk list alias retains its business filters and owns its reload history", async () => {
	const { state, view, pager, history } = setup({ route: "sales-products" });
	history.state = {
		aki_list_page: {
			user: "test@example.com",
			doctype: "Item",
			route: "List/Item/List",
			order: "modified desc, tabItem.name desc",
			size: 20,
			page: 4,
		},
	};
	view.filters.push(["Item", "is_sales_item", "=", 1]);
	await view.refresh();
	assert.equal(pager.page, 1);
	await pager.go(2);
	assert.deepEqual(state.calls.at(-1).filters, view.filters);
	assert.equal(history.state.aki_list_page.route, "sales-products");
});

test("product links use the Desk route scope and clear filters absent from the new link", async () => {
	const name_filter = ["Item", "name", "=", "item-21"];
	const wrapper = { addEventListener() {} };
	const handlers = {};
	class ListView {
		constructor(options) {
			Object.assign(this, options);
			this.filter_area = {
				clear: async () => { this.applied = []; },
				set: async (filters) => { this.applied = filters; },
			};
		}
		parse_filters_from_route_options() {
			return frappe.route_options.filters.slice();
		}
	}
	const frappe = {
		pages: { "sales-products": handlers },
		ui: { make_app_page() {} },
		views: { ListView },
		route_options: {
			product_scope: "sellable",
			filters: [name_filter, ["Item", "is_sales_item", "=", "1"]],
		},
	};
	vm.runInNewContext(sales_products_source, {
		frappe, window: { location: { search: "" } }, URLSearchParams, __: (text) => text,
	});
	handlers.on_page_load(wrapper);
	const view = wrapper.sales_product_listview;
	assert.equal(view.product_scope, "sellable");
	await view.before_refresh();
	assert.deepEqual(view.applied, [name_filter]);

	frappe.route_options = { product_scope: "all", filters: [] };
	await view.before_refresh();
	assert.equal(view.product_scope, "all");
	assert.deepEqual(view.applied, []);
});

test("special view renderers receive only visible rows and File uses the active folder", async () => {
	for (const kind of ["File", "Image", "Inbox", "Map", "Gantt"]) {
		const { view, pager, state, frappe } = setup(
			kind === "File" ? { kind, doctype: "File", route: "List/File/Home" } : { kind }
		);
		let decoded = 0;
		const prepare = view.prepare_data.bind(view);
		view.prepare_data = (result) => {
			decoded = result.message.values.length;
			prepare(result);
		};
		if (kind === "File") {
			state.route = "List/File";
			view.sort_selector = {
				sort_by: "file_name",
				sort_order: "asc",
				get_sql_string: () => "file_name asc, name asc",
			};
		}
		await view.refresh();
		assert.equal(decoded, 20);
		await pager.go(2);
		assert.equal(view.data[0].name, "item-21");
		if (kind === "File") {
			assert.match(state.calls[0].order_by, /is_folder desc, file_name asc/);
			frappe.container.page = {};
			await pager.go(3);
			assert.equal(pager.page, 2);
		}
	}
});

test("report grouping, child counts, current-page exports and table selections use displayed rows", async () => {
	const { view, pager, state } = setup({ kind: "Report" });
	state.children = ["Item Price"];
	let selected = [0];
	view.datatable = { rowmanager: { getCheckedRows: () => selected } };
	view.clear_checked_items = () => {
		selected = [];
	};
	await view.refresh();
	await pager.go(2);
	assert.equal(state.calls.at(-1).start, 20);
	assert.match(state.calls.at(-1).order_by, /tabItem Price.name asc$/);
	assert.equal(state.counts.length, 1);
	const action = view.menu_items[0].action;
	action();
	state.submit_export({ file_format: "CSV", export_all_rows: false });
	assert.equal(state.exported.start, 20);
	assert.equal(state.exported.page_length, 20);
	action();
	state.submit_export({ file_format: "CSV", export_all_rows: true });
	assert.equal(state.exported.start, undefined);
	assert.equal(state.exported.page_length, undefined);
	selected = [1];
	view.data[1]["Item Price:name"] = "price-54";
	action();
	state.submit_export({ file_format: "Excel" });
	assert.deepEqual(state.exported.selected_rows, [
		{ name: "item-22", "Item Price:name": "price-54" },
	]);
	assert.equal(state.exported.selected_items, undefined);
	assert.equal(state.exported.start, undefined);
	selected = [2];
	state.query = {
		fields: ["item_group"],
		group_by: "item_group",
		aggregate_function: "count",
		order_by: "_aggregate_column desc",
	};
	await view.refresh();
	assert.equal(pager.page, 1);
	assert.deepEqual(selected, []);
	assert.equal(state.counts.at(-1).group_by, "item_group");
	assert.equal(state.calls.at(-1).order_by, "_aggregate_column desc, item_group asc");
});

test("BOM reports export the displayed representative filter in every scope", async () => {
	const { state, view, pager } = setup({ doctype: "BOM", kind: "Report" });
	let version = "V1";
	pager.get_additional_filters = async () => [["BOM", "name", "in", [version]]];
	await view.refresh();
	await pager.go(2);
	const action = view.menu_items[0].action;
	for (const all of [false, true]) {
		action();
		state.submit_export({ file_format: "CSV", export_all_rows: all });
		assert.deepEqual(state.exported.filters.at(-1), ["BOM", "name", "in", ["V1"]]);
	}
	view.datatable = { rowmanager: { getCheckedRows: () => [0] } };
	action();
	version = "V2";
	await view.refresh();
	state.submit_export({ file_format: "CSV" });
	assert.deepEqual(state.exported.filters.slice(-2), [
		["BOM", "name", "in", ["V1"]],
		["BOM", "name", "in", ["item-21"]],
	]);
	assert.equal(state.exported.selected_items, undefined);
});

test("image page and gallery switch together and retire out-of-order attachment reads", async () => {
	const { view, state, pager } = setup({ kind: "Image" });
	await view.refresh();
	const pending = new Map();
	state.attachments = (names) => {
		const wait = deferred();
		pending.set(names[0], wait);
		return wait.promise;
	};
	const old = pager.go(2);
	await new Promise(setImmediate);
	assert.equal(pager.page, 1);
	state.selection = [state.cards[0]];
	const current = pager.go(3);
	await new Promise(setImmediate);
	pending.get("item-41").resolve({ message: { "item-41": ["img3"] } });
	await current;
	assert.deepEqual(state.selection, []);
	assert.deepEqual(
		state.cards,
		view.gallery.items.map((row) => row.name)
	);
	assert.equal(view.gallery.items[0].name, "item-41");
	assert.equal(state.gallery_setups, 1);
	pending.get("item-21").resolve({ message: { "item-21": ["img2"] } });
	await old;
	assert.deepEqual(view.gallery.images_map, { "item-41": ["img3"] });
	assert.equal(pager.page, 3);
	const failed = pager.go(4);
	await new Promise(setImmediate);
	pending.get("item-61").reject(new Error("unavailable"));
	await failed;
	assert.equal(pager.page, 3);
	assert.equal(view.gallery.items[0].name, "item-41");
});

test("custom Desk pages discard stale filters, recover a deleted page and remember each user's size", async () => {
	const { PagePager, state } = setup();
	let total = 143;
	let render;
	let next;
	const request = (page, size) => {
		if (next) {
			const result = next;
			next = null;
			return result.promise;
		}
		const start = (page - 1) * size;
		return {
			rows: Array.from(
				{ length: Math.max(0, Math.min(size, total - start)) },
				(_, i) => start + i
			),
			total,
		};
	};
	const options = {
		fetch: request,
		render: (data) => {
			render = data.rows;
		},
		clear: () => {
			render = [];
		},
	};
	const pager = new PagePager(element(), options);
	await pager.load();
	await pager.go(2);
	assert.deepEqual(render.slice(0, 2), [20, 21]);
	const gate = (next = deferred());
	const late = pager.go(3);
	await pager.reset();
	gate.resolve({ rows: [999], total: 1000 });
	await late;
	assert.deepEqual(render.slice(0, 2), [0, 1]);
	await pager.go(8);
	total = 32;
	await pager.load();
	assert.equal(pager.page, 2);
	const failure = (next = deferred());
	const bad = pager.go(1);
	failure.reject(new Error("offline"));
	await bad;
	assert.equal(pager.page, 2);
	assert.match(pager.$feedback.content, /try again/);
	await pager.load({ size: 100 });
	assert.equal(pager.page, 1);
	assert.equal(new PagePager(element(), options).size, 100);
	state.route = "another-page";
	assert.equal(new PagePager(element(), options).size, 20);
});
