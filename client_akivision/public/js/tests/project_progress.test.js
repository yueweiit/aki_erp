const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const hint = "Manual completion; business condition checks are disabled.";
const zh = fs.readFileSync(path.join(__dirname, "../../../translations/zh.csv"), "utf8")
	.split(/\r?\n/).find(line => line.startsWith(hint + ",")).slice(hint.length + 1);

function setup(language) {
	const project_handlers = {};
	const context = {
		project_handlers,
		__: value => language === "zh" && value === hint ? zh : value,
		flt: value => Number(value) || 0,
		cint: value => Number(value) || 0,
		frappe: {
			model: {can_read: () => true},
			ui: {form: {on: (doctype, handlers) => {
				if (doctype === "Project") Object.assign(project_handlers, handlers);
			}}},
			throw: message => { throw new Error(message); },
			datetime: {
				str_to_user: value => value,
				get_user_date_fmt: () => "yyyy-mm-dd",
				convert_to_user_tz: (value, format) => {
					assert.equal(format, false);
					return {isValid: () => true, format: pattern => {
						assert.equal(pattern, "YYYY-MM-DD HH:mm:ss");
						return value.slice(0, 19);
					}};
				},
			},
			utils: {
				get_form_link: (doctype, name) => `/desk/${doctype.toLowerCase().replace(/ /g, "-")}/${encodeURIComponent(name)}`,
				escape_html: value => String(value).replace(/[&<>"']/g, char => ({
					"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
				}[char])),
			},
		},
	};
	for (const file of ["project_completion_time.js", "project_progress.js"]) {
		vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", file), "utf8"), context);
	}
	return context;
}

test("disabled-check overview uses the Chinese viewer's language instead of cached English", () => {
	const context = setup("zh");
	const row = {subject: "<node>", weight: 100, business_summary: hint};
	const html = context.build_progress_reference_summary_html([row], false);
	assert.match(html, new RegExp(zh));
	assert(!html.includes(hint));
	assert(html.includes("&lt;node&gt;"));
	assert.equal(row.business_summary, hint);
});

test("disabled-check overview also switches back to English without rewriting saved rows", () => {
	const context = setup("en");
	const row = {weight: 100, business_summary: zh};
	const html = context.build_progress_reference_summary_html([row], false);
	assert(html.includes(hint));
	assert(!html.includes(zh));
	assert.equal(row.business_summary, zh);
});

test("enabled checks show the permission-filtered summary under the subject without a document number", () => {
	const context = setup("zh");
	const row = {subject: "Receipt", business_summary: "PO-001: received 80%", progress_summary: "received 80%"};
	const html = context.build_progress_reference_summary_html([row], true);
	assert.match(html, /data-column="subject">.*Receipt.*client-progress-business.*received 80%.*<\/td>/);
	assert(!html.includes("PO-001"));
	assert(!context.build_progress_reference_summary_html([row], false).includes("received 80%"));
	assert(!context.build_progress_reference_summary_html([{business_summary: "SECRET"}]).includes("SECRET"));
	assert(!html.includes(zh));
});

test("English project statuses stay scoped so the Sales Order List can filter by its stored value", () => {
	const context = setup("en");
	const translations = new Map();
	for (const line of fs.readFileSync(path.join(__dirname, "../../../translations/en.csv"), "utf8").split(/\r?\n/)) {
		const [source, label, scope] = line.split(",");
		translations.set(scope ? source + ":" + scope : source, label);
	}
	context.__ = (key, args, scope) => translations.get(key + ":" + scope) || translations.get(key) || key;
	assert.equal(context.__("已完成"), "已完成");
	assert.equal(context.__("已完成", null, "Project Workbench"), "Completed");
	assert.equal(context.format_progress_status("已完成", {parent: "Project"}), "Completed");
	assert.equal(context.format_progress_status("延期", {parent: "Project Progress Item"}), "Overdue");
	const html = context.build_progress_reference_summary_html([{status: "已完成"}]);
	assert.match(html, /data-column="status"[^>]*>Completed<\/td>/);
});

function template_form(context, rows = []) {
	context.frappe.session = {user: "planner@example.com"};
	context.frappe.show_alert = () => {};
	context.frappe.msgprint = () => {};
	context.render_progress_reference_summary = () => {};
	return {
		doc: {name: "new-project", custom_progress_mode: "业务完成模式", custom_progress_template: "Full Flow", custom_project_progress_items: rows},
		__progress_template: "",
		is_new: () => true,
		clear_table(field) { this.doc[field] = []; },
		add_child(field, row) { this.doc[field].push({...row}); },
		async set_value(values) { Object.assign(this.doc, values); },
		refresh_field() {},
		dirty() { this.changed = true; },
	};
}

function assignee_form() {
	const context = setup("en");
	const row = {responsible_user: "original"};
	const frm = template_form(context, [row]);
	const calls = [], writes = [], warnings = [];
	context.frappe.msgprint = message => warnings.push(message);
	context.frappe.validated = true;
	const control = {
		doc: row, get_model_value: () => row.responsible_user,
		set_input(value) { this.input = value; },
		set_model_value(value) { writes.push(value); row.responsible_user = value; },
		async validate_and_set_in_model(value) {
			if (this.inside_change_event || value === this.get_model_value()) return;
			this.inside_change_event = true;
			const checked = value && await new Promise((resolve, reject) => calls.push({value, resolve, reject}));
			this.inside_change_event = false;
			return this.set_model_value(checked);
		},
	};
	frm.__progress_detail_controls = [control];
	context.track_progress_assignee(frm, control);
	return {context, frm, row, control, calls, writes, warnings};
}

test("a late assignee check cannot overwrite a newer choice and saving waits for the last change", async () => {
	const {context, frm, control, calls, writes} = assignee_form();
	const first = control.validate_and_set_in_model("A");
	assert.equal(control.validate_and_set_in_model("A"), first); // native change and blur
	await new Promise(setImmediate);
	let saved = false;
	const saving = context.project_handlers.before_save(frm).then(() => { saved = true; });
	await new Promise(setImmediate);
	control.validate_and_set_in_model("B");
	control.validate_and_set_in_model("C");
	calls[0].resolve("A");
	await new Promise(setImmediate);
	assert.deepEqual(calls.map(call => call.value), ["A", "C"]);
	assert.deepEqual(writes, []);
	assert(!saved);
	calls[1].resolve("C");
	await saving;
	assert.deepEqual(writes, ["C"]);
	assert.equal(context.pending_progress_assignees(frm).length, 0);
});

test("clearing the assignee or replacing the project or row invalidates an earlier lookup", async () => {
	for (const action of ["clear", "replace", "reload"]) {
		const {frm, control, calls, writes} = assignee_form();
		const pending = control.validate_and_set_in_model("A");
		await new Promise(setImmediate);
		let clearing;
		if (action === "clear") clearing = control.validate_and_set_in_model("");
		if (action === "replace") frm.doc.custom_project_progress_items = [{...control.doc}];
		if (action === "reload") frm.doc = {...frm.doc};
		calls[0].resolve("A");
		await Promise.all([pending, clearing]);
		assert.deepEqual(writes, action === "clear" ? [""] : []);
	}
});

test("a failed or invalid assignee cannot silently clear a previous assignment and can be retried", async () => {
	for (const failure of ["invalid", "network"]) {
		const {context, frm, control, calls, writes, warnings} = assignee_form();
		control.validate_and_set_in_model("unverified");
		const saving = context.project_handlers.before_save(frm);
		await new Promise(setImmediate);
		if (failure === "invalid") calls[0].resolve(undefined);
		else calls[0].reject(new Error("offline"));
		await saving;
		assert.equal(context.frappe.validated, false);
		assert.equal(warnings.length, 1);
		assert.equal(control.input, "original");
		assert.deepEqual(writes, []);
		const retry = control.validate_and_set_in_model("B");
		await new Promise(setImmediate);
		calls[1].resolve("B");
		await retry;
		assert.deepEqual(writes, ["B"]);
	}
});

function template_preview(name = "Full Flow") {
	return {template: name, sequence_mode: "Parallel Within Stage", check_completion_conditions: 0, can_change_completion_conditions: true, items: [
		{subject: "需求确认", progress_category: "Project Initiation", milestone_code: "A", weight: 50},
		{subject: "光学设计", progress_category: "R&D Design", milestone_code: "B", weight: 50},
	]};
}

test("selecting a template prefills every node on an unsaved project without saving", async () => {
	const context = setup("zh"), frm = template_form(context);
	let requests = 0;
	context.frappe.call = async ({args, method}) => {
		assert(method.endsWith("get_progress_template_preview"));
		assert.equal(args.project, null);
		requests++;
		return {message: template_preview()};
	};
	await context.load_progress_template(frm);
	assert.equal(requests, 1);
	assert.deepEqual(frm.doc.custom_project_progress_items.map(row => [row.subject, row.progress_category]), [
		["需求确认", "Project Initiation"], ["光学设计", "R&D Design"],
	]);
	assert(frm.doc.custom_project_progress_items.every(row => !row.responsible_user));
	assert.equal(frm.doc.custom_progress_sequence_mode, "Parallel Within Stage");
	assert.equal(frm.doc.custom_check_progress_conditions, 0);
	assert.equal(frm.changed, true);
	assert.equal(frm.__progress_filling, true);
	assert.equal(frm.__progress_template_loading, false);
	await context.load_progress_template(frm);
	assert.equal(requests, 1);
});

function saved_project_form(context, rows = []) {
	const frm = template_form(context, rows);
	Object.assign(frm.doc, {
		name: "SAVED-PROJECT", docstatus: 0, status: "Open", custom_project_stage: "待处理",
		custom_progress_sequence_mode: "Sequential Nodes", custom_check_progress_conditions: 1,
	});
	frm.__progress_template = frm.doc.custom_progress_template;
	frm.is_new = () => false;
	frm.is_dirty = () => !!frm.changed;
	frm.has_perm = permission => permission === "write";
	return frm;
}

test("opening a saved project with a selected template and no rows fills nodes without changing its settings", async () => {
	const context = setup("en"), frm = saved_project_form(context);
	let requests = 0;
	context.frappe.call = async ({args}) => {
		assert.equal(args.project, "SAVED-PROJECT");
		assert.equal(args.template, "Full Flow");
		assert.equal(args.project_sequence_mode, "Sequential Nodes");
		requests++;
		return {message: {...template_preview(), can_change_completion_conditions: false}};
	};
	frm.set_value = () => assert.fail("opening an existing project must keep its saved settings");
	await context.restore_saved_progress_template(frm);
	assert.equal(requests, 1);
	assert.deepEqual(frm.doc.custom_project_progress_items.map(row => row.subject), ["需求确认", "光学设计"]);
	assert.equal(frm.doc.custom_progress_sequence_mode, "Sequential Nodes");
	assert.equal(frm.doc.custom_check_progress_conditions, 1);
	assert.equal(frm.__progress_template_prefilled, true);
	assert.equal(frm.changed, true);
	await context.restore_saved_progress_template(frm);
	assert.equal(requests, 1);
});

test("automatic restoration skips read-only, already planned, and non-pending projects", async () => {
	const context = setup("en");
	context.frappe.call = () => assert.fail("protected projects should not load a template on open");
	const planned = saved_project_form(context, [{subject: "existing node"}]);
	await context.restore_saved_progress_template(planned);
	planned.doc.custom_project_progress_items = [];
	await context.restore_saved_progress_template(planned);
	for (const stage of ["进行中", "暂停", "已完成", "已取消"]) {
		const frm = saved_project_form(context);
		frm.doc.custom_project_stage = stage;
		await context.restore_saved_progress_template(frm);
	}
	const readOnly = saved_project_form(context);
	readOnly.has_perm = () => false;
	await context.restore_saved_progress_template(readOnly);
});

test("automatic restoration keeps nodes entered while the preview is pending", async () => {
	const context = setup("en"), frm = saved_project_form(context);
	let finish;
	context.frappe.call = () => new Promise(resolve => {finish = resolve;});
	const loading = context.restore_saved_progress_template(frm);
	const manualNode = {subject: "manual node"};
	frm.doc.custom_project_progress_items.push(manualNode);
	finish({message: template_preview()});
	await loading;
	assert.deepEqual(frm.doc.custom_project_progress_items, [manualNode]);
	assert.equal(frm.__progress_template_loading, false);
});

test("a reload can restore the same saved template and discard the prior document's response", async () => {
	const context = setup("en"), frm = saved_project_form(context);
	const responses = [];
	context.frappe.call = () => new Promise(resolve => responses.push(resolve));
	const oldLoad = context.restore_saved_progress_template(frm);
	frm.doc = {...frm.doc, custom_project_progress_items: []};
	const reloaded = context.restore_saved_progress_template(frm);
	assert.equal(responses.length, 2);
	const freshPreview = template_preview();
	freshPreview.items[0].subject = "reloaded node";
	responses[1]({message: freshPreview});
	await reloaded;
	responses[0]({message: template_preview()});
	await oldLoad;
	assert.equal(frm.doc.custom_project_progress_items[0].subject, "reloaded node");
});

test("restoration waits for the latest dates before installing scheduled nodes", async () => {
	const context = setup("en"), frm = saved_project_form(context);
	Object.assign(frm.doc, {expected_start_date: "2027-01-01", expected_end_date: "2027-01-31"});
	const requests = [];
	context.frappe.call = ({args}) => new Promise(resolve => requests.push({args, resolve}));
	const loading = context.restore_saved_progress_template(frm);
	Object.assign(frm.doc, {expected_start_date: "2027-02-01", expected_end_date: "2027-02-28"});
	await context.project_handlers.expected_start_date(frm);
	await context.project_handlers.expected_end_date(frm);
	const respond = ({args, resolve}) => resolve({message: {...template_preview(), items: [{
		subject: "Scheduled", source_template_item: "source",
		expected_start_date: args.expected_start_date, expected_end_date: args.expected_end_date,
	}]}});
	respond(requests[0]);
	await new Promise(resolve => setImmediate(resolve));
	assert.equal(requests.length, 2);
	assert.deepEqual(frm.doc.custom_project_progress_items, []);
	await assert.rejects(context.project_handlers.before_save(frm), /finish loading/);
	respond(requests[1]);
	await loading;
	await context.project_handlers.before_save(frm);
	assert.equal(frm.doc.custom_project_progress_items[0].expected_start_date, "2027-02-01");
	assert.equal(frm.doc.custom_project_progress_items[0].expected_end_date, "2027-02-28");
	assert.equal(requests.length, 2);
});

test("restoration leaves the project and template selection intact when its sequencing is incompatible", async () => {
	const context = setup("en"), frm = saved_project_form(context);
	frm.doc.custom_progress_sequence_mode = "Parallel Within Stage";
	const warnings = [];
	context.frappe.msgprint = message => warnings.push(message);
	context.frappe.call = async ({args}) => {
		assert.equal(args.project_sequence_mode, "Parallel Within Stage");
		return {message: {sequence_error: "Select a business stage for node Draft.", items: []}};
	};
	await context.restore_saved_progress_template(frm);
	assert.deepEqual(frm.doc.custom_project_progress_items, []);
	assert.equal(frm.doc.custom_progress_template, "Full Flow");
	assert.equal(frm.doc.custom_progress_sequence_mode, "Parallel Within Stage");
	assert.equal(frm.doc.custom_check_progress_conditions, 1);
	assert.equal(frm.changed, undefined);
	assert.match(warnings[0], /Review the project sequencing/);
	assert.equal(frm.__progress_template_loading, false);
});

test("switching back to a saved template reloads its missing nodes before saving", async () => {
	const context = setup("en"), frm = saved_project_form(context);
	const requests = [];
	context.frappe.call = ({args}) => new Promise(resolve => requests.push({args, resolve}));
	const opening = context.restore_saved_progress_template(frm);
	frm.doc.custom_progress_template = "Other Flow";
	const switching = context.project_handlers.custom_progress_template(frm);
	frm.doc.custom_progress_template = "Full Flow";
	const returning = context.project_handlers.custom_progress_template(frm);
	assert.deepEqual(requests.map(({args}) => args.template), ["Full Flow", "Other Flow", "Full Flow"]);
	requests[0].resolve({message: template_preview()});
	requests[1].resolve({message: template_preview("Other Flow")});
	await Promise.all([opening, switching]);
	assert.deepEqual(frm.doc.custom_project_progress_items, []);
	await assert.rejects(context.project_handlers.before_save(frm), /finish loading/);
	requests[2].resolve({message: template_preview()});
	await returning;
	await context.project_handlers.before_save(frm);
	assert.equal(frm.doc.custom_project_progress_items.length, 2);
	assert.equal(frm.doc.custom_progress_template, "Full Flow");
	assert.equal(frm.doc.custom_progress_sequence_mode, "Sequential Nodes");
	assert.equal(frm.doc.custom_check_progress_conditions, 1);
});

test("cancelling a replacement or failing to load preserves existing details and the previous template", async () => {
	for (const fail of [false, true]) {
		const context = setup("en"), rows = [{subject: "custom", remarks: "keep this", status: "待开始"}];
		const frm = template_form(context, rows);
		frm.__progress_template = "Old Template";
		context.frappe.call = async () => {
			if (fail) throw new Error("template unavailable");
			return {message: template_preview()};
		};
		context.frappe.confirm = (message, yes, no) => no();
		if (fail) await assert.rejects(context.load_progress_template(frm), /template unavailable/);
		else await context.load_progress_template(frm);
		assert.equal(frm.doc.custom_project_progress_items, rows);
		assert.equal(rows[0].remarks, "keep this");
		assert.equal(frm.doc.custom_progress_template, "Old Template");
		assert.equal(frm.changed, undefined);
		assert.equal(frm.__progress_template_loading, false);
	}
});

test("started and linked nodes cannot be replaced through the template field", async () => {
	for (const row of [{status: "进行中"}, {status: "待开始", reference_name: "PO-001"}]) {
		const context = setup("en"), frm = template_form(context, [row]);
		frm.__progress_template = "Old Template";
		context.frappe.call = () => assert.fail("must not fetch a template for protected nodes");
		await context.load_progress_template(frm);
		assert.equal(frm.doc.custom_progress_template, "Old Template");
		assert.equal(frm.doc.custom_project_progress_items[0], row);
	}
});

test("rapid template changes discard older responses and keep the newest selection", async () => {
	const context = setup("en"), frm = template_form(context);
	const pending = new Map();
	context.frappe.call = ({args}) => new Promise(resolve => pending.set(args.template, resolve));
	const first = context.load_progress_template(frm);
	frm.doc.custom_progress_template = "New Flow";
	const second = context.load_progress_template(frm);
	const newest = template_preview("New Flow");
	newest.items[0].subject = "newest node";
	pending.get("New Flow")({message: newest});
	await second;
	pending.get("Full Flow")({message: template_preview()});
	await first;
	assert.equal(frm.doc.custom_project_progress_items[0].subject, "newest node");
	assert.equal(frm.doc.custom_progress_template, "New Flow");
	assert.equal(frm.__progress_template, "New Flow");
});

test("entering project dates fills only missing template dates", async () => {
	const context = setup("en"), rows = [
		{doctype: "Project Progress Item", name: "one", source_template_item: "source-1", expected_end_date: "2027-03-20"},
		{doctype: "Project Progress Item", name: "two", source_template_item: "source-2"},
	];
	const frm = template_form(context, rows);
	frm.__progress_template_prefilled = true;
	Object.assign(frm.doc, {expected_start_date: "2027-03-01", expected_end_date: "2027-03-31"});
	context.frappe.call = async () => ({message: {items: rows.map(row => ({source_template_item: row.source_template_item,
		expected_start_date: "2027-03-01", expected_end_date: "2027-03-31"}))}});
	context.frappe.model = {set_value: async (doctype, name, field, value) => { rows.find(row => row.name === name)[field] = value; }};
	await context.fill_missing_progress_dates(frm);
	assert.equal(rows[0].expected_end_date, "2027-03-20");
	assert.equal(rows[0].expected_start_date, "2027-03-01");
	assert.equal(rows[1].expected_end_date, "2027-03-31");
});

test("changing project dates does not reschedule existing saved or linked nodes", async () => {
	const context = setup("en"), row = {source_template_item: "old-source", reference_name: "PO-001"};
	const frm = template_form(context, [row]);
	Object.assign(frm.doc, {expected_start_date: "2027-03-01", expected_end_date: "2027-03-31"});
	context.frappe.call = () => assert.fail("existing project planning must not request template replacement");
	await context.fill_missing_progress_dates(frm);
	assert.equal(row.expected_start_date, undefined);
});

test("grouped filling leaves stage and subject as text and exposes only planning inputs", () => {
	const context = setup("zh");
	const rows = [
		{subject: "<one>", progress_category: "Project Initiation", remarks: "<note>"},
		{subject: "two", progress_category: "Project Initiation"},
	];
	const html = context.build_progress_reference_summary_html(rows, true, true, true);
	assert(!html.includes("rowspan"));
	assert.equal((html.match(/scope="col"/g) || []).length, 8);
	assert.match(html, /Planned Finish<\/th><th scope="col">Actual Start Time<\/th><th scope="col">Actual Completion Time<\/th><th scope="col">状态/);
	assert(!html.includes("data-progress-jump"));
	assert(!html.includes("data-progress-group"));
	assert(html.includes("Project Initiation (2)"));
	assert(html.includes("&lt;one&gt;"));
	assert(!html.includes('data-progress-field="subject"'));
	assert(!html.includes('data-progress-field="progress_category"'));
	assert(!html.includes('"weight"'));
	assert.equal((html.match(/data-progress-field=/g) || []).length, 8);
	const readonly = context.build_progress_reference_summary_html(rows, true, false, false);
	assert(!readonly.includes("data-fill-progress"));
	assert(!readonly.includes("data-edit-progress"));
	assert(!readonly.includes('"weight"'));
	assert(readonly.includes("&lt;note&gt;"));
});

test("stage navigation keeps later-stage edits bound to their original row", () => {
	const context = setup("en");
	const rows = [
		{subject: "Requirements", progress_category: "Project Initiation"},
		{subject: "Review", progress_category: "Project Initiation"},
		{subject: "Shipment", progress_category: "Project & Closure"},
		{subject: "Ad hoc task"},
	];
	const initial = context.build_progress_reference_summary_html(rows, true, true, true);
	assert.match(initial, /data-progress-stage="Project Initiation"\s+aria-pressed="true"/);
	assert.match(initial, /Project Initiation \(2\)/);
	assert(!initial.includes("Shipment"));

	const closure = context.build_progress_reference_summary_html(rows, true, true, true, "Project & Closure");
	assert.match(closure, /data-progress-stage="Project &amp; Closure"\s+aria-pressed="true"/);
	assert(closure.includes("Shipment"));
	assert(!closure.includes("Requirements"));
	assert(closure.includes('data-progress-index="2" data-progress-field="responsible_user"'));
	assert(closure.includes('data-progress-index="2" data-progress-field="remarks"'));

	const ungrouped = context.build_progress_reference_summary_html(rows, true, false, true, "");
	assert(ungrouped.includes("Ad hoc task"));
	assert(!ungrouped.includes("Shipment"));
	const all = context.build_progress_reference_summary_html(rows, true, false, true, null);
	assert.match(all, /data-progress-all-stages\s+aria-pressed="true"/);
	assert.equal((all.match(/data-progress-row=/g) || []).length, rows.length);
	assert.equal((all.match(/data-progress-group=/g) || []).length, 3);
	assert.match(all, /<option value="2">Project &amp; Closure<\/option>/);
	assert.match(all, /<option value="3">No Stage<\/option>/);
	assert.match(all, /data-progress-group="2">Project &amp; Closure/);
	assert(!closure.includes("data-progress-jump"));
});

test("the first incomplete row sets the stage, including repeated subjects and an ungrouped row", () => {
	const context = setup("zh");
	const rows = [
		{subject: "QA", progress_category: "A", status: "已完成"},
		{subject: "QA", progress_category: "B", status: "进行中"},
		{subject: "QA", status: "待开始"},
	];
	const display = stage => context.build_progress_reference_summary_html(rows, true, false, true, stage);
	assert.match(display(), /data-progress-stage="B"\s+aria-pressed="true"/);
	assert.match(display("removed"), /data-progress-stage="B"\s+aria-pressed="true"/);
	assert.match(display("A"), /data-progress-stage="A"\s+aria-pressed="true"/);
	assert.match(display(null), /data-progress-all-stages\s+aria-pressed="true"/);
	rows[1].status = "已完成";
	assert.match(display(), /data-progress-stage=""\s+aria-pressed="true"/);
	rows[2].status = "已完成";
	assert.match(display(), /data-progress-all-stages\s+aria-pressed="true"/);
});

test("manual view choices survive first save and refresh, but don't follow another template or project", () => {
	const context = setup("zh");
	const frm = template_form(context);
	context.sync_progress_view(frm);
	frm.__progress_stage_filter = "R&D Design";
	frm.__progress_settings_open = true;
	frm.__progress_filling = true;
	context.frappe.model.new_names = {[frm.doc.name]: "PROJ-1"};
	frm.doc.name = "PROJ-1";
	context.sync_progress_view(frm);
	assert.equal(frm.__progress_stage_filter, "R&D Design");
	assert.equal(frm.__progress_settings_open, true);
	frm.__progress_stage_filter = null;
	context.sync_progress_view(frm);
	assert.equal(frm.__progress_stage_filter, null);
	frm.doc.custom_progress_template = "New Flow";
	context.sync_progress_view(frm);
	assert.equal(frm.__progress_stage_filter, undefined);
	frm.__progress_stage_filter = "Project Initiation";
	frm.doc.name = "PROJ-2";
	context.sync_progress_view(frm);
	assert.equal(frm.__progress_stage_filter, undefined);
	assert.equal(frm.__progress_settings_open, undefined);
	assert.equal(frm.__progress_filling, false);
});

test("replacing nodes from the same template resets the stage only after a successful response", () => {
	const context = setup("en");
	const frm = template_form(context);
	context.sync_progress_view(frm);
	frm.__progress_stage_filter = "R&D Design";
	frm.reload_doc = () => context.sync_progress_view(frm);
	context.frappe.call = options => options.callback;
	const callback = context.invoke_progress(frm, "apply_progress_template", {mode: "replace_unlinked"});
	assert.equal(frm.__progress_stage_filter, "R&D Design");
	callback();
	assert.equal(frm.__progress_stage_filter, undefined);
});

test("invalid weights open configuration before save, while valid fractional weights keep their precision", async () => {
	const context = setup("en");
	const rows = Array.from({length: 38}, () => ({weight: 100 / 38}));
	const frm = template_form(context, rows);
	Object.assign(frm, {
		fields_dict: {custom_project_progress_items: {get_status: () => "Write"}},
		__progress_filling: true, has_perm: () => true, scroll_to_field(name) { this.scrolled = name; },
	});
	frm.doc.docstatus = 0;
	await context.project_handlers.before_save(frm);
	assert(frm.__progress_filling);
	for (const value of [null, 0, -1, "invalid", 5]) {
		rows[33].weight = value;
		frm.__progress_editing = false;
		await assert.rejects(context.project_handlers.before_save(frm), value === 5 ? /total 100%/ : /greater than zero/);
		assert.equal(frm.scrolled, "custom_project_progress_items");
		assert(!frm.__progress_filling && frm.__progress_editing);
	}
	assert(!context.progress_weight_error([{weight: 99.995}]));
	assert(!context.progress_weight_error([]));
	frm.read_only = true;
	frm.__progress_editing = false;
	await context.project_handlers.before_save(frm);
	assert(!frm.__progress_editing);
});

test("weight sums include both ends of the 0.01 percentage-point tolerance", () => {
	const context = setup("en");
	for (const weights of [[21.38, 38.14, 32.17, 8.3], [99.99], [100.01]]) {
		assert(!context.progress_weight_error(weights.map(weight => ({weight}))));
	}
	for (const weight of [99.989999999, 100.010000001]) {
		assert.match(context.progress_weight_error([{weight}]), /total 100%/);
	}
});

test("manual completion is explained once and actual seconds are always read-only with no empty expanders", () => {
	const context = setup("zh");
	const rows = Array.from({length: 38}, (_, i) => ({
		name: "node-" + i, progress_category: "stage-" + Math.floor(i / 5),
		business_summary: hint, actual_started_on: "2027-01-01 14:30:55.000000", actual_completed_on: "2027-01-02 11:23:37.295000",
	}));
	const html = context.build_progress_reference_summary_html(rows, false, true, true, null);
	assert.equal(html.split(zh).length - 1, 1);
	assert(!html.includes(hint));
	assert.equal(html.match(/data-progress-row=/g).length, 38);
	assert.equal(html.match(/data-progress-group=/g).length, 8);
	assert(!/data-progress-toggle=|client-progress-detail|client-progress-business/.test(html));
	assert.equal(html.match(/colspan="8"/g).length, 9);
	assert.equal(html.match(/data-column="actual_completed_on"[^>]*>2027-01-02 11:23:37<\/td>/g).length, 38);
	assert.equal(html.match(/data-column="actual_started_on"[^>]*>2027-01-01 14:30:55<\/td>/g).length, 38);
	assert(!html.includes('data-progress-field="actual_'));
	assert.equal(html.match(/data-progress-field=/g).length, 38 * 4);
});

test("legacy summary responses preserve start time while explicit null clears it", () => {
	const context = setup("en");
	const saved = {actual_started_on: "2027-01-01 14:30:55"};
	const display = response => context.build_progress_reference_summary_html([{...saved, ...context.progress_reference_state(response)}]);
	assert.match(display({}), /2027-01-01 14:30:55/);
	assert.match(display({actual_started_on: null}), /data-column="actual_started_on"[^>]*>—<\/td>/);
	assert.match(display({actual_started_on: "2027-01-01 15:31:58"}), /2027-01-01 15:31:58/);
	assert.equal(saved.actual_started_on, "2027-01-01 14:30:55");
});

test("completion times use the viewer's date and time zone without changing planned dates", () => {
	const context = setup("en");
	context.frappe.datetime.get_user_date_fmt = () => "dd/mm/yyyy";
	context.frappe.datetime.convert_to_user_tz = (value, format) => {
		assert.equal(format, false);
		assert.equal(value, "2027-01-02 01:02:03");
		return {isValid: () => true, format(pattern) {
			assert.equal(pattern, "DD/MM/YYYY HH:mm:ss");
			return "01/01/2027 17:02:03";
		}};
	};
	const html = context.build_progress_reference_summary_html([
		{expected_end_date: "2027-01-03", actual_completed_on: "2027-01-02 01:02:03"},
		{actual_completed_on: null},
	]);
	assert.match(html, /2027-01-03<\/td>/);
	assert.match(html, /data-column="actual_completed_on"[^>]*>01\/01\/2027 17:02:03<\/td>/);
	assert.match(html, /data-column="actual_completed_on"[^>]*>—<\/td>/);
});

test("only server-visible documents are counted, escaped and linked, including during filling", () => {
	const context = setup("en");
	const rows = [{name: 'key"1', subject: "Order", progress_summary: "<description>",
		reference_name: "HIDDEN", reference_count: 7, references: [
			{reference_doctype: "Sales Order", reference_name: "SO/1", doctype_label: "<label>", progress_summary: "20%"},
			{reference_doctype: "Work Order", reference_name: 'WO"<2>', progress_summary: "<80%>"},
		]}, {name: "other", reference_name: "SECRET"}];
	const html = context.build_progress_reference_summary_html(rows, true, true, true, null, false, new Set(['key"1']));
	assert.match(html, /data-progress-toggle="key&quot;1"\s+aria-expanded="true"/);
	assert.match(html, /aria-controls="client-progress-details-0"/);
	assert(!html.includes("client-progress-details-1"));
	assert.equal(html.match(/data-progress-toggle=/g).length, 1);
	const detail = html.match(/<tr class="client-progress-detail"[\s\S]+?<\/tr>/)[0];
	assert.match(detail, /colspan="8"[\s\S]*<dt>Linked Documents<\/dt>/);
	assert(!/description|Actual Completion Time|Progress Details/.test(detail));
	assert.match(detail, /SO\/1<\/a><span[^>]+>20%<\/span><\/div>/);
	assert.match(detail, /WO&quot;&lt;2&gt;<\/a><span[^>]+>&lt;80%&gt;<\/span><\/div>/);
	assert(!html.split(detail)[0].includes("20%"));
	assert.match(context.build_progress_reference_summary_html(rows, false), /text-muted" hidden>20%/);
	assert.equal(html.match(/class="client-progress-badge"/g).length, 1);
	assert.match(html, /Linked Documents <\/span>2<\/span>/);
	assert.match(html, /href="\/desk\/sales-order\/SO%2F1"/);
	assert(html.includes("&lt;label&gt; SO/1"));
	assert(html.includes("WO&quot;&lt;2&gt;"));
	assert(html.includes("&lt;description&gt;"));
	assert(!/HIDDEN|SECRET/.test(html));
});

test("read-only and empty overviews cannot expose inputs or an unusable jump menu", () => {
	const context = setup("en");
	const rows = [{subject: "one", status: "已完成"}, {subject: "two", status: "进行中"}];
	for (const result of [rows, []]) {
		const html = context.build_progress_reference_summary_html(result, false, true, false, null);
		assert(!/data-fill-progress|data-edit-progress|data-progress-field|data-progress-jump/.test(html));
		assert(!html.includes("data-progress-toggle="));
		assert.equal((html.match(/<td data-column="actual_completed_on"/g) || []).length, result.length);
		if (!result.length) assert(!html.includes("<table") && html.includes("No progress nodes configured."));
		if (!result.length) assert(!html.includes(hint));
	}
});

test("project dates entered while a template is loading still schedule the newly loaded nodes", async () => {
	const context = setup("en"), frm = template_form(context);
	const preview = template_preview();
	preview.items.forEach((row, index) => { row.source_template_item = `source-${index}`; });
	let completeFirstRequest;
	context.frappe.call = ({args}) => {
		if (!args.expected_start_date) return new Promise(resolve => { completeFirstRequest = resolve; });
		return Promise.resolve({message: {items: preview.items.map(row => ({...row,
			expected_start_date: args.expected_start_date, expected_end_date: args.expected_end_date}))}});
	};
	const add = frm.add_child;
	frm.add_child = function(field, row) {
		add.call(this, field, {...row, doctype: "Project Progress Item", name: row.milestone_code});
	};
	context.frappe.model = {set_value: async (doctype, name, field, value) => {
		frm.doc.custom_project_progress_items.find(row => row.name === name)[field] = value;
	}};
	const loading = context.load_progress_template(frm);
	Object.assign(frm.doc, {expected_start_date: "2027-04-01", expected_end_date: "2027-04-30"});
	completeFirstRequest({message: preview});
	await loading;
	assert(frm.doc.custom_project_progress_items.every(row => row.expected_end_date === "2027-04-30"));
});

test("replacing an unsaved project's template also adopts the final sequencing and checks", async () => {
	const context = setup("en"), frm = template_form(context);
	context.frappe.call = async () => ({message: template_preview()});
	await context.load_progress_template(frm);
	const sequential = {...template_preview("Sequential"), sequence_mode: "Sequential Nodes", check_completion_conditions: 1,
		items: [{subject: "Sequential activity", milestone_code: "S", weight: 100, progress_category: ""}]};
	context.frappe.call = async () => ({message: sequential});
	context.frappe.confirm = (message, yes) => yes();
	frm.doc.custom_progress_template = "Sequential";
	await context.load_progress_template(frm);
	assert.equal(frm.doc.custom_project_progress_items[0].subject, "Sequential activity");
	assert.equal(frm.doc.custom_progress_sequence_mode, "Sequential Nodes");
	assert.equal(frm.doc.custom_check_progress_conditions, 1);
});

test("a saved project's protected completion checks are rejected before replacing any nodes", async () => {
	const context = setup("en"), rows = [{subject: "keep", remarks: "entered details", status: "待开始"}];
	const frm = template_form(context, rows);
	frm.is_new = () => false;
	frm.__progress_template = "Old";
	Object.assign(frm.doc, {custom_check_progress_conditions: 1, custom_progress_sequence_mode: "Sequential Nodes"});
	context.frappe.call = async () => ({message: {...template_preview(), can_change_completion_conditions: false}});
	context.frappe.confirm = () => assert.fail("permission must be checked before confirming replacement");
	await context.load_progress_template(frm);
	assert.equal(frm.doc.custom_project_progress_items, rows);
	assert.equal(frm.doc.custom_progress_template, "Old");
	assert.equal(frm.doc.custom_check_progress_conditions, 1);
	assert.equal(frm.changed, undefined);
});

test("authorized replacement of a saved project's template updates both sequencing and checks", async () => {
	const context = setup("en"), frm = template_form(context, [{subject: "old", status: "待开始"}]);
	frm.is_new = () => false;
	frm.__progress_template = "Old";
	Object.assign(frm.doc, {custom_check_progress_conditions: 0, custom_progress_sequence_mode: "Parallel Within Stage"});
	context.frappe.call = async () => ({message: {...template_preview(), sequence_mode: "Sequential Nodes", check_completion_conditions: 1}});
	context.frappe.confirm = (message, yes) => yes();
	await context.load_progress_template(frm);
	assert.equal(frm.doc.custom_check_progress_conditions, 1);
	assert.equal(frm.doc.custom_progress_sequence_mode, "Sequential Nodes");
});

test("users without check-change permission may replace nodes when the check policy stays the same", async () => {
	const context = setup("en"), frm = template_form(context, [{subject: "old", status: "待开始"}]);
	frm.is_new = () => false;
	frm.__progress_template = "Old";
	frm.doc.custom_check_progress_conditions = 0;
	context.frappe.call = async () => ({message: {...template_preview(), can_change_completion_conditions: false}});
	context.frappe.confirm = (message, yes) => yes();
	await context.load_progress_template(frm);
	assert.equal(frm.doc.custom_project_progress_items[0].subject, "需求确认");
	assert.equal(frm.doc.custom_progress_template, "Full Flow");
	assert.equal(frm.doc.custom_check_progress_conditions, 0);
});

test("switching back to the applied template immediately allows saving despite a pending request", async () => {
	const context = setup("en"), row = {subject: "Original", remarks: "keep"}, frm = template_form(context, [row]);
	frm.__progress_template = "Original";
	let finish;
	context.frappe.call = () => new Promise(resolve => { finish = resolve; });
	const loading = context.load_progress_template(frm);
	assert.equal(frm.__progress_template_loading, true);
	frm.doc.custom_progress_template = "Original";
	await context.load_progress_template(frm);
	assert.equal(frm.__progress_template_loading, false);
	await context.project_handlers.before_save(frm);
	finish({message: template_preview()});
	await loading;
	assert.equal(frm.doc.custom_project_progress_items[0], row);
	assert.equal(frm.doc.custom_progress_template, "Original");
});

test("a discarded template request cannot surface an error or unlock a newer request", async () => {
	const context = setup("en"), frm = template_form(context);
	frm.__progress_template = "Original";
	const pending = new Map();
	context.frappe.call = ({args}) => new Promise((resolve, reject) => pending.set(args.template, {resolve, reject}));
	const first = context.load_progress_template(frm);
	frm.doc.custom_progress_template = "Latest";
	const latest = context.load_progress_template(frm);
	pending.get("Full Flow").reject(new Error("stale response"));
	await first;
	assert.equal(frm.__progress_template_loading, true);
	pending.get("Latest").resolve({message: template_preview("Latest")});
	await latest;
	assert.equal(frm.doc.custom_progress_template, "Latest");
	assert.equal(frm.__progress_template_loading, false);
});

function scheduled_form(context) {
	const row = {doctype: "Project Progress Item", name: "node", source_template_item: "source", expected_end_date: "2027-01-10"};
	const frm = template_form(context, [row]);
	frm.__progress_template_prefilled = true;
	Object.assign(frm.doc, {name: "SAVED-PROJECT", expected_start_date: "2027-01-01", expected_end_date: "2027-01-31"});
	frm.is_new = () => false;
	context.frappe.model = {set_value: async (doctype, name, field, value) => {row[field] = value; frm.dirty();}};
	return {frm, row};
}

function scheduled_preview(start = "2027-01-01") {
	return {message: {items: [{source_template_item: "source", expected_start_date: start, expected_end_date: "2027-01-31"}]}};
}

test("before_save waits for date filling so the saved snapshot includes every generated date", async () => {
	const context = setup("en"), {frm, row} = scheduled_form(context);
	let finish, requests = 0, saved = false;
	context.frappe.call = () => {requests++; return new Promise(resolve => {finish = resolve;});};
	const filling = context.fill_missing_progress_dates(frm);
	const saving = context.project_handlers.before_save(frm).then(() => {saved = true; assert.equal(row.expected_start_date, "2027-01-01");});
	await Promise.resolve();
	assert.equal(saved, false);
	assert.equal(requests, 1);
	finish(scheduled_preview());
	await Promise.all([filling, saving]);
	context.project_handlers.after_save(frm);
	assert.equal(frm.__progress_template_prefilled, false);
	assert.equal(row.expected_end_date, "2027-01-10");
});

test("a date response arriving after save cannot modify the project or mark it dirty", async () => {
	const context = setup("en"), {frm, row} = scheduled_form(context);
	let finish;
	context.frappe.call = () => new Promise(resolve => {finish = resolve;});
	const filling = context.fill_missing_progress_dates(frm);
	context.project_handlers.after_save(frm);
	finish(scheduled_preview());
	await filling;
	assert.equal(row.expected_start_date, undefined);
	assert.equal(frm.changed, undefined);
});

test("failed date filling blocks save and a subsequent retry can complete", async () => {
	const context = setup("en"), {frm, row} = scheduled_form(context);
	context.frappe.call = async () => {throw new Error("date preview unavailable");};
	await assert.rejects(context.project_handlers.before_save(frm), /date preview unavailable/);
	assert.equal(frm.__progress_date_fill, null);
	context.frappe.call = async () => scheduled_preview();
	await context.project_handlers.before_save(frm);
	assert.equal(row.expected_start_date, "2027-01-01");
});

test("before_save follows the latest date request and ignores out-of-order responses", async () => {
	const context = setup("en"), {frm, row} = scheduled_form(context);
	const pending = new Map();
	context.frappe.call = ({args}) => new Promise(resolve => pending.set(args.expected_start_date, resolve));
	const first = context.fill_missing_progress_dates(frm);
	frm.doc.expected_start_date = "2027-01-02";
	const latest = context.fill_missing_progress_dates(frm);
	const saving = context.project_handlers.before_save(frm);
	pending.get("2027-01-02")(scheduled_preview("2027-01-02"));
	await Promise.all([latest, saving]);
	context.project_handlers.after_save(frm);
	pending.get("2027-01-01")(scheduled_preview("2027-01-01"));
	await first;
	assert.equal(row.expected_start_date, "2027-01-02");
	assert.equal(frm.__progress_date_fill, null);
});
