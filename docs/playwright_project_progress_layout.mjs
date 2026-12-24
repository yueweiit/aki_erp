import assert from "node:assert/strict";

// Use an authenticated test Desk page. The caller opens Project > Process Progress.
// Never save or replace a user's project from this layout test.
const section = page => page.locator(".client-progress-reference-summary:visible");

async function checkLayout(root, count) {
	const result = await root.evaluate(el => {
		const table = el.querySelector("table");
		const rows = table.querySelectorAll("[data-progress-row]");
		const row = rows[0];
		const fields = row.querySelectorAll("[data-progress-field]");
		const available = el.clientWidth;
		// Native inputs and resizable textareas have different heights within a row.
		const tops = [...fields].map(field => field.getBoundingClientRect().top).sort((a, b) => a - b);
		const levels = tops.filter((top, index) => !index || top - tops[index - 1] > 10);
		return {
			available, rows: rows.length, levels: levels.length,
			actual: table.querySelectorAll('td[data-column="actual_completed_on"]').length,
			start: table.querySelectorAll('td[data-column="actual_started_on"]').length,
			editableTime: !!table.querySelector('[data-progress-field^="actual_"]'),
			weight: !!table.querySelector('[data-column="weight"], [data-progress-field="weight"]'),
			clipped: [...el.querySelectorAll('[data-progress-field^="expected_"] input')].some(input =>
				input.scrollWidth > input.clientWidth + 1),
			overflow: [el.closest(".section-body"), el, table, table.tBodies[0], ...rows].some(node =>
				node.scrollWidth > node.clientWidth + 1 ||
				["scroll", "auto"].includes(getComputedStyle(node).overflowY)),
		};
	});
	assert.equal(result.rows, count);
	assert.equal(result.actual, count);
	assert.equal(result.start, count);
	assert(!result.weight);
	assert(!result.editableTime);
	assert(!result.overflow, "Unexpected inner scrolling at " + result.available);
	assert(!result.clipped, "A date is clipped at " + result.available);
	if (result.available < 600) assert(result.levels >= 3, "Expected a node card");
	else assert.equal(result.levels, result.available >= 1000 ? 1 : 2);
}

// Start on a new project with the standard 8-stage template loaded and planned dates filled.
export async function verifyProjectProgressLayout(page) {
	const root = section(page);
	assert(await page.evaluate(() => cur_frm.is_new() && cur_frm.__progress_filling &&
		cur_frm.doc.custom_project_progress_items.length === 38 &&
		cur_frm.doc.custom_project_progress_items.every(row => row.expected_end_date)));
	const original = page.viewportSize();
	const expanded = await page.evaluate(() => frappe.app.sidebar.sidebar_expanded);
	const stages = root.locator("[data-progress-stage]");
	const row = index => root.locator('[data-progress-row="' + index + '"]');
	const jump = root.locator("[data-progress-jump]");
	const resize = async (width, height, open) => {
		await page.setViewportSize({width, height});
		await page.evaluate(show => show ? frappe.app.sidebar.open() : frappe.app.sidebar.close(), open);
		await root.evaluate(async el => {
			await Promise.all(el.closest(".main-section").getAnimations().map(a => a.finished));
			await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
		});
	};
	try {
		assert.equal(await stages.count(), 8);
		const settings = page.locator("[data-progress-settings]:visible");
		assert.equal(await settings.getAttribute("aria-expanded"), "false");
		await settings.click();
		await page.locator('.client-progress-settings input[data-fieldname="custom_progress_template"]:visible').waitFor();
		await settings.click();
		await resize(390, 550, false);
		const collection = await page.evaluate(async () => {
			const {collect_progress, subject, message} = cur_frm.doc;
			await cur_frm.set_value("collect_progress", 1);
			cur_frm.scroll_to_field("subject", false);
			frappe.msgprint("QA missing required setting");
			return {collect_progress, subject, message};
		});
		const warning = page.locator(".msgprint-dialog:visible");
		await page.waitForFunction(() => frappe.msg_dialog?.display);
		await page.keyboard.press("Escape");
		await warning.waitFor({state: "hidden"});
		await page.waitForFunction(() => {
			const input = cur_frm.get_field("subject").$input[0];
			const rect = input.getBoundingClientRect();
			return rect.height > 0 && rect.top >= 0 && rect.bottom <= innerHeight;
		});
		assert.equal(await settings.getAttribute("aria-expanded"), "true");
		await page.evaluate(values => cur_frm.set_value(values), collection);
		await settings.click();
		assert.equal(await root.locator(".client-progress-manual").count(), 1);
		await resize(320, 800, false);
		await checkLayout(root, 4);
		await resize(1366, 768, true);
		await checkLayout(root, 4);
		const first = row(0).locator("textarea");
		const originalInput = await first.elementHandle();
		await first.fill("Stage 1");
		assert.equal(await root.locator("[data-progress-toggle], .client-progress-detail, .client-progress-badge").count(), 0);
		assert.equal(await row(0).locator('[data-column="actual_completed_on"]').innerText(), "—");
		assert.equal(await root.locator('th[scope="col"]').count(), 8);
		await row(0).locator('[data-column="subject"]').click();
		assert(await originalInput.evaluate(el => el.isConnected && el.value === "Stage 1"));
		await stages.nth(1).click();
		await checkLayout(root, 6);
		await row(4).locator("textarea").fill("Stage 2");
		await root.locator("[data-progress-all-stages]").click();
		assert.equal(await root.locator("[data-progress-group]").count(), 8);
		assert.equal(await root.locator("[data-progress-field]").count(), 38 * 4);
		const input = await row(10).locator("textarea").elementHandle();
		for (const viewport of [[1920, 1080, true], [1366, 768, false], [1060, 820, true], [820, 1024, false], [390, 844, false], [320, 800, false]]) {
			await resize(...viewport);
			await checkLayout(root, 38);
			await jump.selectOption("10");
			assert(await root.evaluate(el => {
				const head = el.querySelector("thead").getBoundingClientRect();
				const group = el.querySelector('[data-progress-group="10"]').getBoundingClientRect();
				const field = el.querySelector('[data-progress-row="10"] textarea').getBoundingClientRect();
				return head.top >= el.closest(".page-container").querySelector(".page-head").getBoundingClientRect().bottom - 1 &&
					group.top >= head.bottom && field.top > head.bottom && field.top < innerHeight;
			}), "Jump target covered at " + viewport[0]);
			assert(await input.evaluate(el => el.isConnected));
		}
		await row(10).locator("textarea").fill("Stage 3");
		await row(10).locator('[data-column="actual_completed_on"]').click();
		await resize(1366, 768, true);
		await stages.nth(0).click();
		assert.equal(await first.inputValue(), "Stage 1");
		assert.deepEqual(await page.evaluate(() => [0, 4, 10].map(i =>
			cur_frm.doc.custom_project_progress_items[i].remarks)), ["Stage 1", "Stage 2", "Stage 3"]);
		await root.locator("[data-edit-progress]").click();
		const grid = page.locator('[data-fieldname="custom_project_progress_items"] .form-grid-container:visible');
		await grid.locator(".btn-open-row:visible").first().click();
		const editor = grid.locator(".grid-row-open");
		await editor.locator('[data-fieldname="weight"] input:visible').waitFor();
		const subject = editor.locator('[data-fieldname="subject"] input:visible');
		await subject.waitFor();
		assert(await subject.evaluate(el => el.clientWidth > el.closest(".section-body").clientWidth / 2),
			"Row editor is constrained by the progress dashboard grid");
		await editor.locator(".grid-collapse-row:visible").click();
		await editor.waitFor({state: "hidden"});
		await root.locator("[data-edit-progress]").click();
		await root.locator("[data-fill-progress]").click();
		assert.equal(await first.inputValue(), "Stage 1");
	} finally {
		await resize(original.width, original.height, expanded);
	}
}

// Use two distinct, enabled test accounts and a fresh, unsaved project.
export async function verifyProjectProgressAssignees(page, firstUser, secondUser) {
	const root = section(page);
	await page.locator('[data-progress-settings][aria-expanded="false"]:visible').click();
	const checks = page.locator('[data-fieldname="custom_check_progress_conditions"] input:visible').first();
	const row = root.locator('[data-progress-row="0"]');
	const input = row.locator('[data-progress-field="responsible_user"] input');
	const original = await input.elementHandle();
	assert(firstUser && secondUser && firstUser !== secondUser);
	assert(await page.evaluate(() => cur_frm.is_new() && cur_frm.__progress_filling));
	const enabled = await checks.isChecked();
	// Delay delivery of the first real Link validation result, without altering its value.
	const gate = await input.evaluateHandle(el => {
		const control = cur_frm.__progress_detail_controls.find(field => field.input === el);
		const validate = control.validate;
		const state = {};
		const released = new Promise(resolve => { state.resume = resolve; });
		control.validate = async function (value) {
			control.validate = validate;
			const result = await validate.call(this, value);
			state.ready = true;
			await released;
			return result;
		};
		state.restore = () => { control.validate = validate; state.resume(); };
		return state;
	});
	try {
		await input.fill(firstUser);
		await checks.click();
		await page.waitForFunction(state => state.ready, gate);
		assert(await original.evaluate(el => el.isConnected));
		assert.equal(await root.locator(".client-progress-manual").count(), Number(enabled));
		await input.fill(secondUser);
		await row.locator('[data-progress-field="remarks"] textarea').click();
		await root.locator("[data-progress-all-stages]").click();
		await gate.evaluate(state => state.resume());
		await root.locator("[data-progress-jump]").waitFor();
		assert.equal(await input.inputValue(), secondUser);
		assert(await page.evaluate(user => cur_frm.doc.custom_project_progress_items[0].responsible_user === user, secondUser));
		await checks.setChecked(enabled);
		await input.fill("");
		await root.locator("[data-fill-progress]").click();
		await input.waitFor({state: "hidden"});
		assert.equal(await row.locator('[data-column="responsible_user"]').innerText(), "—");
		assert(await page.evaluate(() => !cur_frm.doc.custom_project_progress_items[0].responsible_user));
	} finally {
		await gate.evaluate(state => state.restore());
		await gate.dispose();
	}
}

// Start on a saved project. expectedLinks is the count readable by this test user.
export async function verifyProjectProgressReferences(page, {expectedLinks, readOnly}) {
	const root = section(page);
	await root.locator("[data-progress-all-stages]").click();
	await page.waitForFunction(() => cur_frm.__progress_references?.size === cur_frm.doc.custom_project_progress_items.length);
	assert.equal(await root.locator("[data-fill-progress], [data-edit-progress]").count(), readOnly ? 0 : 2);
	assert.equal(await root.locator(".client-progress-links a").count(), expectedLinks);
	const badges = root.locator(".client-progress-badge");
	assert.equal(await root.locator("[data-progress-toggle]").count(), await badges.count());
	assert.equal(await root.locator(".client-progress-detail").count(), await badges.count());
	assert.equal(await root.locator(".client-progress-detail:visible").count(), 0);
	let total = 0;
	for (const badge of await badges.all()) {
		const count = await badge.evaluate(el => Number(el.lastChild.textContent));
		await badge.click();
		const detail = root.locator(".client-progress-detail:visible");
		assert.equal(await detail.locator("dt").count(), 1);
		assert.equal(await detail.locator("td").getAttribute("colspan"), "8");
		const links = detail.locator("a");
		assert.equal(await links.count(), count);
		for (const link of await links.all()) assert.match(await link.getAttribute("href"), /^\/desk\/[^/]+\/.+/);
		total += count;
		await badge.locator("..").press("Enter");
		assert.equal(await detail.count(), 0);
	}
	assert.equal(total, expectedLinks);
}

// Use a saved QA project with incomplete nodes in at least two stages.
export async function verifyProjectProgressAutomaticStage(page, base, project) {
	const api = "**/api/method/client_akivision.utils.project_progress.get_project_progress_reference_summary";
	let release;
	const gate = new Promise(resolve => { release = resolve; });
	const mock = async route => {
		const response = await route.fetch();
		const data = await response.json();
		const completed = await gate;
		for (const row of data.message || []) {
			if (completed?.includes(row.name)) row.status = "已完成";
		}
		await route.fulfill({response, json: data});
	};
	await page.route(api, mock);
	try {
		await page.goto(base + "/desk/project/" + encodeURIComponent(project));
		await page.waitForFunction(name => window.cur_frm?.doc?.name === name && cur_frm.__progress_reference_request, project);
		const {first, next, completed} = await page.evaluate(() => {
			cur_frm.layout.tabs.find(tab => tab.df.fieldname === "custom_progress_tab").set_active();
			const pending = cur_frm.doc.custom_project_progress_items.filter(row => row.status !== "已完成");
			const stage = row => row.progress_category || "";
			if (!pending.length) throw new Error("Expected incomplete project nodes");
			const first = stage(pending[0]);
			const next = pending.find(row => stage(row) !== first);
			if (!next) throw new Error("Expected incomplete nodes in a second stage");
			return {
				first, next: stage(next),
				completed: pending.filter(row => stage(row) === first).map(row => row.name),
			};
		});
		const active = section(page).locator("[data-progress-stage][aria-pressed='true']");
		assert.equal(await active.getAttribute("data-progress-stage"), first);
		release(completed);
		await page.waitForFunction(stage => cur_frm.wrapper.querySelector(
			".client-progress-stages [aria-pressed='true']")?.dataset.progressStage === stage, next);
		assert.equal(await page.evaluate(() => cur_frm.__progress_stage_filter), undefined);
	} finally {
		release();
		await page.unroute(api, mock);
	}
}

// Use a disposable tab on a saved QA project with checks off and at least one readable link.
// The response is delayed until a stage has changed and an unsaved input is live.
export async function verifyProjectProgressLateSummary(page, base, project) {
	const api = "**/api/method/client_akivision.utils.project_progress.get_project_progress_reference_summary";
	const times = {actual_started_on: "2026-12-01 12:23:45", actual_completed_on: "2026-12-02 13:34:56"};
	let release;
	const gate = new Promise(resolve => { release = resolve; });
	const mock = async route => {
		const response = await route.fetch();
		const data = await response.json();
		const row = data.message.find(item => item.references.length);
		assert(row);
		row.progress_summary = "QA <80%>";
		Object.assign(row, times);
		row.references = Array.from({length: 12}, (_, index) => ({
			...row.references[0], reference_name: "QA-" + index, progress_summary: "QA <" + (12 - index) + "%>",
		}));
		await gate;
		await route.fulfill({response, json: data});
	};
	await page.route(api, mock);
	try {
		await page.goto(base + "/desk/project/" + encodeURIComponent(project));
		await page.waitForFunction(name => window.cur_frm?.doc?.name === name && cur_frm.__progress_reference_request, project);
		await page.evaluate(() => cur_frm.layout.tabs.find(t => t.df.fieldname === "custom_progress_tab").set_active());
		const root = section(page);
		await root.locator("[data-progress-all-stages]").click();
		await root.locator("[data-fill-progress]").click();
		const input = root.locator("textarea").first();
		await input.fill("Draft");
		const original = await input.elementHandle();
		await page.locator('[data-progress-settings][aria-expanded="false"]:visible').click();
		const checks = page.locator('[data-fieldname="custom_check_progress_conditions"] input:visible').first();
		await checks.check();
		assert.equal(await root.locator("[data-progress-toggle]").count(), 0);
		release();
		const label = root.locator('[data-column="subject"] .client-progress-business').first();
		await label.filter({hasText: "QA <80%>"}).waitFor();
		const linkedRow = root.locator("tr[data-progress-row]").filter({hasText: "QA <80%>"}).first();
		for (const [field, value] of Object.entries(times)) {
			const local = await page.evaluate(date => frappe.datetime.convert_to_user_tz(date, false)
				.format(frappe.datetime.get_user_date_fmt().toUpperCase() + " HH:mm:ss"), value);
			assert.equal(await linkedRow.locator('[data-column="' + field + '"]').innerText(), local);
		}
		assert.equal(await root.locator(".client-progress-detail:visible").count(), 0);
		const toggle = root.locator("[data-progress-toggle]").first();
		await toggle.press("Enter");
		const details = root.locator(".client-progress-detail:visible");
		assert.equal(await details.locator("a").count(), 12);
		assert.equal(await details.locator(".client-progress-link-summary:visible").count(), 12);
		const first = details.locator(".client-progress-links > div").first();
		assert((await first.locator("a").innerText()).endsWith("QA-0"));
		assert.equal(await first.locator(".client-progress-link-summary").innerText(), "QA <12%>");
		assert(!(await details.innerText()).includes("QA <80%>"));
		await checks.uncheck();
		assert.equal(await details.locator(".client-progress-link-summary:visible").count(), 0);
		assert.equal(await root.locator(".client-progress-business").count(), 0);
		assert.equal(await root.locator(".client-progress-manual").count(), 1);
		await checks.check();
		assert(await label.isVisible());
		assert.equal(await details.locator(".client-progress-link-summary:visible").count(), 12);
		assert(await original.evaluate(el => el.isConnected && el.value === "Draft"));
	} finally {
		release();
		await page.unroute(api, mock);
	}
}
