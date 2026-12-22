import assert from "node:assert/strict";

const api = "**/api/method/client_akivision.utils.project_workbench.*";

// Only supply predictable rows. The Desk login, user language and translations must come from the site.
export async function verifyWorkbenchLanguage(page, base, language) {
	const zh = language === "zh";
	const expectLabel = (cn, en) => zh ? cn : en;
	const mock = async route => {
		if (!route.request().url().endsWith("get_nodes")) return route.abort();
		const bucket = new URLSearchParams(route.request().postData()).get("status");
		const rows = bucket === "待处理" ? Array.from({length: 4}, (_, i) => ({
			name: "NODE-" + i, parent: "QA", subject: "QA " + i, bucket, responsible_user: "",
		})) : [];
		await route.fulfill({json: {message: {rows, total: rows.length, counts: {"待处理": 4}, is_admin: true}}});
	};
	await page.route(api, mock);
	try {
		for (const visit of ["open", "reload"]) {
			if (visit === "open") await page.goto(base + "/desk/project-workbench");
			else await page.reload();
			const wb = page.locator(".project-workbench-page:visible");
			const process = wb.locator(".project-workbench-actions .btn-primary").first();
			await process.waitFor();
			assert.equal(await page.evaluate(() => frappe.boot.lang), language);
			assert.equal(await wb.locator(".project-workbench-filter-note").innerText(),
				expectLabel("按负责人查看项目节点", "View project nodes by assignee"));
			assert.deepEqual(await wb.locator(".project-workbench-list-heading > *").allTextContents(),
				[expectLabel("待办节点", "Pending Nodes"), expectLabel("共 4 条", "4 records")]);
			assert.deepEqual(await wb.locator("th").allTextContents(), zh
				? ["项目 / 节点", "负责人", "计划完成", "业务进展", "操作"]
				: ["Project / Node", "Assignee", "Planned Finish", "Business Progress", "Action"]);
			assert.equal(await wb.locator("tbody td:nth-child(2)").first().innerText(), expectLabel("未分配", "Unassigned"));
			assert.equal(await process.innerText(), expectLabel("处理", "Process"));
			assert.deepEqual(await wb.locator(".project-workbench-stat-label").allTextContents(), zh
				? ["待处理", "进行中", "已逾期", "业务异常", "未来节点", "已完成", "已暂停"]
				: ["Pending", "In Progress", "Overdue", "Business Exceptions", "Future Nodes", "Completed", "Paused"]);
			await process.click();
			const dialog = page.locator(".modal:visible").last();
			await dialog.locator(".modal-footer .custom-actions button").first().waitFor();
			if (await dialog.locator("[data-fieldname=reason]").count()) {
				assert((await dialog.innerText()).includes(expectLabel("代办原因", "Reason for acting on behalf")));
			}
			assert((await dialog.innerText()).includes(expectLabel("补录历史完成", "Record Historical Completion")));
			await dialog.locator(".btn-modal-close").click();
			await wb.locator(".project-workbench-stat").nth(5).click();
			assert.equal(await wb.locator(".project-workbench-empty strong").innerText(),
				expectLabel("暂无符合当前筛选条件的项目节点", "No matching project nodes"));
			assert.equal(await wb.locator(".project-workbench-list-heading h4").innerText(),
				expectLabel("已完成节点", "Completed Nodes"));
		}
	} finally {
		await page.unroute(api, mock);
	}
}

// Run with a fresh authenticated QA Desk page. Only the workbench API is simulated.
// test_project_workbench.py checks the locked actions and database rollback.
export async function verifyWorkbenchCompletion(page, base) {
	const viewport = page.viewportSize();
	const actions = [], queries = [];
	const offsets = [];
	let retry = true;
	let activeCount = 1;
	let syncCount = 0;
	const node = "QA-NODE-1";
	const mock = async route => {
		const request = route.request();
		const method = new URL(request.url()).pathname.split(".").at(-1);
		const args = Object.fromEntries(new URLSearchParams(request.postData()));
		if (method === "get_nodes") {
			const bucket = args.status;
			queries.push(bucket);
			const row = {
				name: node, parent: "QA", project_name: "QA", subject: "Budget", bucket,
				responsible_user: "Administrator", expected_end_date: "2026-12-01",
				actual_started_on: bucket === "待处理" ? null : "2026-11-30 09:45:15.123456",
				actual_completed_on: bucket === "已完成" ? "2026-12-02 15:05:23.951000" : null,
			};
			const start = Number(args.start);
			const total = bucket === "进行中" ? activeCount : 1;
			if (bucket === "进行中") offsets.push(start);
			const rows = Array.from({length: Math.min(total - start, Number(args.page_length))}, (_, i) => ({
				...row, name: "QA-NODE-" + (start + i + 1), subject: "Budget " + (start + i + 1),
			}));
			return route.fulfill({json: {message: {rows, total, counts: {[bucket]: total}}}});
		}
		if (method === "refresh_node" && args.node === node) {
			assert.deepEqual(args, {node});
			const done = ++syncCount === 2;
			if (done) activeCount = 0;
			return route.fulfill({json: {message: {ok: true, node: {
				name: node, bucket: done ? "已完成" : "进行中", business_summary: done ? "100%" : "75%",
				actual_completed_on: done ? "2026-12-02 15:05:23" : null,
			}}}});
		}
		if (method !== "act_on_node" || ![node, "QA-NODE-31"].includes(args.node)) return route.abort();
		if (args.node === "QA-NODE-31") activeCount--;
		actions.push(args);
		const fail = retry && args.action === "complete" && !args.actual_completed_on;
		if (fail) retry = false;
		await route.fulfill({json: {message: {ok: !fail}}});
	};
	await page.route(api, mock);
	try {
		await page.goto(base + "/desk/project-workbench");
		const wb = page.locator(".project-workbench-page:visible");
		const select = async index => {
			await wb.locator(".project-workbench-stat").nth(index).click();
			await wb.locator(".project-workbench-stat.is-active:nth-child(" + (index + 1) + ")").waitFor();
		};
		const process = wb.locator(".project-workbench-actions .btn-primary");
		const dialog = page.locator(".modal:visible").last();
		const primary = dialog.locator(".modal-footer .btn-primary");
		const secondary = dialog.locator(".btn-modal-secondary");
		const note = dialog.locator("[data-fieldname=reason] textarea");
		const history = dialog.locator(".modal-footer .custom-actions button");
		const timeInput = field => dialog.locator('[data-fieldname="' + field + '"] input[type=datetime-local]');
		const finish = timeInput("actual_completed_on"), start = timeInput("actual_started_on");
		const waitForClose = () => page.locator(".modal:visible").waitFor({state: "hidden"});
		await process.click();
		await primary.waitFor();
		assert.deepEqual(queries, ["待处理"]);
		assert.equal(await note.count(), 0);
		await history.click();
		await finish.waitFor();
		assert.equal(await start.inputValue(), "");
		await finish.fill("2026-11-28T11:30");
		await note.fill("Earlier completion");
		await primary.click();
		await waitForClose();
		assert.deepEqual(actions.shift(), {
			node, action: "complete", reason: "Earlier completion", actual_completed_on: "2026-11-28T11:30:00",
		});
		await process.click();
		await primary.click();
		await waitForClose();
		assert.deepEqual(actions.shift(), {node, action: "start"});

		await select(1);
		await process.click();
		await note.waitFor();
		const chinese = await page.evaluate(() => frappe.boot.lang.startsWith("zh"));
		assert.equal((await primary.innerText()).trim(), chinese ? "手工确认完成" : "Mark as Complete");
		assert.equal(await dialog.locator("input[type=datetime-local]").count(), 0);
		await note.fill("   ");
		await primary.click();
		// Frappe checks required fields before invoking the primary action.
		await page.locator(".modal:visible").nth(1).waitFor();
		await dialog.locator(".modal-header .btn-modal-close").click();
		await page.locator(".modal:visible").nth(1).waitFor({state: "hidden"});
		assert.equal(actions.length, 0);
		await note.fill("Ready to deliver");
		await secondary.click();
		await dialog.locator(".project-workbench-process-summary").filter({hasText: "75%"}).waitFor();
		assert.equal(await note.inputValue(), "Ready to deliver");
		assert(await primary.isEnabled());
		assert.equal(actions.length, 0);
		await primary.click();
		const failure = chinese ? "节点更新失败" : "The node could not be updated";
		await dialog.locator(".alert-danger").filter({hasText: failure}).waitFor();
		assert.equal(await note.inputValue(), "Ready to deliver");
		const daily = {node, action: "complete", reason: "Ready to deliver"};
		assert.deepEqual(actions.shift(), daily);
		await primary.evaluate(button => { button.click(); button.click(); });
		await waitForClose();
		assert.deepEqual(actions.splice(0), [daily]);

		await page.setViewportSize({width: 390, height: 840});
		await page.evaluate(() => frappe.app.sidebar.close());
		await process.click();
		// "user" must remain the typed text even though it is a Frappe default keyword.
		await note.fill("user");
		await history.click();
		await finish.waitFor();
		assert.equal(await finish.inputValue(), "");
		assert.equal(await note.inputValue(), "user");
		assert.equal(await start.inputValue(), "2026-11-30T09:45:15");
		await dialog.locator("[data-fieldname=actual_started_on] .btn-link").click();
		await finish.evaluate(input => {
			const clipboardData = new DataTransfer();
			clipboardData.setData("text/plain", "2026-11-29 10:15:08");
			input.dispatchEvent(new ClipboardEvent("paste", {bubbles: true, cancelable: true, clipboardData}));
		});
		await primary.click();
		await waitForClose();
		assert.deepEqual(actions.splice(0), [{
			node, action: "complete", reason: "user", actual_completed_on: "2026-11-29T10:15:08", actual_start_unknown: "1",
		}]);
		await select(5);
		const table = wb.locator(".project-workbench-completed");
		assert.equal(await table.locator("th").count(), 5);
		const dates = await table.locator("td:nth-child(3) div").allTextContents();
		assert.equal(dates.length, 2);
		assert(dates[0].startsWith(chinese ? "计划 " : "Planned "));
		assert.match(dates[1], /^(实际|Actual) .*:\d{2}:23$/);
		assert(await table.evaluate(el => el.scrollWidth <= el.parentNode.clientWidth));

		if (viewport) await page.setViewportSize(viewport);
		activeCount = 31;
		offsets.length = 0;
		await select(1);
		const next = wb.locator(".project-workbench-pager button").last();
		await next.evaluate(button => {
			button.click();
			if (!button.disabled) throw Error("Pager remained enabled while loading");
			button.click();
		});
		await wb.getByText("Budget 31", {exact: true}).waitFor();
		assert.deepEqual(offsets, [0, 30]);
		await process.click();
		await note.fill("Last item");
		await primary.click();
		await waitForClose();
		await wb.getByText("Budget 30", {exact: true}).waitFor();
		assert.equal(await process.count(), 30);
		assert.deepEqual(offsets, [0, 30, 30, 0]);
		assert(await next.isDisabled());
		assert.deepEqual(actions.splice(0), [{node: "QA-NODE-31", action: "complete", reason: "Last item"}]);

		// The business checks can complete the node during sync. Keep the draft visible.
		await process.first().click();
		await note.fill("Still drafting");
		await secondary.click();
		await dialog.locator(".alert-warning").waitFor();
		assert.match(await dialog.locator(".project-workbench-process-summary").innerText(), /100%[\s\S]*:\d{2}:23/);
		assert.equal(await note.inputValue(), "Still drafting");
		assert(!await primary.isVisible());
		assert(!await history.isVisible());
		await secondary.click();
		await waitForClose();
		await wb.locator(".project-workbench-empty").waitFor();
		assert.equal(actions.length, 0);
	} finally {
		await page.unroute(api, mock);
		if (viewport) await page.setViewportSize(viewport);
	}
}

// Use a disposable QA browser tab and a saved project whose first node is completed.
// Simulate its pre-completion state in the browser only. No project is saved.
export async function verifyProjectCompletionRefresh(page, base, project, dirty) {
	await page.goto(base + "/desk/project/" + encodeURIComponent(project));
	await page.waitForFunction(name => window.cur_frm?.doc?.name === name &&
		cur_frm.__progress_references?.size === cur_frm.doc.custom_project_progress_items.length, project);
	const initial = await page.evaluate(dirty => {
		const row = cur_frm.doc.custom_project_progress_items[0];
		if (cur_frm.is_dirty() || !row.actual_completed_on) throw Error("Expected a saved, completed QA node");
		const actual = row.actual_completed_on;
		row.actual_completed_on = null;
		row.status = "进行中";
		if (dirty) {
			cur_frm.doc.notes = "QA draft project";
			row.remarks = "QA draft node";
			cur_frm.dirty();
		}
		return {name: row.name, actual};
	}, dirty);
	let completed = false;
	const mock = async route => {
		const request = route.request();
		const args = Object.fromEntries(new URLSearchParams(request.postData()));
		if (request.url().endsWith("get_nodes")) {
			const bucket = completed ? "已完成" : "进行中";
			const rows = bucket !== args.status ? [] : [{
				parent: project, name: "QA-TEST-ONLY", subject: "Budget", bucket, responsible_user: "Administrator",
				actual_completed_on: completed ? initial.actual : null,
			}];
			return route.fulfill({json: {message: {rows, total: rows.length, counts: {[bucket]: 1}}}});
		}
		if (!request.url().endsWith("act_on_node") || args.node !== "QA-TEST-ONLY" || args.action !== "complete") {
			return route.abort();
		}
		completed = true;
		await route.fulfill({json: {message: {ok: true}}});
	};
	await page.route(api, mock);
	try {
		await page.evaluate(() => frappe.set_route("project-workbench"));
		const wb = page.locator(".project-workbench-page:visible");
		const buckets = wb.locator(".project-workbench-stat");
		await buckets.nth(1).click();
		await wb.locator(".project-workbench-actions .btn-primary").click();
		const dialog = page.locator(".modal:visible").last();
		await dialog.locator("[data-fieldname=reason] textarea").fill("Done");
		await dialog.locator(".modal-footer .btn-primary").click();
		await wb.locator(".project-workbench-empty").waitFor();
		await buckets.nth(5).click();
		const table = wb.locator(".project-workbench-completed");
		const actual = (await table.locator("td:nth-child(3) div").last().innerText()).trim();
		// A cached table can already contain the same time before Desk starts refreshing it.
		const reloaded = page.waitForResponse(response =>
			response.url().endsWith("client_akivision.utils.project_progress.get_project_progress_reference_summary") &&
			response.ok());
		await table.locator(".project-workbench-node a").click();
		await (await reloaded).finished();
		await page.waitForFunction(name => frappe.get_route()[0] === "Form" && window.cur_frm?.doc?.name === name, project);
		await page.evaluate(() => cur_frm.layout.tabs.find(t => t.df.fieldname === "custom_progress_tab").set_active());
		const root = page.locator(".client-progress-reference-summary:visible");
		const completion = root.locator('[data-progress-row="0"] td[data-column="actual_completed_on"]');
		// A dirty form can briefly show the old table while its read-only state is loading.
		await page.waitForFunction(({name, actual}) => {
			const cell = cur_frm.wrapper.querySelector('[data-progress-row="0"] td[data-column="actual_completed_on"]');
			return cur_frm.__progress_references?.get(name)?.actual_completed_on &&
				cell?.innerText.trim() && actual.endsWith(cell.innerText.trim());
		}, {name: initial.name, actual});
		assert.equal(await root.locator(".client-progress-detail:visible").count(), 0);
		const time = (await completion.innerText()).trim();
		assert.match(time, /:\d\d:\d\d$/);
		assert(actual.endsWith(time), "Workbench and Project timestamps disagree: " + JSON.stringify({actual, time}));
		if (await root.locator("[data-progress-all-stages]").count()) {
			await root.locator("[data-progress-all-stages]").click();
			assert.equal(await completion.innerText(), time);
		}
		assert.equal(await root.locator('td[data-column="status"]').first().innerText(),
			await page.evaluate(() => __("已完成", null, "Project Progress Item")));
		const saved = await page.evaluate(({initial, dirty}) => {
			const row = cur_frm.doc.custom_project_progress_items[0];
			if (row.name !== initial.name) return false;
			if (!dirty) return !cur_frm.is_dirty() && row.actual_completed_on === initial.actual;
			return !!(cur_frm.is_dirty() && cur_frm.doc.__needs_refresh && !row.actual_completed_on &&
				cur_frm.doc.notes === "QA draft project" && row.remarks === "QA draft node");
		}, {initial, dirty});
		assert(saved, "Expected a fresh clean project or the original unsaved form with a conflict warning");
	} finally {
		await page.unroute(api, mock);
	}
}
