import assert from "node:assert/strict";

// Use a fresh, signed-in local test page with Manufacturing and Buying access.
// The caller chooses a site in the desired state. This never switches its policy.
export async function checkProtectedDesk(page, origin, enabled) {
	const workspace = "**/api/method/frappe.desk.desktop.get_desktop_page**";
	const badge = "**/api/method/draft_notifications.notification_log.get_badge_state**";
	const calls = [];
	const observe = request => {
		const url = new URL(request.url());
		if (!url.pathname.startsWith("/api/")) return;
		const method = url.pathname.split("/").pop();
		const doctype = url.searchParams.get("doctype") || new URLSearchParams(request.postData()).get("doctype");
		if (doctype === "Dashboard Settings" || /get_notification_logs|get_events|session_default|number_card|dashboard_chart|mark_as_read|mark_as_seen|reset_notes|set_seen_value|trigger_indicator_hide/.test(method)) {
			calls.push(method);
		}
	};
	let unread = 3;
	const counts = route => route.fulfill({json: {message: {unread_count: unread, latest: null}}});
	const unavailable = route => route.fulfill({status: 503, json: {exc_type: "ServiceUnavailable"}});
	let release;
	const pending = new Promise(resolve => { release = resolve; });
	const delayed = async route => {
		const response = await route.fetch();
		await pending;
		await route.fulfill({response});
	};
	page.on("request", observe);
	if (enabled) await page.route(badge, counts);
	try {
		await page.goto(origin + "/desk/manufacturing", {waitUntil: "domcontentloaded"});
		await page.waitForSelector(".links-widget-box .link-item");
		assert.equal(await page.evaluate(() => Boolean(frappe.boot.aki_amount_protection.enabled)), enabled);
		if (!enabled) {
			await page.waitForSelector(".number-widget-box, .chart-widget-box");
			assert.equal(await page.locator(".aki-protected-notification-count").count(), 0);
			assert(calls.some(name => name.includes("get_notification_logs")));
			return;
		}
		const statGroups = ["number_cards", "charts", "quick_lists", "custom_blocks", "onboardings"];
		assert.deepEqual(await page.evaluate(() => frappe.boot.notes), []);
		assert(await page.evaluate(keys => keys.every(key => frappe.workspace.page_data[key].items.length === 0), statGroups));
		assert(await page.evaluate(() => frappe.boot.workspaces.pages.every(page =>
			page.content.every(block => ["card", "shortcut"].includes(block.type)))));
		const counter = page.locator(".body-sidebar .aki-protected-unread").first();
		await counter.click();
		const panel = page.locator(".body-sidebar .notifications-list");
		assert(await panel.isVisible());
		assert.equal(await panel.locator(".notification-item,.mark-all-read,.panel-events").count(), 0);
		assert.equal(await panel.locator(".aki-protected-notification-count").innerText(),
			await page.evaluate(() => __("Unread notifications: {0}", [3])));
		await panel.locator("button").click();
		await panel.waitFor({state: "hidden"});
		await counter.click();
		await panel.waitFor({state: "visible"});
		await panel.locator("button").click();
		unread = 115;
		await page.evaluate(() => window.dispatchEvent(new Event("focus")));
		await page.waitForFunction(() => document.querySelector(".aki-protected-unread")?.innerText === "99+");
		unread = 0;
		await page.evaluate(() => window.dispatchEvent(new Event("focus")));
		await counter.waitFor({state: "hidden"});

		// Return to a cached module before the previous module's request resolves.
		await page.route(workspace, delayed, {times: 1});
		await Promise.all([
			page.waitForRequest(workspace),
			page.evaluate(() => { frappe.set_route("buying"); }),
		]);
		await page.evaluate(() => { frappe.set_route("manufacturing"); });
		await page.waitForFunction(() => frappe.workspace._page?.name === "Manufacturing");
		release();
		await page.waitForFunction(() => !frappe.request.ajax_count);
		assert(await page.evaluate(() => frappe.workspace.page_data === frappe.workspace.pages.Manufacturing));
		assert.equal(await page.locator(".modal.show,.workspace-skeleton").count(), 0);

		// A failed module must not trap the user behind the loading overlay.
		await page.route(workspace, unavailable, {times: 1});
		await page.evaluate(() => { frappe.set_route("buying"); });
		const retry = page.locator(".aki-workspace-failed button");
		await retry.waitFor();
		assert.equal(await page.locator(".item-anchor.disable-click,.workspace-skeleton,.modal.show").count(), 0);
		await retry.click();
		await page.waitForFunction(() => frappe.workspace.pages.Buying && !document.querySelector(".workspace-skeleton"));
		assert.equal(await page.locator(".aki-workspace-failed,.modal.show").count(), 0);

		// Bootstrap owns the desktop dropdown, while the sidebar uses a separate full-height panel.
		await page.evaluate(() => { frappe.set_route("desktop"); });
		const bell = page.locator('.desktop-notifications [data-toggle="dropdown"]');
		const menu = page.locator(".desktop-notifications .notifications-list");
		for (let i = 0; i < 2; i++) {
			await bell.click();
			await menu.waitFor({state: "visible"});
			assert.equal(await menu.locator(".notification-item,.mark-all-read,.panel-events").count(), 0);
			await menu.locator(".header-actions button").click();
			await menu.waitFor({state: "hidden"});
			assert.equal(await bell.getAttribute("aria-expanded"), "false");
		}
		assert.deepEqual(calls, []);
	} finally {
		release();
		page.off("request", observe);
		await page.unroute(workspace, delayed);
		await page.unroute(workspace, unavailable);
		await page.unroute(badge, counts);
	}
}
