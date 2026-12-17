import assert from "node:assert/strict";

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE
	|| "/workspace/development/erpnext.official/node_modules/playwright/index.mjs");
const baseUrl = process.env.ERP_SITE_URL || process.env.BASE_URL || "http://aki_test.localhost:8300";
const executablePath = process.env.CHROMIUM_EXECUTABLE_PATH || process.env.PLAYWRIGHT_CHROMIUM_PATH
	|| "/usr/bin/chromium-headless-shell";
const browser = await chromium.launch({ headless: true, executablePath, args: ["--no-sandbox"] });
const page = await browser.newPage({ viewport: { width: 1440, height: 1000 } });
const result = { base_url: baseUrl, lists: [], console_errors: [], page_errors: [], http_errors: [] };
const moduleButton = label => page.locator(`#custom-filters-right-sidebar button[data-icon-label="${label}"]`);

page.on("console", (message) => {
	if (message.type() === "error") result.console_errors.push(message.text());
});
page.on("pageerror", (error) => result.page_errors.push(error.message));
page.on("response", (response) => {
	if (response.status() >= 400) result.http_errors.push({ status: response.status(), url: response.url() });
});

function isBesideLabel(dot) {
	const anchor = dot.previousElementSibling;
	const label = anchor?.querySelector(".sidebar-item-label");
	if (!dot.matches("a[href]") || !anchor?.matches("a.item-anchor") || !label) return false;
	const link = anchor.parentElement.getBoundingClientRect();
	const range = document.createRange();
	range.selectNodeContents(label);
	const text = range.getBoundingClientRect();
	const labelBox = label.getBoundingClientRect();
	const mark = dot.getBoundingClientRect();
	const gap = getComputedStyle(anchor).direction === "rtl"
		? Math.max(text.left, labelBox.left) - mark.right
		: mark.left - Math.min(text.right, labelBox.right);
	return mark.width > 0 && mark.height > 0 && mark.left >= link.left && mark.right <= link.right
		&& mark.top >= link.top && mark.bottom <= link.bottom && gap >= 0 && gap <= 8
		&& Math.abs(mark.top + mark.height / 2 - link.top - link.height / 2) <= 1;
}

async function checkFilteredShortcuts() {
	const shortcuts = await page.evaluate(async () => {
		const sidebar = frappe.app.sidebar;
		const submitted = JSON.stringify([["Delivery Note", "docstatus", "=", 1]]);
		const selling = JSON.stringify({ sidebar: "Selling" });
		const entries = [
			{ label: "Submitted", filters: submitted },
			{ label: "Selling", route_options: selling },
			{ label: "Submitted in Selling", route_options: JSON.stringify({ sidebar: "Selling", docstatus: 1 }) },
			{ label: "Submitted with tab", tab: "items", filters: submitted },
			{ label: "Selling with tab", tab: "items", route_options: selling },
		].map(options => sidebar.make_sidebar_item({
			container: sidebar.$items_container,
			item: { type: "Link", link_type: "DocType", link_to: "Delivery Note", ...options },
		}));
		try {
			await window.clientAkivisionRefreshAutoFulfilmentBadges();
			return entries.map(({ wrapper }) => {
				const link = wrapper[0].querySelector("a.item-anchor");
				const query = link.search || link.hash.split("?")[1];
				const options = Object.fromEntries(new URLSearchParams(query));
				return [options, link.parentElement.querySelectorAll(":scope > .auto-fulfilment-badge").length];
			});
		} finally {
			entries.forEach(entry => entry.wrapper.remove());
		}
	});
	assert.deepEqual(shortcuts, [
		[{ docstatus: "1" }, 0],
		[{ sidebar: "Selling" }, 1],
		[{ sidebar: "Selling", docstatus: "1" }, 0],
		[{ docstatus: "1" }, 0],
		[{ sidebar: "Selling" }, 1],
	]);
}

async function checkMenuTypes() {
	const types = await page.evaluate(() => Object.values(window.client_akivision.unreadDraftTypes));
	for (const doctype of ["Purchase Order", "Purchase Receiving Notice", "Purchase Receipt", "Quality Inspection", "Stock Entry"]) {
		assert(types.includes(doctype), `${doctype} must use the shared badge rules`);
	}
	const badges = await page.evaluate(async types => {
		const sidebar = frappe.app.sidebar;
		const entries = types.map(doctype => sidebar.make_sidebar_item({
			container: sidebar.$items_container,
			item: {type: "Link", link_type: "DocType", link_to: doctype, label: doctype},
		}));
		try {
			await window.clientAkivisionRefreshAutoFulfilmentBadges();
			return entries.map(({wrapper}) => {
				const link = wrapper[0].querySelector(".item-anchor");
				const badge = link.nextElementSibling;
				return [link.pathname, badge.pathname, badge.textContent];
			});
		} finally {
			entries.forEach(entry => entry.wrapper.remove());
		}
	}, types);
	assert.deepEqual(badges, types.map(doctype => {
		const slug = doctype.toLowerCase().replaceAll(" ", "-");
		return ["/desk/" + slug, "/desk/aki-unread-drafts/" + slug, "99+"];
	}));
}

async function checkConcurrentRefreshes(link) {
	const counts = await link.evaluate(async (anchor) => {
		const countBadges = () => [
			anchor.parentElement.querySelectorAll(":scope > .auto-fulfilment-badge").length,
			document.querySelectorAll("#custom-filters-right-sidebar [data-icon-label='Selling'][data-aki-module-unread]").length,
		];
		function refreshWith(reply) {
			const call = frappe.call;
			try {
				frappe.call = () => reply;
				return window.clientAkivisionRefreshAutoFulfilmentBadges();
			} finally {
				frappe.call = call;
			}
		}
		const unread = { message: { delivery_note: 1 } };
		const clear = { message: { delivery_note: 0 } };
		await Promise.all([
			refreshWith(Promise.resolve(unread)),
			refreshWith(Promise.reject(new Error("Simulated count request failure"))),
		]);
		const afterFailure = countBadges();

		let finishOlder;
		const older = refreshWith(new Promise(resolve => { finishOlder = resolve; }));
		await refreshWith(Promise.resolve(clear));
		finishOlder(unread);
		await older;
		return [afterFailure, countBadges()];
	});
	assert.deepEqual(counts, [[1, 1], [0, 0]], "Keep both navigation levels in sync across failures and out-of-order replies");
}

async function checkFolderBadges(selling) {
	const visible = await selling.evaluate(async button => {
		const previous = frappe.boot.desktop_icons;
		const root = previous.find(icon => icon.label === button.dataset.iconLabel);
		const folder = {...root, icon_type: "Folder"};
		const stockChild = {...previous.find(icon => icon.label === "Stock"), parent_icon: root.label};
		const buyingChild = {label: "Buying", parent_icon: root.label, link_type: "Workspace Sidebar"};
		const hiddenChild = {...stockChild, hidden: 1};
		const cases = [
			[folder, buyingChild],
			[root, buyingChild],
			[folder, stockChild],
			[folder, hiddenChild],
			[root, hiddenChild],
		];
		const states = [];
		try {
			for (const icons of cases) {
				frappe.boot.desktop_icons = icons;
				await window.clientAkivisionRefreshAutoFulfilmentBadges();
				states.push(button.hasAttribute("data-aki-module-unread"));
			}
			return states;
		} finally {
			frappe.boot.desktop_icons = previous;
			await window.clientAkivisionRefreshAutoFulfilmentBadges();
		}
	});
	assert.deepEqual(visible, [false, false, true, false, true]);
}

async function checkModuleBadges(setUnread) {
	const selling = moduleButton("Selling");
	const stock = moduleButton("Stock");
	const marked = button => button.getAttribute("data-aki-module-unread");
	const refresh = () => page.evaluate(() => window.clientAkivisionRefreshAutoFulfilmentBadges());
	setUnread({delivery_note: 2});
	await refresh();
	assert.equal(await marked(selling), "");
	assert.equal(await marked(stock), "");
	assert.equal(await marked(moduleButton("Buying")), null);
	const names = await selling.evaluate(button => {
		const label = __(button.dataset.iconLabel);
		return {label, unread: __("{0} has unread drafts", [label])};
	});
	await page.evaluate(() => window.CustomFiltersRightSidebar.setup_tooltips());
	await selling.hover();
	await page.waitForFunction(() =>
		document.querySelector('#custom-filters-right-sidebar button[data-icon-label="Selling"]')?.hasAttribute("aria-describedby"));
	assert.equal(await page.getByRole("button", {name: names.unread, exact: true}).and(selling).count(), 1);
	await selling.evaluate(button => $(button).tooltip("hide"));
	const withDot = await selling.boundingBox();
	assert.equal(await selling.locator(".custom-filters-right-sidebar-item-icon").evaluate(icon =>
		getComputedStyle(icon, "::after").width), "8px");

	await stock.press("Enter");
	await page.waitForFunction(() => frappe.app.sidebar.workspace_title?.toLowerCase() === "stock");
	assert.equal(await marked(selling), "");
	assert.equal(await marked(stock), "");
	await page.evaluate(() => frappe.app.sidebar.setup("Selling"));

	const restored = await selling.evaluate(async button => {
		const replacement = button.cloneNode(true);
		replacement.removeAttribute("data-aki-module-unread");
		replacement.setAttribute("aria-label", __(button.dataset.iconLabel));
		button.replaceWith(replacement);
		await new Promise(requestAnimationFrame);
		const marked = replacement.hasAttribute("data-aki-module-unread");
		replacement.replaceWith(button);
		return marked;
	});
	assert(restored, "A rebuilt module button must regain its unread dot");

	const stockShortcuts = await stock.evaluate(async button => {
		const sidebar = frappe.boot.workspace_sidebar_item.stock;
		const previous = sidebar.items;
		const link = {type: "Link", link_type: "DocType", link_to: "Delivery Note"};
		const cases = [
			[{...link, filters: '[["Delivery Note","docstatus","=",1]]'}],
			[{...link, tab: "items", filters: '[["Delivery Note","docstatus","=",1]]'}],
			[{...link, route_options: '{"docstatus":1}'}],
			[{...link, route_options: '{"sidebar":"Stock"}'}],
			[{type: "Link", link_type: "URL", url: "/app/delivery-note/view/list?sidebar=Stock"}],
			[{type: "Link", link_type: "URL", url: "/app/delivery-note/view/list#items?docstatus=1"}],
			[],
		];
		const visible = [];
		try {
			for (const items of cases) {
				sidebar.items = items;
				await window.clientAkivisionRefreshAutoFulfilmentBadges();
				visible.push(button.hasAttribute("data-aki-module-unread"));
			}
			return visible;
		} finally {
			sidebar.items = previous;
			await window.clientAkivisionRefreshAutoFulfilmentBadges();
		}
	});
	assert.deepEqual(stockShortcuts, [false, false, false, true, true, false, false]);
	await checkFolderBadges(selling);

	await page.setViewportSize({width: 390, height: 844});
	assert(!(await selling.isVisible()), "The module bar follows its existing mobile visibility");
	await page.setViewportSize({width: 1440, height: 1000});
	setUnread({delivery_note: 1});
	await refresh();
	assert.equal(await marked(selling), "");
	assert.equal(await marked(stock), "");
	setUnread({delivery_note: 0});
	await refresh();
	assert.equal(await marked(selling), null);
	assert.equal(await marked(stock), null);
	assert.equal(await selling.getAttribute("aria-label"), names.label);
	const withoutDot = await selling.boundingBox();
	assert.equal(withoutDot.width, withDot.width);
	assert.equal(withoutDot.height, withDot.height);
}

// Exercise the actual sidebar without opening documents or changing anyone's read receipts.
async function checkSidebarBadges() {
	const endpoint = "**/api/method/client_akivision.utils.auto_draft_read.get_unread_auto_draft_counts";
	const settings = "**/api/method/frappe.model.utils.user_settings.save";
	const pages = "**/api/method/client_akivision.utils.auto_draft_read.get_unread_draft_page";
	let unread = 1;
	let moduleCounts;
	const doctypes = ["Delivery Note", "Sales Order", "Work Order", "Material Request", "China Sales Settlement",
		"Purchase Follow Up", "Purchase Order", "Purchase Receiving Notice", "Purchase Receipt", "Quality Inspection", "Stock Entry"];
	await page.route(endpoint, (route) => route.fulfill({json: {message: moduleCounts || Object.fromEntries(
		doctypes.map(doctype => [doctype.toLowerCase().replaceAll(" ", "_"), unread])
	)}}));
	await page.route(pages, route => {
		const args = new URLSearchParams(route.request().postData());
		const size = Number(args.get("page_size")), start = (Number(args.get("page")) - 1) * size;
		const rows = Array.from({length: Math.max(0, Math.min(unread - start, size))}, (_, i) => ({
			name: "QA-UNREAD-" + (start + i + 1), creation: "2026-12-11 09:00:00",
			po_no: "QA-PO", customer: "QA customer",
		}));
		return route.fulfill({json: {message: {rows, total: unread}}});
	});
	await page.route(settings, (route) => {
		const args = new URLSearchParams(route.request().postData());
		return route.fulfill({ json: { message: JSON.parse(args.get("user_settings")) } });
	});
	try {
		await page.goto(`${baseUrl}/desk/selling`, {waitUntil: "domcontentloaded"});
		const link = page.locator('.body-sidebar .sidebar-items a.item-anchor[href="/desk/delivery-note"]').first();
		await link.waitFor();
		const dot = link.locator("xpath=following-sibling::a[contains(@class,'auto-fulfilment-badge')]");
		const row = link.locator("xpath=ancestor::*[contains(@class,'sidebar-item-container')][1]");
		await dot.waitFor();
		assert(await dot.evaluate(isBesideLabel), "Selling badge must be beside its own label");
		for (const n of [1, 99, 100, 101]) {
			unread = n;
			await page.evaluate(() => window.clientAkivisionRefreshAutoFulfilmentBadges());
			assert.equal(await dot.textContent(), n > 99 ? "99+" : String(n));
			assert((await dot.getAttribute("aria-label")).includes(String(n)));
			assert.equal(await dot.getAttribute("title"), await dot.getAttribute("aria-label"));
		}
		await dot.focus();
		await page.keyboard.press("Enter");
		await page.waitForURL("**/desk/aki-unread-drafts/delivery-note");
		const results = page.locator(".aki-unread-drafts:visible");
		await results.getByRole("link", {name: "QA-UNREAD-1", exact: true}).waitFor();
		assert.equal(await results.locator("tbody a").count(), 20);
		const sizes = results.locator("select");
		assert.deepEqual(await sizes.locator("option").allTextContents(), ["20", "100", "500"]);
		await sizes.selectOption("100");
		await results.getByRole("link", {name: "QA-UNREAD-100", exact: true}).waitFor();
		await results.locator("button[data-page='2']").click();
		await results.getByRole("link", {name: "QA-UNREAD-101", exact: true}).waitFor();
		unread = 100;
		await page.evaluate(() => $(document).trigger("aki-unread-drafts-refresh"));
		await results.getByRole("link", {name: "QA-UNREAD-1", exact: true}).waitFor();
		await sizes.selectOption("500");
		await page.waitForFunction(() => document.querySelector(".aki-unread-drafts select")?.value === "500");
		await page.evaluate(() => frappe.app.sidebar.setup("Selling"));
		await link.click();
		await page.waitForFunction(() => frappe.get_route()[1] === "Delivery Note");

		// Frappe can rebuild the sidebar without a route change. Stock uses a different label.
		await page.evaluate(() => frappe.app.sidebar.setup("Stock"));
		await dot.waitFor();
		assert(await dot.evaluate(isBesideLabel), "Stock alias must show the same unread indicator");
		await page.evaluate(() => frappe.app.sidebar.setup("Selling"));
		await page.evaluate(() => window.clientAkivisionRefreshAutoFulfilmentBadges());
		assert.equal(await dot.count(), 1);
		assert.equal(await page.locator('a[href="/desk/sales-order-entry"] .auto-fulfilment-badge').count(), 0);

		const rebuilt = await dot.evaluate(async previous => {
			const sidebar = frappe.app.sidebar;
			const href = previous.previousElementSibling.getAttribute("href");
			if (frappe.boot.developer_mode) {
				sidebar.editor.start();
				sidebar.editor.discard_button[0].click();
			} else {
				sidebar.make_sidebar();
			}
			await new Promise(requestAnimationFrame);
			const link = sidebar.$items_container[0].querySelector(`a.item-anchor[href="${href}"]`);
			return { replaced: !previous.isConnected, badges: link?.parentElement.querySelectorAll(".auto-fulfilment-badge").length };
		});
		assert.deepEqual(rebuilt, { replaced: true, badges: 1 }, "Rebuilt menus must regain their cached badge");
		await checkFilteredShortcuts();
		await checkMenuTypes();
		await page.setViewportSize({width: 390, height: 844});
		await page.evaluate(() => frappe.app.sidebar.open());
		assert(await dot.evaluate(isBesideLabel), "Mobile badge must stay within its menu row");
		await page.setViewportSize({width: 1440, height: 1000});

		const withDot = await row.boundingBox();
		unread = 0;
		await page.evaluate(() => window.clientAkivisionRefreshAutoFulfilmentBadges());
		await dot.waitFor({ state: "detached" });
		const withoutDot = await row.boundingBox();
		assert.equal(withoutDot.height, withDot.height, "Unread status must not create another menu row");
		await checkConcurrentRefreshes(link);
		await checkModuleBadges(counts => { moduleCounts = counts; });
		result.module_badges_checked = true;
	} finally {
		await page.unroute(endpoint);
		await page.unroute(settings);
		await page.unroute(pages);
	}
}

try {
	if (process.env.ERP_SESSION_ID) {
		await page.context().addCookies([{ name: "sid", value: process.env.ERP_SESSION_ID, url: baseUrl }]);
	} else {
		await page.goto(`${baseUrl}/login`, { waitUntil: "domcontentloaded" });
		await page.locator("#login_email").fill(process.env.FRAPPE_USER || "Administrator");
		await page.locator("#login_password").fill(process.env.FRAPPE_PASSWORD || "admin");
		await page.locator("button.btn-login").click();
		await page.waitForURL(/\/app|\/desk/, {timeout: 20000, waitUntil: "domcontentloaded"});
	}

	await checkSidebarBadges();
	result.sidebar_position_checked = true;
	const lists = process.argv.includes("--sidebar-only") ? [] : [["Work Order", "work-order"], ["Delivery Note", "delivery-note"]];
	for (const [doctype, route] of lists) {
		await page.goto(`${baseUrl}/app/${route}`, { waitUntil: "domcontentloaded" });
		await page.waitForTimeout(1600);
		const listState = await page.evaluate((doctype) => {
			const tabs = [...document.querySelectorAll(".desk-page .form-tabs, .navbar .nav-item, .page-head")];
			return {
			route: frappe.get_route(),
			badge_script_loaded: (frappe.boot?.doctype_js?.[doctype] || "").includes("auto_draft_read_badge"),
			red_dot_count: document.querySelectorAll(".auto-draft-unread-dot").length,
			red_dot_rows: [...document.querySelectorAll(".auto-draft-unread-dot")].map((dot) => ({
				text: dot.closest(".list-row-container")?.innerText || dot.closest(".list-row")?.innerText || "",
			})),
			topbar_dot_count: tabs.reduce((sum, node) => sum + node.querySelectorAll(".auto-fulfilment-badge").length, 0),
			listview_loaded: Boolean(frappe.views?.ListView && frappe.listview_settings?.[doctype]),
			};
		}, doctype);
		const dots = page.locator(`.body-sidebar .sidebar-items a.item-anchor:is([href="/desk/${route}"], [href="/app/${route}"]) + .auto-fulfilment-badge`);
		listState.sidebar_dot_count = await dots.count();
		listState.sidebar_dot_inline = !!listState.sidebar_dot_count && await dots.first().evaluate(isBesideLabel);
		result.lists.push({ doctype, ...listState });
		if (doctype === "Delivery Note" && listState.red_dot_count) {
			const row = page.locator(".auto-draft-unread-dot").first().locator("xpath=ancestor::*[contains(@class,'list-row-container') or contains(@class,'list-row')][1]");
			const documentLink = row.locator('a[href*="/desk/delivery-note/"], a[href*="/app/delivery-note/"]').first();
			result.delivery_note_name = await documentLink.getAttribute("href");
			await documentLink.click();
			await page.waitForTimeout(1800);
			result.opened_document_route = await page.evaluate(() => frappe.get_route());
			await page.goto(`${baseUrl}/app/delivery-note`, { waitUntil: "domcontentloaded" });
			await page.waitForTimeout(1400);
			result.delivery_note_red_dots_after_open = await page.locator(".auto-draft-unread-dot").count();
		}
	}

	console.log(JSON.stringify(result, null, 2));
} finally {
	await browser.close();
}
