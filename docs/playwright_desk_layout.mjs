// Read-only browser regression. Supply ERP_SITE_URL, ERP_USER and ERP_PASSWORD.
// PLAYWRIGHT_MODULE and CHROMIUM_EXECUTABLE_PATH may select an existing install.
import assert from "node:assert/strict";
import fs from "node:fs/promises";

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const baseUrl = process.env.ERP_SITE_URL;
assert(baseUrl && process.env.ERP_USER && process.env.ERP_PASSWORD, "ERP login environment is required");
const browser = await chromium.launch({
	headless: true,
	...(process.env.CHROMIUM_EXECUTABLE_PATH ? { executablePath: process.env.CHROMIUM_EXECUTABLE_PATH } : {}),
	args: ["--no-sandbox"],
});
const result = { checks: [], errors: [] };

try {
	const page = await browser.newPage({ viewport: { width: 390, height: 1000 } });
	page.on("pageerror", (error) => result.errors.push(error.message));
	await page.goto(`${baseUrl}/login`);
	await page.fill("#login_email", process.env.ERP_USER);
	await page.fill("#login_password", process.env.ERP_PASSWORD);
	await page.click(".btn-login");
	await page.waitForURL("**/desk**");
	await page.waitForLoadState("networkidle");
	await page.evaluate(async () => {
		await frappe.require(["report.bundle.js", "report.bundle.css"]);
		const wrapper = frappe.container.add_page("desk-layout-regression");
		frappe.ui.make_app_page({ parent: wrapper, title: "Layout regression", single_column: true });
		frappe.container.change_to(wrapper);
		window.layoutRegression = { wrapper, originalSidebar: frappe.app.sidebar.sidebar_expanded };
	});

	async function createTable(columns) {
		await page.evaluate((count) => {
			const state = window.layoutRegression;
			state.table?.destroy();
			state.host?.remove();
			state.host = document.createElement("div");
			state.host.className = "report-wrapper";
			state.wrapper.page.main[0].appendChild(state.host);
			state.table = new window.DataTable(state.host, {
				columns: Array.from({ length: count }, (_, i) => ({ name: `Column ${i + 1}`, width: 160 })),
				data: Array.from({ length: 45 }, (_, row) => Array.from({ length: count }, (_, col) => row + col)),
				layout: "fixed",
				cellHeight: 33,
				showTotalRow: true,
			});
		}, columns);
		await page.waitForFunction(() => window.layoutRegression.table.bodyScrollable.querySelector(".dt-row"));
		await page.waitForTimeout(400);
	}

	async function check(label) {
		// Wait for CSS transitions and ResizeObserver callbacks, without forcing a resize event.
		await page.waitForTimeout(400);
		const state = await page.evaluate(() => {
			const dt = window.layoutRegression.table;
			const scroll = dt.bodyScrollable;
			const container = scroll.parentElement;
			const bar = container.querySelector(":scope > .client-datatable-scroll");
			const rect = (el) => el.getBoundingClientRect();
			return {
				viewport: innerWidth,
				pageScroll: document.documentElement.scrollWidth,
				bodyWidth: scroll.clientWidth,
				containerWidth: container.clientWidth,
				headerWidth: dt.header.clientWidth,
				footerWidth: dt.footer.clientWidth,
				overflowing: scroll.scrollWidth > scroll.clientWidth + 1,
				bar: bar && {
					hidden: bar.hidden,
					width: bar.clientWidth,
					height: bar.clientHeight,
					overflowX: getComputedStyle(bar).overflowX,
					left: rect(bar).left,
					anchorLeft: rect(container).left,
				},
			};
		});
		result.checks.push({ label, ...state });
		assert(state.bodyWidth > 0 && Math.abs(state.bodyWidth - state.containerWidth) <= 2, label);
		assert(Math.abs(state.bodyWidth - state.headerWidth) <= 2, `${label}: header`);
		assert(Math.abs(state.bodyWidth - state.footerWidth) <= 2, `${label}: footer`);
		assert(state.pageScroll <= state.viewport + 2, `${label}: page overflow`);
		assert(state.bar && state.bar.hidden === !state.overflowing, `${label}: proxy visibility`);
		if (!state.overflowing) return;
		assert(Math.abs(state.bar.width - state.bodyWidth) <= 2, `${label}: proxy width`);
		assert(Math.abs(state.bar.left - state.bar.anchorLeft) <= 2, `${label}: proxy position`);
		assert(state.bar.height >= 12 && ["auto", "scroll"].includes(state.bar.overflowX), `${label}: usable proxy`);
		await page.evaluate(() => {
			const bar = window.layoutRegression.table.bodyScrollable.parentElement.querySelector(".client-datatable-scroll");
			bar.scrollLeft = bar.scrollWidth;
		});
		await page.waitForTimeout(100);
		const end = await page.evaluate(() => {
			const dt = window.layoutRegression.table;
			const body = dt.bodyScrollable;
			const rightmost = (element) => Math.max(...Array.from(element.querySelectorAll(".dt-cell"), (cell) => cell.getBoundingClientRect().right));
			return { left: body.scrollLeft, maximum: body.scrollWidth - body.clientWidth,
				bodyRight: rightmost(body), headerRight: rightmost(dt.header), footerRight: rightmost(dt.footer) };
		});
		assert(Math.abs(end.left - end.maximum) <= 2, `${label}: proxy reaches last column`);
		assert(Math.abs(end.bodyRight - end.headerRight) <= 2, `${label}: scrolled header alignment`);
		assert(Math.abs(end.bodyRight - end.footerRight) <= 2, `${label}: scrolled footer alignment`);
		await page.evaluate(() => { window.layoutRegression.table.bodyScrollable.scrollLeft = 0; });
	}

	await createTable(12);
	for (const width of [390, 768, 1366, 1920, 1366, 390]) {
		await page.setViewportSize({ width, height: 1000 });
		await check(`wide table ${width}`);
	}
	await page.setViewportSize({ width: 1920, height: 1000 });
	for (let i = 0; i < 2; i++) {
		await page.evaluate(() => frappe.app.sidebar.toggle_width());
		await check(`sidebar toggle ${i + 1}`);
	}
	await createTable(2);
	await check("short table fits desktop");
	await page.setViewportSize({ width: 390, height: 1000 });
	await check("short table overflows narrow viewport");
	await page.setViewportSize({ width: 1920, height: 1000 });
	await check("short table fits after expansion");
	await page.evaluate(() => {
		const state = window.layoutRegression;
		state.table.destroy();
		state.host.remove();
		if (frappe.app.sidebar.sidebar_expanded !== state.originalSidebar) frappe.app.sidebar.toggle_width();
	});
	await page.waitForTimeout(200);
	assert.equal(await page.locator(".client-datatable-scroll").count(), 0, "removed tables release proxy bars");
	assert.deepEqual(result.errors, []);
	result.passed = true;
	console.log(JSON.stringify({ passed: true, checks: result.checks.length, errors: result.errors }));
} finally {
	if (process.env.ERP_LAYOUT_RESULT_PATH) {
		await fs.writeFile(process.env.ERP_LAYOUT_RESULT_PATH, JSON.stringify(result, null, 2));
	}
	await browser.close();
}
