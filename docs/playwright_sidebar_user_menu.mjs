import assert from "node:assert/strict";

// Run on an idle test Desk page, including a narrow viewport with the sidebar collapsed.
// Intercept both actions before exercising the confirmation buttons.
export async function verifySidebarUserMenu(page) {
	const trigger = page.locator(".body-sidebar-bottom .sidebar-user-button:visible");
	const menu = page.locator(".body-sidebar-bottom .aki-user-menu");
	const actions = menu.getByRole("menuitem");
	const modal = page.locator(".modal.show:visible");
	const route = page.url();
	const checkClosed = async () => {
		await page.locator(".modal:visible").waitFor({ state: "hidden" });
		await page.waitForFunction(() => document.activeElement.matches(".body-sidebar-bottom .sidebar-user-button"));
		assert.equal(page.url(), route);
	};
	await trigger.click();
	await menu.waitFor();
	assert.equal(await menu.count(), 1);
	assert.equal(await trigger.getAttribute("aria-expanded"), "true");
	assert.equal(page.url(), route);
	const {labels, switchable} = await page.evaluate(() => {
		const {target, jobs} = frappe.boot.aki_job_home;
		const switchable = jobs.some(job => job.profile !== target?.profile);
		const keys = ["Edit Profile", "Toggle Theme", "Reset Desktop Layout", "Logout"];
		if (switchable) keys.splice(1, 0, "Switch job");
		return {labels: keys.map(key => __(key)), switchable};
	});
	const offset = Number(switchable);
	assert.deepEqual(await actions.evaluateAll(items => items.map(item => item.innerText.trim())), labels);
	for (const action of await actions.all()) {
		await action.click({ trial: true });
	}
	assert(await menu.evaluate(el => {
		const sidebar = el.closest(".body-sidebar");
		const box = el.getBoundingClientRect();
		const bounds = sidebar.getBoundingClientRect();
		const clipped = getComputedStyle(sidebar).overflowX !== "visible";
		return box.left >= 0 && box.right <= innerWidth &&
			(!clipped || (box.left >= bounds.left && box.right <= bounds.right)) &&
			el.scrollWidth <= el.clientWidth + 1 &&
			[...el.querySelectorAll(".dropdown-item")].every(item => item.scrollWidth <= item.clientWidth + 1);
	}), "The account menu or its labels are clipped");
	await trigger.click();
	await menu.waitFor({ state: "hidden" });
	await trigger.press("Space");
	await menu.waitFor();
	await page.keyboard.press("Escape");
	assert.equal(await trigger.getAttribute("aria-expanded"), "false");

	await trigger.press("Enter");
	await page.keyboard.press("ArrowDown");
	await page.keyboard.press("ArrowDown");
	assert(await actions.nth(1).evaluate(el => el === document.activeElement));
	if (switchable) {
		await page.keyboard.press("Enter");
		await page.waitForFunction(() => document.activeElement.matches(".modal.show .aki-job-choice"));
		await page.keyboard.press("Escape");
		await checkClosed();
		await trigger.press("Enter");
		for (let i = 0; i < 3; i++) await page.keyboard.press("ArrowDown");
		assert(await actions.nth(2).evaluate(el => el === document.activeElement));
	}
	await page.keyboard.press("Enter");
	await modal.locator(".theme-grid").waitFor();
	await modal.locator(".btn-modal-close").click();
	await checkClosed();

	const reset = "frappe.desk.doctype.desktop_layout.desktop_layout.delete_layout";
	const methods = url => [reset, "logout"].some(method => url.pathname.endsWith(`/method/${method}`));
	const requests = [];
	const intercept = async intercepted => {
		const url = new URL(intercepted.request().url());
		requests.push(url.pathname.split("/").pop());
		// Suppress the success callbacks that would reload the page or redirect to login.
		await intercepted.fulfill({ json: { exc: "[]" } });
	};
	await page.route(methods, intercept);
	try {
		for (const [index, prompt, method] of [
			[2, "Reset your desktop layout and reload this page? Save any changes first.", reset],
			[3, "Are you sure you want to log out?", "logout"],
		]) {
			const expected = await page.evaluate(key => __(key), prompt);
			for (const [selector, key, count] of [
				[".btn-secondary", "click", 0],
				[".btn-secondary", "Enter", 0],
				[".btn-modal-close", "Enter", 0],
				[".btn-secondary", "Escape", 0],
				[".btn-primary", "Enter", 1],
				[".btn-primary", "click", 1],
			]) {
				await trigger.click();
				await actions.nth(index + offset).click();
				await page.waitForFunction(() => window.cur_dialog?.display);
				assert.equal(await modal.locator(".frappe-confirm-message").innerText(), expected);
				const button = modal.locator(selector);
				if (key === "click") await button.click();
				else await button.press(key);
				await checkClosed();
				await page.evaluate(() => frappe.after_ajax());
				assert.deepEqual(requests.splice(0), count ? [method] : [], `${method} ${selector} ${key}`);
			}
		}

		// A business dialog may still be animating in when logout is opened.
		// Its global Enter shortcut and focus must remain independent.
		await trigger.click();
		await actions.nth(3 + offset).evaluate(item => {
			frappe.confirm(__("Confirm"));
			item.click();
		});
		await page.waitForFunction(() => frappe.ui.open_dialogs.length === 2);
		assert(await page.evaluate(() => frappe.ui.open_dialogs[0].confirm_dialog));
		await modal.last().locator(".btn-secondary").press("Enter");
		await page.waitForFunction(() =>
			document.querySelectorAll(".modal.show").length === 1 &&
			document.querySelectorAll(".modal-backdrop").length === 1
		);
		assert(await page.evaluate(() => window.cur_dialog?.confirm_dialog));
		assert(!await trigger.evaluate(el => el === document.activeElement));
		await modal.locator(".btn-secondary").click();
		await page.locator(".modal:visible").waitFor({ state: "hidden" });
		await page.evaluate(() => frappe.after_ajax());
		assert.deepEqual(requests, []);
	} finally {
		await page.unroute(methods, intercept);
	}
}
