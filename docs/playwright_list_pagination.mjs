// Run against a Desk test site with at least two visible Item records.
import assert from "node:assert/strict";

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const { ERP_SITE_URL, ERP_SESSION_ID, ERP_USER, ERP_PASSWORD } = process.env;
assert(ERP_SITE_URL && (ERP_SESSION_ID || (ERP_USER && ERP_PASSWORD)), "Desk login is required");
const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_EXECUTABLE_PATH });

try {
	const page = await browser.newPage({ baseURL: ERP_SITE_URL });
	if (ERP_SESSION_ID) {
		await page.context().addCookies([{ name: "sid", value: ERP_SESSION_ID, url: ERP_SITE_URL }]);
	} else {
		await page.goto("/login");
		await page.locator("#login_email").fill(ERP_USER);
		await page.locator("#login_password").fill(ERP_PASSWORD);
		await page.locator(".btn-login").click();
		await page.waitForURL("**/desk**");
	}

	// ListView saves its filters on every render. Keep the test user's preferences intact.
	await page.route("**/api/method/frappe.model.utils.user_settings.save", (route) => {
		const args = new URLSearchParams(route.request().postData());
		return route.fulfill({ json: { message: JSON.parse(args.get("user_settings")) } });
	});

	for (const viewport of [
		{ width: 320, height: 568 },
		{ width: 667, height: 375 },
	]) {
		await page.setViewportSize(viewport);
		await page.goto("/desk/item");
		const list = page.locator(".aki-paged-list:visible");
		const checkboxes = list.locator(".list-row-checkbox");
		await checkboxes.nth(1).waitFor({ state: "attached" });
		const overlay = page.locator(".body-sidebar-container.expanded .overlay:visible").first();
		if (await overlay.isVisible()) await overlay.click({ position: { x: 5, y: 5 } });
		const desk = page.locator(".page-container:visible");
		await desk.locator(".filter-toggle").click();
		await desk.locator(".standard-filter-section").waitFor({ state: "visible" });

		const scroller = list.locator(".result-container");
		const { available, required } = await scroller.evaluate(async (element) => {
			// Let the ResizeObserver apply Desk's inline height after the filters expand.
			await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
			const header = element.querySelector(".list-row-head").closest(".list-row-container");
			const first = element.querySelector(".list-row-checkbox").closest(".list-row-container");
			return {
				available: element.clientHeight,
				required: header.getBoundingClientRect().height + first.getBoundingClientRect().height,
			};
		});
		const label = `${viewport.width}x${viewport.height}`;
		assert(
			available >= Math.ceil(required),
			`${label}: header and first row need ${required}px, got ${available}px`
		);
		for (const checkbox of [checkboxes.first(), checkboxes.last()]) {
			await checkbox.check();
			assert.equal(await page.evaluate(() => cur_list.get_checked_items(true).length), 1);
			await checkbox.uncheck();
		}
		const name = await page.evaluate(() => cur_list.data.at(-1).name);
		await list.locator(".list-row .list-subject a").last().click();
		await page.waitForFunction((name) => window.cur_frm?.doc?.name === name, name);
		console.log(`PASS ${label} expanded filters, first and last item selectable, last item opens`);
	}

	await page.setViewportSize({ width: 1400, height: 900 });
	const nav = page.locator(".page-container:visible .aki-list-pager");
	async function ready() {
		await nav.waitFor();
		await page.waitForFunction(() => {
			const pager = [...document.querySelectorAll(".aki-list-pager")].find((el) => el.offsetHeight);
			return (
				pager?.getAttribute("aria-busy") === "false" &&
				pager.querySelector(".aki-page-range").textContent.trim()
			);
		});
		assert.equal(await nav.locator(".aki-page-feedback").textContent(), "");
		assert.deepEqual(
			await nav.locator("select option").evaluateAll((opts) => opts.map((opt) => +opt.value)),
			[20, 100, 500]
		);
		assert.equal(await page.locator(".page-container:visible .btn-paging").count(), 0);
	}
	async function open(route) {
		await page.goto("/desk/" + route);
		await ready();
	}
	// Download via the installed Report Builder menu and parse the response just
	// as Desk parses CSV. The site records a normal export access log.
	async function export_csv(all = false) {
		await page.evaluate(() =>
			cur_list.menu_items.find((item) => item.label === __("Export")).action()
		);
		await page.waitForFunction(() => window.cur_dialog?.fields_dict?.file_format);
		const dialog = page.locator(".modal:visible").last();
		await dialog.locator('[data-fieldname="file_format"] select').selectOption("CSV");
		const translate = dialog.locator('input[data-fieldname="translate_values"]');
		if (await translate.count()) await translate.uncheck();
		if (all) await dialog.locator('input[data-fieldname="export_all_rows"]').check();
		const [download] = await Promise.all([
			page.waitForEvent("download"),
			dialog.locator(".modal-footer .btn-primary").click(),
		]);
		assert.equal(await download.failure(), null);
		await page.locator(".modal:visible").waitFor({ state: "hidden" });
		const chunks = [];
		for await (const chunk of await download.createReadStream()) chunks.push(chunk);
		return page.evaluate(
			(csv) => frappe.utils.csv_to_array(csv.trimEnd()).slice(1),
			Buffer.concat(chunks).toString("utf8")
		);
	}
	await open("sales-products");
	assert.deepEqual(
		await page.evaluate(() =>
			cur_list
				.get_filters_for_args()
				.filter((f) => ["item_group", "is_sales_item", "disabled"].includes(f[1]))
				.slice(-3)
				.map((f) => f.slice(1))
		),
		[
			["item_group", "=", "成品"],
			["is_sales_item", "=", 1],
			["disabled", "=", 0],
		]
	);
	assert.equal(await page.evaluate(() => cur_list.page_name), "sales-products");
	console.log("PASS Sales Products uses the shared pager with its fixed filters");

	await open("purchase-items");
	await nav.locator("select").selectOption("20");
	await ready();
	const purchaseRows = page.locator(".purchase-items-page tr[data-item]");
	if (await nav.locator(".aki-page-next").isVisible()) {
		const first = await purchaseRows.evaluateAll((rows) => rows.map((row) => row.dataset.item));
		await purchaseRows.first().locator(".pi-select-row").check();
		await nav.locator(".aki-page-next").click();
		await ready();
		const second = await purchaseRows.evaluateAll((rows) => rows.map((row) => row.dataset.item));
		assert(second.every((id) => !first.includes(id)));
		assert.equal(await purchaseRows.locator("input:checked").count(), 0);
		await nav.locator(".aki-page-jump input").fill("1");
		await nav.locator(".aki-page-jump input").press("Enter");
		await ready();
		assert.equal(await purchaseRows.first().getAttribute("data-item"), first[0]);
	}
	await nav.locator("select").selectOption("500");
	await ready();
	assert((await purchaseRows.count()) <= 500);
	await page.locator(".pi-filters input").first().fill("__no_such_pager_item__");
	await page.locator(".pi-filters input").first().press("Tab");
	await ready();
	assert.equal(await purchaseRows.count(), 0);
	console.log("PASS Purchase Items navigation, page size, selection and empty filter");
	await open("project-progress-timeout");
	await open("business-form-overview");
	if (await nav.locator(".aki-page-next").isVisible()) {
		await page.locator(".bfo-row-check").first().check();
		await nav.locator(".aki-page-next").click();
		await ready();
		assert.equal(await page.locator(".bfo-row-check:checked").count(), 0);
	}
	console.log("PASS Project Progress Timeouts and Business Form Overview");

	await open("file/view/home");
	assert.equal(await page.evaluate(() => cur_list.view_name), "File");
	const folder = await page.evaluate(() => cur_list.data.find((row) => row.is_folder)?.name);
	if (folder) {
		await page.evaluate((folder) => frappe.set_route("List", "File", ...folder.split("/")), folder);
		await page.waitForFunction((folder) => window.cur_list?.current_folder === folder, folder);
		await ready();
		assert(
			await page.evaluate(() =>
				cur_list
					.get_filters_for_args()
					.some((f) => f[1] === "folder" && f[3] === cur_list.current_folder)
			)
		);
	}
	console.log("PASS File Manager uses the active folder");

	await open("item/view/report");
	await nav.locator("select").selectOption("20");
	await ready();
	const first = await page.evaluate(() => cur_list.data.map((row) => row.name));
	if (await nav.locator(".aki-page-next").isVisible()) {
		await page.evaluate(() => cur_list.datatable.rowmanager.checkRow(0, true));
		await nav.locator(".aki-page-next").click();
		await ready();
		assert.deepEqual(await page.evaluate(() => cur_list.get_checked_items(true)), []);
		assert(
			(await page.evaluate(() => cur_list.data.map((row) => row.name))).every(
				(id) => !first.includes(id)
			)
		);
		const visible = await page.evaluate(() => cur_list.data.map((row) => row.name));
		const names = (rows) => rows.map((row) => row[1]);
		assert.deepEqual(names(await export_csv()), visible);
		const all = names(await export_csv(true));
		assert.deepEqual(all.slice(20, 20 + visible.length), visible);
		assert.ok(all.length >= first.length + visible.length);
		await page.evaluate(() => cur_list.datatable.rowmanager.checkRow(0, true));
		assert.deepEqual(names(await export_csv()), [visible[0]]);
		await page.evaluate(() => cur_list.clear_checked_items());
	}
	await page.evaluate(async () => {
		cur_list.group_by_control.apply_settings({ group_by: "name", aggregate_function: "count" });
		await cur_list.refresh();
	});
	await ready();
	await page.waitForFunction(() => !cur_list.aki_pager.count_job);
	if (await nav.locator(".aki-page-total").isVisible()) {
		await nav.locator(".aki-page-total").click();
		await page.waitForFunction(() => !cur_list.aki_pager.count_job);
	}
	assert(
		await page.evaluate(
			async () =>
				cur_list.aki_pager.total ===
					(await frappe.db.count("Item", {
						filters: cur_list.get_filters_for_args(),
						limit: 0,
					})) && cur_list.aki_pager.page === 1
		)
	);
	await page.evaluate(async () => {
		cur_list.group_by_control.apply_settings({
			group_by: "item_group",
			aggregate_function: "count",
		});
		await cur_list.refresh();
	});
	await ready();
	const groups = await page.evaluate(() => cur_list.data.map((row) => row.item_group));
	assert.equal(new Set(groups).size, groups.length);
	if (groups.length) {
		const expected = await page.evaluate(() => {
			cur_list.datatable.rowmanager.checkRow(0, true);
			const row = cur_list.get_checked_items()[0];
			return [row.item_group || "", String(row._aggregate_column)];
		});
		assert.deepEqual(
			(await export_csv()).map((row) => row.slice(1, 3)),
			[expected]
		);
	}
	console.log("PASS Report Builder downloaded current, selected, all and grouped CSV rows");

	await open("doctype/view/report");
	await page.evaluate(async () => {
		const view = cur_list;
		view.fields = [
			["name", "DocType"],
			["fieldname", "DocField"],
		];
		view.setup_columns();
		await view.filter_area.set([["DocType", "name", "=", "Sales Order"]]);
		await view.refresh();
	});
	await ready();
	await nav.locator(".aki-page-next").click();
	await ready();
	const expected_child = await page.evaluate(() => {
		cur_list.datatable.rowmanager.checkRow(0, true);
		const row = cur_list.get_checked_items()[0];
		return [row.name, row["DocField:fieldname"], row["DocField:name"]];
	});
	assert.deepEqual(
		(await export_csv()).map((row) => row.slice(1, 4)),
		[expected_child]
	);
	console.log("PASS selected child row from page two downloaded through Desk");

	await open("item/view/image");
	await page.evaluate(async () => {
		cur_list.sort_selector.sort_by = "image";
		cur_list.sort_selector.sort_order = "desc";
		await cur_list.aki_pager.load({ size: 20 });
	});
	await ready();
	if (await page.evaluate(() => cur_list.aki_pager.has_next)) {
		const first_card = await page.evaluate(() => cur_list.data[0].name);
		let started, release;
		const held = new Promise((resolve) => {
			started = resolve;
		});
		const wait = new Promise((resolve) => {
			release = resolve;
		});
		const attachments = "**/api/method/frappe.core.api.file.get_attached_images";
		await page.route(attachments, async (route) => {
			started();
			await wait;
			await route.continue();
		});
		await nav.locator(".aki-page-next").click();
		await held;
		try {
			await page.locator(".image-view-item .list-row-checkbox").first().check();
			assert.deepEqual(
				await page.evaluate(() => [cur_list.aki_pager.page, ...cur_list.get_checked_items(true)]),
				[1, first_card]
			);
		} finally {
			release();
		}
		await ready();
		await page.unroute(attachments);
		assert.equal(await page.evaluate(() => cur_list.aki_pager.page), 2);
		assert.deepEqual(await page.evaluate(() => cur_list.get_checked_items(true)), []);
		assert.equal(await page.locator(".image-view-item input:checked").count(), 0);
		assert(await page.evaluate(() => cur_list.gallery.items === cur_list.items));
		await nav.locator(".aki-page-prev").click();
		await ready();
		const zoom = page.locator(".image-view-item .zoom-view").first();
		if (await zoom.count()) {
			await zoom.click({ force: true });
			await page.locator(".pswp--open").waitFor();
			assert(
				await page.evaluate(() =>
					cur_list.gallery.pswp_items.every((image) =>
						cur_list.data.some((row) => row.name === image.name)
					)
				)
			);
			await page.keyboard.press("Escape");
			console.log("PASS real image zoom after navigating back");
		}
		console.log("PASS deferred image attachments, page selection and gallery replacement");
	}
	await open("bulk-transaction-log");
	await open("recorder");
	await open("rq-job");
	console.log("PASS Image and virtual lists");

	await open("communication/view/inbox/All%20Accounts");
	await open("sales-order/view/gantt");
	if (await page.evaluate(() => cur_list.data.length > 0)) {
		await nav.locator(".gantt-view-mode button").first().waitFor();
		assert((await nav.locator(".gantt-view-mode button").count()) > 1);
	}
	await open("address/view/map");
	await page.goto("/desk/item-group/view/tree");
	await page.locator(".tree:visible").first().waitFor();
	assert.equal(await page.locator(".page-container:visible .aki-list-pager").count(), 0);
	console.log("PASS Inbox, Gantt time scales, Map and tree navigation");
} finally {
	await browser.close();
}
