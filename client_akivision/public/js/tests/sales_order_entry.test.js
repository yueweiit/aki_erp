const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

function button() {
	return {
		visible: true,
		disabled: false,
		toggle(visible) {
			this.visible = visible;
			return this;
		},
		prop(name, value) {
			this[name] = value;
			return this;
		},
	};
}

function setup() {
	const gui = { messages: [], confirmations: [], saved: [], resets: [] };
	const context = {
		Promise,
		Date,
		setTimeout,
		client_akivision: { unreadDraftsChanged: () => { gui.unreadUpdates = (gui.unreadUpdates || 0) + 1; } },
		__: (value, args) => args ? value.replace("{0}", args[0]) : value,
		frappe: {
			utils: { escape_html: value => value.replaceAll("<", "&lt;") },
			pages: { "sales-order-entry": {} },
			confirm: (message, yes) => gui.confirmations.push({ message, yes }),
			msgprint: message => gui.messages.push(message),
			show_alert: ({ message }) => gui.messages.push(message),
		},
	};
	const source = fs.readFileSync(
		path.join(__dirname, "../../../client_akivision/page/sales_order_entry/sales_order_entry.js"), "utf8"
	);
	vm.runInNewContext(source + "\nglobalThis.Entry = SalesOrderEntry;", context);
	const entry = Object.create(context.Entry.prototype);
	let route = ["Form", "Sales Order", "new-order"];
	const calls = {
		requests: [], permissions: { read: true, write: true },
		validations: 0, before_save: async () => {}, write: () => {},
	};
	const doc = { name: "new-order", company: "QA", po_no: "KEEP", __islocal: 1 };
	const forms = {
		is_saving: false,
		save(frm, action, callback) {
			calls.write(frm, action, callback);
		},
	};
	const form = {
		wrapper: {},
		doc,
		is_new() { return this.doc.__islocal; },
		is_dirty() { return true; },
		async save(action, _callback, _btn, on_error) {
			calls.validations++;
			try {
				await calls.before_save();
				await new Promise(resolve => forms.save(this, action, resolve));
			} catch {
				on_error?.();
			}
		},
	};
	const desk = {
		ui: { form: forms },
		get_route: () => route,
		set_route: async (...next) => { route = next; },
		route_flags: {},
		after_ajax: async () => {},
		xcall: async (method, args) => {
			assert.equal(method, "frappe.client.has_permission");
			assert.equal(args.doctype, "Sales Order");
			return { has_permission: calls.permissions[args.perm_type] };
		},
		model: { new_names: {} },
		get_doc: (_doctype, name) => ({ name, docstatus: 0, company: doc.company }),
	};
	const win = {
		cur_frm: form,
		frappe: desk,
		document: {
			querySelector: () => null,
			body: { classList: { toggle: (_name, enabled) => { gui.draft_style = enabled; } } },
			activeElement: { blur: () => { gui.blurred = true; } },
		},
	};
	Object.assign(entry, {
		ready: true,
		edited_controls: new Map(),
		win,
		frm: form,
		draft_name: doc.name,
		page: { btn_primary: button(), btn_secondary: button() },
		$return: button(),
		show_saved_order: name => gui.saved.push(name),
		new_draft: async company => gui.resets.push(company),
	});
	entry.bind_order_form(form);
	entry.guard_native_save(forms);
	return { entry, gui, calls, form, win, desk, forms, context };
}

function deferred() {
	let release;
	const promise = new Promise(resolve => { release = resolve; });
	return { promise, release };
}

test("the saved order appears in a three-second Desk alert with a detail action", () => {
	const { entry, context } = setup();
	delete entry.show_saved_order;
	const name = "SO-<001>";
	let alert;
	let opened;
	context.__ = (text, args) => args ? text.replace("{0}", args[0]) : text;
	context.frappe.utils = { escape_html: text => text.replaceAll("<", "&lt;").replaceAll(">", "&gt;") };
	context.frappe.show_alert = (...args) => { alert = args; };
	context.frappe.set_route = (...route) => { opened = route; };

	entry.show_saved_order(name);
	const [content, duration, actions] = alert;
	assert.equal(duration, 3);
	assert.equal(content.indicator, "green");
	assert.equal(content.message, "Order SO-&lt;001&gt; saved as a draft.");
	assert.match(content.body, /data-action="open_order">Open Saved Order<\/button>/);
	assert.equal(opened, undefined);
	actions.open_order();
	assert.deepEqual(opened, ["Form", "Sales Order", name]);
});

test("an expired alert restores focus only when its action still had focus", async () => {
	const { entry, context } = setup();
	delete entry.show_saved_order;
	const body = {};
	const action = {};
	const notice = { parentNode: {}, contains: element => element === action };
	const events = {};
	let on_removal;
	context.document = { body };
	context.queueMicrotask = queueMicrotask;
	context.MutationObserver = class {
		constructor(callback) { on_removal = callback; }
		observe() {}
		disconnect() {}
	};
	context.frappe.utils = { escape_html: text => text };
	context.frappe.get_route = () => ["sales-order-entry"];
	context.frappe.show_alert = () => ({
		0: notice,
		on(event, callback) {
			events[event] = callback;
			return this;
		},
	});
	const save_button = {
		getClientRects: () => [{}],
		focus: () => { context.document.activeElement = save_button; },
	};
	entry.wrapper = { getClientRects: () => [{}] };
	entry.page.btn_primary[0] = save_button;

	for (const focus_left of [false, true]) {
		notice.isConnected = true;
		entry.show_saved_order("SO-001");
		context.document.activeElement = action;
		events.focusin();
		if (focus_left) {
			context.document.activeElement = body;
			events.focusout();
			await Promise.resolve();
		}
		notice.isConnected = false;
		context.document.activeElement = body;
		on_removal();
		assert.equal(context.document.activeElement, focus_left ? body : save_button);
	}
});

test("keyboard focus is brought below sticky tabs inside the form scroll area", () => {
	const { entry, form, win } = setup();
	const pane = { scrollTop: 268 };
	const field = { closest: () => null, getBoundingClientRect: () => ({ top: 7 }) };
	form.layout = { tabs_content: [{
		contains: node => node === field,
		closest: () => pane,
		previousElementSibling: {
			matches: selector => selector === ".form-tabs-list",
			getBoundingClientRect: () => ({ bottom: 42, height: 42 }),
		},
	}] };
	let frame;
	win.requestAnimationFrame = callback => { frame = callback; };
	win.document.activeElement = field;
	entry.reveal_focused_field(field);
	frame();
	assert.equal(pane.scrollTop, 233);

	entry.reveal_focused_field(field);
	win.document.activeElement = {};
	frame();
	assert.equal(pane.scrollTop, 233);
});

test("preparing a draft returns the native form scroll area to the top", async () => {
	const { entry, form, desk } = setup();
	const pane = { scrollTop: 557 };
	form.doctype = "Sales Order";
	form.setup_done = true;
	form.fields_dict = { items: { grid: {} } };
	desk.container = { change_to: () => {} };
	desk.after_ajax = callback => callback();
	desk.utils = { scroll_page_to_top: () => { pane.scrollTop = 0; } };
	entry.$status = { hide: () => {} };
	entry.$frame = { css: () => {} };
	await entry.attach_draft();
	assert.equal(pane.scrollTop, 0);
});

test("a pending native input must be confirmed before clearing and is committed before saving", async () => {
	const { entry, calls, form, gui } = setup();
	form.is_dirty = () => false;
	const control = {
		constructor: { trigger_change_on_input_event: true },
		frm: form,
		docname: form.doc.name,
		get_status: () => "Write",
		get_input_value: () => "LAST-PO",
		async parse_validate_and_set_in_model(value) {
			form.doc.po_no = value;
		},
	};
	control.input = { isConnected: true, closest: () => ({ fieldobj: control }) };
	entry.remember_input({ target: control.input });
	assert.equal(form.doc.po_no, "KEEP");
	entry.clear();
	assert.equal(gui.confirmations.length, 1);
	assert.deepEqual(gui.resets, []);
	calls.write = frm => calls.requests.push(frm.doc.po_no);
	await entry.save();
	assert.deepEqual(calls.requests, ["LAST-PO"]);
});

test("associated forms keep their native controls and cannot trigger a background order save", async () => {
	const { entry, gui, calls, win, form, desk } = setup();
	const related = { doc: { name: "QA Customer" }, is_dirty: () => false };
	win.cur_frm = related;
	await desk.set_route("Form", "Customer", related.doc.name);
	entry.update_actions();
	assert.equal(gui.draft_style, false);
	assert.equal(entry.page.btn_primary.visible, false);
	assert.equal(entry.$return.visible, true);
	await entry.save();
	entry.clear();
	assert.equal(calls.validations, 0);
	assert.equal(gui.confirmations.length, 0);
	assert.equal(win.cur_frm, related);
	entry.return_to_order();
	assert.equal(desk.get_route()[2], form.doc.name);
});

test("clear and repeat save stay locked while asynchronous native validation runs", async () => {
	const { entry, gui, calls } = setup();
	const pending = deferred();
	const started = deferred();
	calls.before_save = () => {
		started.release();
		return pending.promise;
	};
	const saving = entry.save();
	await started.promise;
	assert(gui.blurred);
	assert.equal(calls.validations, 1);
	assert(entry.page.btn_primary.disabled && entry.page.btn_secondary.disabled);
	entry.clear();
	await entry.save();
	assert.equal(gui.confirmations.length, 0);
	assert.equal(calls.validations, 1);
	pending.release();
	await saving;
	assert.equal(entry.page.btn_primary.disabled, false);
});

test("a native save started on an old draft cannot write a replacement draft", async () => {
	const { entry, calls, form, desk } = setup();
	const pending = deferred();
	const started = deferred();
	calls.before_save = () => {
		started.release();
		return pending.promise;
	};
	calls.write = () => assert.fail("The original save must stop before issuing a request");
	const saving = entry.save();
	await started.promise;
	form.doc = { name: "new-replacement", __islocal: 1 };
	await desk.set_route("Form", "Sales Order", form.doc.name);
	pending.release();
	await saving;
	assert.equal(entry.save_attempt, null);
});

test("mandatory checks and failed server calls both allow retry without resetting the draft", async () => {
	const { entry, gui, calls, form, forms } = setup();
	await entry.save(); // Mandatory validation returns without a request or callback.
	assert.equal(entry.page.btn_primary.disabled, false);
	calls.write = (frm, action, callback) => {
		calls.requests.push({ name: frm.doc.name, action });
		forms.is_saving = true;
		setImmediate(() => {
			forms.is_saving = false;
			callback({ exc: true });
		});
	};
	await entry.save();
	assert.equal(calls.requests.length, 1);
	assert.equal(entry.page.btn_primary.disabled, false);
	assert.equal(form.doc.po_no, "KEEP");
	assert.deepEqual(gui.resets, []);
});

test("a response handled without a native save callback releases the lock", async () => {
	const { entry, gui, calls, form, desk, forms } = setup();
	const queued = deferred();
	desk.after_ajax = async callback => {
		if (callback) queued.release(callback);
	};
	calls.write = () => { forms.is_saving = true; };
	const saving = entry.save();
	const after_request = await queued.promise;
	assert.equal(entry.page.btn_primary.disabled, true);
	forms.is_saving = false;
	after_request();
	await saving;
	assert.equal(entry.page.btn_primary.disabled, false);
	assert.equal(form.doc.po_no, "KEEP");
	assert.deepEqual(gui.resets, []);
});

test("contract attachments use the persisted order even after resetting the entry form", async () => {
	const { entry, calls, desk, context, gui } = setup();
	const uploads = [];
	context.frappe.ui = {FileUploader: class {
		constructor(options) {
			uploads.push(options);
			this.dialog = { $wrapper: { one() {} } };
		}
	}};
	calls.write = (frm, action, callback) => {
		desk.model.new_names[frm.doc.name] = "SO-SAVED";
		callback({});
	};
	await entry.save(true);
	assert.equal(uploads.length, 1);
	assert.equal(uploads[0].docname, "SO-SAVED");
	assert.equal(uploads[0].doctype, "Sales Order");
	assert.equal(uploads[0].allow_multiple, true);
	assert.equal(uploads[0].make_attachments_public, false);
	assert.equal(uploads[0].allow_toggle_private, false);
	assert.equal(uploads[0].disable_file_browser, true);
	assert.equal(uploads[0].allow_web_link, false);
	assert.equal(uploads[0].restrictions, undefined);
	assert.equal(uploads[0].dialog_title, "Upload attachments for order SO-SAVED");
	assert.equal(gui.resets.length, 1);
});

test("a handed-off order only offers actions the entry user can still use", async () => {
	for (const read of [false, true]) {
		const { entry, calls, desk, context, gui } = setup();
		calls.permissions = { read, write: false };
		calls.write = (frm, action, callback) => {
			desk.model.new_names[frm.doc.name] = "SO-HANDOFF";
			callback({});
		};
		delete entry.show_saved_order;
		let alert;
		context.frappe.show_alert = content => { alert = content; };
		entry.upload_contract = () => assert.fail("Cannot attach another business person's contract");
		await entry.save(true);
		assert.equal(entry.attachment_order, null);
		assert.match(alert.message, /SO-HANDOFF saved and handed off/);
		assert.equal(alert.body.includes("Open Saved Order"), read);
		assert.deepEqual(gui.resets, ["QA"]);
	}
});

test("cancelled and partial uploads retry against the saved order without saving twice", async () => {
	const { entry, calls, desk, context, gui } = setup();
	const uploads = [];
	const controls = [];
	context.$ = () => {
		const control = {
			prependTo() { return this; }, appendTo() { return this; },
			remove() { this.removed = true; },
			text(text) { this.label = text; return this; },
			on(event, action) { this[event] = action; return this; },
		};
		controls.push(control);
		return control;
	};
	context.frappe.ui = {FileUploader: class {
		constructor(options) {
			this.options = options;
			this.uploader = { files: [] };
			this.dialog = { $wrapper: { one: (event, cb) => { this.close = cb; } } };
			uploads.push(this);
		}
	}};
	calls.write = (frm, action, callback) => {
		desk.model.new_names[frm.doc.name] = "SO-1";
		callback({});
	};
	await entry.save(true);
	uploads[0].close();
	assert.match(controls[1].label, /SO-1/);
	entry.draft_name = "new-next-order";
	controls[2].click();
	assert.equal(controls[0].removed, true);
	uploads[1].uploader.files = [{ doc: { name: "file1" } }, { failed: true }];
	uploads[1].close();
	controls[6].click();
	uploads[2].uploader.files = [{ doc: { name: "file2" } }];
	uploads[2].close();
	assert.equal(controls.length, 8);
	assert.deepEqual(uploads.map(u => u.options.docname), ["SO-1", "SO-1", "SO-1"]);
	assert.equal(calls.validations, 1);
	assert.deepEqual(gui.saved, ["SO-1"]);
	assert.deepEqual(gui.resets, ["QA"]);
});

function delayedUpload(files, send = () => Promise.resolve()) {
	const {entry, context, gui} = setup();
	const retries = [];
	entry.attachment_order = "SO-1";
	let uploader;
	let notify;
	context.$ = () => ({
		prependTo() {return this;}, appendTo() {return this;}, on() {return this;},
		text(value) {if (value.includes("SO-1")) retries.push(value); return this;},
	});
	context.frappe.ui = {FileUploader: class {
		constructor(options) {
			uploader = this;
			this.options = options;
			this.dialog = {
				$wrapper: {one: (event, handler) => {this.close = handler;}},
				get_primary_btn: () => ({prop: () => this.submitted}),
			};
			this.uploader = {files, $watch: (pending, callback) => {
				notify = () => callback(pending());
				return () => {notify = null;};
			}};
		}
		upload_files() {this.submitted = true; return send();}
	}};
	entry.upload_contract("SO-1");
	return {entry, uploader, retries, gui, changed: () => notify?.(), watching: () => Boolean(notify)};
}

test("closing during a delayed response waits for the server and never offers retry on success", async () => {
	const file = {uploading: false, progress: 200, total: 200};
	const {uploader, retries, gui, changed, watching} = delayedUpload([file]);
	await uploader.upload_files();
	const closed = uploader.close();
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(watching(), true);
	assert.equal(retries.length, 0);
	file.request_succeeded = true;
	file.doc = {name: "FILE-1"};
	uploader.options.on_success(file.doc);
	changed();
	await closed;
	assert.equal(watching(), false);
	assert.equal(retries.length, 0);
	assert.deepEqual(gui.messages, ["Attachment saved to order SO-1."]);
});

test("out-of-order confirmations offer retry only for partial failure on the current order", async () => {
	for (const nextOrder of [false, true]) {
		const files = [{total: 100}, {uploading: true}];
		const {entry, uploader, retries, changed} = delayedUpload(files);
		await uploader.upload_files();
		const closed = uploader.close();
		await new Promise(resolve => setImmediate(resolve));
		files[1].failed = true;
		changed();
		assert.equal(retries.length, 0);
		if (nextOrder) entry.attachment_order = "SO-2";
		files[0].request_succeeded = true;
		files[0].doc = {name: "FILE-2"};
		changed();
		await closed;
		assert.equal(retries.length, nextOrder ? 0 : 1);
	}
});

test("cancel before upload and an interrupted queue both allow retry", async () => {
	const cancelled = delayedUpload([{}]);
	await cancelled.uploader.close();
	assert.equal(cancelled.retries.length, 1);
	const interrupted = delayedUpload([{failed: true}, {}], () => Promise.reject(new Error("network")));
	await assert.rejects(interrupted.uploader.upload_files(), /network/);
	await interrupted.uploader.close();
	assert.equal(interrupted.retries.length, 1);
});

test("an early server rejection can finish before the browser fires upload.load", async () => {
	const file = {uploading: true, total: 0};
	const {uploader, retries, changed} = delayedUpload([file], () => new Promise(() => {}));
	uploader.upload_files();
	const closed = uploader.close();
	assert.equal(retries.length, 0);
	file.failed = true;
	changed();
	await closed;
	assert.equal(retries.length, 1);
});

test("an unavailable uploader preserves the saved order and protection prevents retry or save-and-attach", async () => {
	const { entry, calls, desk, context, gui } = setup();
	const retries = [];
	entry.offer_attachment_retry = name => retries.push(name);
	calls.write = (frm, action, callback) => {
		desk.model.new_names[frm.doc.name] = "SO-1";
		callback({});
	};
	await entry.save(true);
	assert.deepEqual(retries, ["SO-1"]);
	assert.deepEqual(gui.resets, ["QA"]);
	entry.upload_contract("SO-OLD");
	context.frappe.boot = { aki_amount_protection: { enabled: true } };
	entry.upload_contract("SO-1");
	await entry.save(true);
	assert.deepEqual(retries, ["SO-1"]);
	assert.equal(calls.validations, 1);
});

test("only the Sales Order items grid labels its native CSV buttons", () => {
	const labels = {};
	const context = {
		window: {}, __: key => key,
		frappe: {realtime: {on() {}}, ui: {form: {on() {}}}},
		$: wrapper => {
			assert.equal(wrapper, "items only");
			return { find: selector => ({
				text(label) { labels[selector] = label; return this; },
				attr(key, value) { labels[key] = value; },
			}) };
		},
	};
	vm.runInNewContext(fs.readFileSync(path.join(__dirname, "../sales_order_delivery.js"), "utf8"), context);
	context.label_sales_order_item_import({ fields_dict: {
		items: {grid: {wrapper: "items only"}}, taxes: {grid: {wrapper: "taxes"}},
	} });
	assert.equal(labels[".grid-upload"], "Import Items (CSV)");
	assert.equal(labels[".grid-download"], "Download Items Template (CSV)");
	assert.match(labels.title, /replaces the item rows/);
});

test("only a confirmed native save opens the next draft and retains the company", async () => {
	const { entry, gui, calls, form, desk, forms } = setup();
	await form.save("Submit");
	assert.equal(calls.validations, 0);
	assert.equal(gui.messages.length, 1);

	const response = deferred();
	calls.write = (frm, action, callback) => {
		calls.requests.push({ name: frm.doc.name, action });
		forms.is_saving = true;
		response.promise.then(() => {
			desk.model.new_names[frm.doc.name] = "SO-001";
			forms.is_saving = false;
			callback({});
		});
	};
	const saving = form.save("Save");
	await new Promise(resolve => setImmediate(resolve));
	entry.clear();
	await entry.save();
	assert.equal(gui.confirmations.length, 0);
	assert.deepEqual(calls.requests, [{ name: "new-order", action: "Save" }]);
	response.release();
	await saving;
	assert.deepEqual(gui.saved, ["SO-001"]);
	assert.equal(gui.unreadUpdates, 1);
	assert.deepEqual(gui.resets, ["QA"]);
});

function salesperson_form(customer = "") {
	const handlers = {};
	const requests = [];
	const source = fs.readFileSync(path.join(__dirname, "../sales_order_delivery.js"), "utf8");
	vm.runInNewContext(source, {
		window: {},
		frappe: {
			realtime: { on() {} },
			ui: { form: { on: (_type, events) => Object.assign(handlers, events) } },
			db: { get_value: async () => ({ message: {} }) },
			call: call => {
				assert.match(call.method, /get_customer_default_sales_person$/);
				assert.equal(call.args.fallback_to_current_user, 1);
				const request = deferred();
				requests.push({ ...request, customer: call.args.customer });
				return request.promise;
			},
		},
	});
	const frm = {
		doc: { name: "new-order", docstatus: 0, __islocal: 1, customer, custom_sales_person: "" },
		is_new() { return Boolean(this.doc.__islocal); },
		has_perm: () => true,
		dirty() { this.doc.__unsaved = 1; },
		toggle_display() {},
		async set_value(field, value) {
			if (this.doc[field] === value) return;
			this.doc[field] = value;
			await handlers[field]?.(this);
		},
	};
	return { frm, handlers, requests };
}

test("a customer switch clears the previous automatic value and ignores late defaults", async () => {
	const { frm, requests } = salesperson_form("PRIOR");
	const prior = frm.set_value("customer", "FIRST");
	await Promise.resolve();
	frm.doc.custom_sales_person = "CURRENT";
	frm.doc.custom_aki_default_sales_person = "CURRENT";
	const latest = frm.set_value("customer", "SECOND");
	assert.equal(frm.doc.custom_sales_person, "");
	await new Promise(resolve => setImmediate(resolve));
	assert.deepEqual(requests.map(request => request.customer), ["FIRST", "SECOND"]);
	requests[1].release({ message: "SECOND-OWNER" });
	await latest;
	requests[0].release({ message: "FIRST-OWNER" });
	await prior;
	assert.equal(frm.doc.custom_sales_person, "SECOND-OWNER");
});

test("a reopened draft updates the stored automatic salesperson and keeps a later manual choice", async () => {
	const { frm, handlers, requests } = salesperson_form("FIRST");
	const first = handlers.onload(frm);
	await Promise.resolve();
	requests[0].release({ message: "FIRST-OWNER" });
	await first;
	assert.equal(frm.doc.custom_aki_default_sales_person, "FIRST-OWNER");

	frm.doc = { ...frm.doc, name: "SO-SAVED", __islocal: 0 };
	await handlers.onload(frm);
	const second = frm.set_value("customer", "SECOND");
	assert.equal(frm.doc.custom_sales_person, "");
	assert.equal(frm.doc.custom_aki_default_sales_person, "");
	await new Promise(resolve => setImmediate(resolve));
	requests[1].release({ message: "SECOND-OWNER" });
	await second;
	assert.equal(frm.doc.custom_sales_person, "SECOND-OWNER");
	assert.equal(frm.doc.custom_aki_default_sales_person, "SECOND-OWNER");

	await frm.set_value("custom_sales_person", "CHOSEN");
	assert.equal(frm.doc.custom_aki_default_sales_person, "");
	frm.doc = { ...frm.doc };
	await handlers.onload(frm);
	await frm.set_value("customer", "THIRD");
	assert.equal(requests.length, 2);
	assert.equal(frm.doc.custom_sales_person, "CHOSEN");
});

test("manual business personnel survive pending lookups and customer changes until cleared", async () => {
	const { frm, requests } = salesperson_form();
	const pending = frm.set_value("customer", "FIRST");
	await Promise.resolve();
	await frm.set_value("custom_sales_person", "CHOSEN");
	requests[0].release({ message: "FIRST-OWNER" });
	await pending;
	await frm.set_value("customer", "SECOND");
	assert.equal(requests.length, 1);
	assert.equal(frm.doc.custom_sales_person, "CHOSEN");
	const cleared = frm.set_value("custom_sales_person", "");
	await Promise.resolve();
	assert.equal(requests[1].customer, "SECOND");
	requests[1].release({ message: "ACCOUNT-OWNER" });
	await cleared;
	assert.equal(frm.doc.custom_sales_person, "ACCOUNT-OWNER");
});

test("the Sales Order grid adds model matching to each native item query", () => {
	const handlers = {};
	const source = fs.readFileSync(path.join(__dirname, "../sales_order_delivery.js"), "utf8");
	vm.runInNewContext(source, {
		window: {},
		frappe: {
			realtime: { on() {} },
			ui: { form: { on: (doctype, events) => { handlers[doctype] = events; } } },
		},
	});

	const item_field = {};
	let query_method = "erpnext.controllers.queries.item_query";
	const form = {
		doc: { customer: "Customer A" },
		fields_dict: { items: { grid: { get_field: () => item_field } } },
		cscript: {
			setup_queries() {
				assert.equal(this, form.cscript);
				form.set_query("item_code", "items", () => ({
					query: query_method,
					filters: { customer: form.doc.customer, is_sales_item: 1, has_variants: 0 },
				}));
			},
		},
		set_query(field, table, callback) {
			if (field === "item_code" && table === "items") item_field.get_query = callback;
		},
	};
	handlers["Sales Order"].setup(form);
	form.cscript.setup_queries();
	const sales_order_query = "client_akivision.utils.sales_order_entry.search_sales_order_items";
	assert.equal(item_field.get_query().query, sales_order_query);
	assert.deepEqual(item_field.get_query().filters, { customer: "Customer A", is_sales_item: 1, has_variants: 0 });

	form.doc.customer = "Customer B";
	form.cscript.setup_queries();
	assert.equal(item_field.get_query().query, sales_order_query);
	assert.equal(item_field.get_query().filters.customer, "Customer B");

	query_method = "another_app.item_query";
	form.cscript.setup_queries();
	assert.equal(item_field.get_query().query, query_method);
});
