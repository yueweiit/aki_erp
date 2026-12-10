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

	for (const viewport of [{ width: 320, height: 568 }, { width: 667, height: 375 }]) {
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
} finally {
	await browser.close();
}
