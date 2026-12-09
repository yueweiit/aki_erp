// Run with a built Bench and Playwright. All requests use synthetic workbooks in memory.
import assert from "node:assert/strict";
import {execFileSync} from "node:child_process";
import {readFile} from "node:fs/promises";
import path from "node:path";
import {fileURLToPath} from "node:url";

const {chromium} = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const app = fileURLToPath(new URL("../", import.meta.url));
const bench = path.resolve(app, "../..");
const framework = path.join(bench, "apps/frappe/frappe/public");
const assets = JSON.parse(await readFile(path.join(bench, "sites/assets/assets.json"), "utf8"));
const desk_css = path.join(framework, assets["desk.bundle.css"].replace("/assets/frappe/", ""));
const read_messages = [
	"import csv, gettext, json, sys",
	"from pathlib import Path",
	"messages = {}",
	"if Path(sys.argv[2]).is_file():",
	"    with open(sys.argv[2], 'rb') as f:",
	"        native = gettext.GNUTranslations(f)",
	"    for key in ['Search', 'Column {0}']:",
	"        messages[key] = native.gettext(key)",
	"with open(sys.argv[1], encoding='utf-8', newline='') as f:",
	"    for key, translation, *context in csv.reader(f):",
	"        messages[':'.join([key, *filter(None, context)])] = translation",
	"print(json.dumps(messages))",
].join("\n");
const messages = JSON.parse(execFileSync("python3", ["-c", read_messages,
	path.join(app, "client_akivision/translations/zh.csv"), path.join(bench, "sites/assets/locale/zh/LC_MESSAGES/frappe.mo"),
], {encoding: "utf8"}));

const order = ["公司", "客户名称", "客户订单号", "日期 (yyyy-mm-dd)", "交货日期 [delivery_date]",
	"产品\n代码（明细）", "货物名称 (明细) [items.item_name]", "数量 (明细)", "单位 (明细)", "含税单价 (明细) [items.rate]",
	"约定收款日期（付款计划）", "", "重复", "重复"];
const delivery = ["日期", "Customer's Purchase Order No", "客户", "产品代码", "Qty (Items)",
	"Unit (Items)", "Rate (Items)", "原送货单号 [custom_excel_delivery_no]"];
const customer = "用于核对超长客户名称的示例有限公司 (Historical Optical Components Co., Ltd.)";
const resizable_name = "这是一条随表格宽度变化而需要展开的测试名称";
const first = ["归档公司", customer, "PO-0007", "2024-08-07 00:00:00", "2024-09-01",
	"001034", "<b>镜头</b>", "0", "Pcs", "570.00", "hidden-only", "空表头有值", "甲", "乙"];
const books = {
	"Sales Order": {columns: order, rows: Array.from({length: 56}, (_, i) => {
		const values = first.slice();
		if (i > 1) values[2] = "PO-" + i;
		if (i === 1) {
			values[1] = "";
			values[3] = "2024-08-07 13:04:09";
			values[5] = "";
			values[9] = "";
			return {row: i + 2, values, zero_rate_columns: [9]};
		}
		if (i === 2) values[9] = "0";
		if (i >= 53) values[10] = "";
		return {row: i + 2, values};
	})},
	"Delivery Note": {columns: delivery, rows: [{row: 7, values: ["2024-08-08", "PO-8", "客户乙", "0009", "4", "箱", "80", "00015"]}]},
	// Headings produced by the Chinese Delivery Note exporter, including its child table label.
	delivery_zh: {columns: ["客户 [customer]", "客户名称 [custom_excel_customer_name]", "日期", "客户采购订单号", "送货单号",
		"产品代码 (销售出库明细)", "单位 (销售出库明细)", "数量 (销售出库明细)", "含税单价 (销售出库明细)"], rows: [
		{row: 2, values: ["C-01", "", "2024-08-08", "PO-01", "DN-001", "0009", "件", "0", "80.00"]},
		{row: 3, values: ["C-02", "客户乙", "2024-08-09", "PO-02", "DN-002", "0010", "箱", "4", "60.00"]},
	]},
	order_aliases: {columns: ["客户订单号", "产品代码 (明细)", "内部机种", "货物名称 (明细) [items.item_name]",
		"货物名称 (明细)", "不含税单价 (明细) [items.rate]", "货币 [currency]", "价目表币种 [price_list_currency]"], rows: [
		{row: 2, values: ["PO-1", "", "1034", "", "原表商品", "100.00", "CNY", "EUR"]},
		{row: 3, values: ["PO-2", "001036", "1036", "标准名称", "别名", "100.00", "USD", "EUR"]},
		{row: 4, values: ["PO-3", "", "", "", "", "0.00", "", "EUR"]},
		{row: 5, values: ["PO-4", "", "", "", "", "", "USD", "EUR"]},
	]},
	short_names: {columns: ["客户名称", "商品名称"], rows: Array.from({length: 51}, (_, i) =>
		({row: i + 2, values: ["客户甲", "镜头"]}))},
	resizable: {columns: ["客户名称", "商品名称"], rows: [{row: 2, values: [resizable_name, "镜头"]}]},
	ragged: {columns: ["客户订单号", "客户名称"], rows: [
		{row: 2, values: ["PO-7", "甲"]}, {row: 3, values: ["PO-8", "乙", "", "无表头末列"]},
	]},
	legacy: {columns: ["", "未识别字段", "客户", "客户"], rows: [{row: 19, values: ["旧值", "甲", "乙", "丙"]}]},
};

const browser = await chromium.launch({executablePath: process.env.CHROMIUM_EXECUTABLE_PATH || undefined});
try {
	const page = await browser.newPage({viewport: {width: 1366, height: 768}});
	const errors = [], reads = [];
	page.on("pageerror", error => errors.push(error.message));
	let task = "Sales Order", eligible = true;
	const shell = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
		+ '<div class="main-section"><div id="body"><main class="content page-container"><div class="page-actions"><div class="standard-actions">Actions</div></div>'
		+ '<div class="layout-main"><div class="layout-main-section-wrapper"><div class="layout-main-section layout-main-list frappe-card">'
		+ '<div class="page-form"><input value="saved customer"><select><option selected>Newest</option></select></div>'
		+ '<div class="frappe-list">Current rows</div></div></div></div></main></div></div>';
	await page.route("http://history.test/**", route => {
		const url = new URL(route.request().url());
		if (url.pathname === "/") return route.fulfill({contentType: "text/html", body: shell});
		if (url.pathname.endsWith(".get_list_history_source")) {
			return route.fulfill({json: {message: eligible ? {data_import: task, archived: true} : null}});
		}
		if (!url.pathname.endsWith(".get_history")) return route.abort();
		const args = url.searchParams, book = books[args.get("data_import")];
		const term = args.get("search").toLowerCase(), start = Number(args.get("start"));
		const rows = book.rows.filter(row => row.values.some(v => v.toLowerCase().includes(term)));
		reads.push({start, term});
		return route.fulfill({json: {message: {
			file_name: "历史.xlsx", sheet: "原表", columns: book.columns, total: book.rows.length,
			rows: rows.slice(start, start + 50), matched: rows.length, start, page_size: 50, archived: true,
		}}});
	});

	async function open(doctype, source = doctype, lang = "zh") {
		task = source;
		await page.goto("http://history.test/");
		await page.addStyleTag({path: desk_css});
		await page.addStyleTag({path: path.join(app, "client_akivision/public/css/desk_layout.css")});
		await page.addStyleTag({content: ".page-container {display:block!important; margin-inline: min(14vw, 190px) 12px}"});
		await page.addScriptTag({path: path.join(framework, "js/lib/jquery/jquery.min.js")});
		await page.addScriptTag({path: path.join(framework, "js/frappe/format.js")});
		await page.evaluate(({doctype, translations}) => {
			window.client_akivision = {};
			window.frappe = {provide() {}, _messages: translations, listview_settings: {[doctype]: {}},
				dom: {get_unique_id: () => "fixture"}, ui: {keys: {get_key: () => "", handlers: {}}},
				show_alert() {}};
			window.view = {doctype, view_name: "List", page: {wrapper: $("main"), page_form: $(".page-form")},
				$frappe_list: $(".frappe-list"), set_result_height() {}};
		}, {doctype, translations: lang === "zh" ? messages : {}});
		await page.addScriptTag({path: path.join(framework, "js/frappe/translate.js")});
		for (const file of ["sales_import_history.js", "sales_history_list.js"]) {
			await page.addScriptTag({path: path.join(app, "client_akivision/public/js", file)});
		}
		await page.evaluate(() => frappe.listview_settings[view.doctype].onload(view));
	}

	const tab = name => page.getByRole("tab", {name, exact: true});
	const button = name => page.getByRole("button", {name, exact: true});
	const headers = () => page.locator(".aki-history-table thead th").allTextContents();
	const values = (row = 0) => page.locator(".aki-history-table tbody tr").nth(row).locator("td").allTextContents();
	const range = name => page.getByText(name, {exact: true}).waitFor();

	await open("Sales Order");
	await tab("现有单据").waitFor();
	assert.equal(await tab("现有单据").getAttribute("aria-selected"), "true");
	assert.equal(await page.locator(".page-form [role=tab]").count(), 0);
	await tab("现有单据").focus();
	await page.keyboard.press("ArrowRight");
	await range("第 1–50 条，共 56 条");
	assert.deepEqual(await headers(), ["客户订单号", "客户名称", "订单日期", "产品代码", "商品名称", "数量 / 单位", "含税单价"]);
	assert.deepEqual(await values(), ["PO-0007", customer, "2024-08-07", "001034", "<b>镜头</b>", "0 Pcs", "570.00"]);
	assert.deepEqual((await page.locator(".aki-history-table tbody tr").nth(1).locator("td").allTextContents()).slice(0, 4),
		["PO-0007", "", "2024-08-07 13:04:09", ""]);
	assert.equal((await values(1)).at(-1), "0 原表空白");
	assert.equal((await values(2)).at(-1), "0");
	await button("查看全部原列").click();
	const rate_index = order.indexOf("含税单价 (明细) [items.rate]");
	assert.equal((await values(1))[rate_index], "");
	assert.equal((await values(2))[rate_index], "0");
	await button("返回常用明细").click();
	assert.equal(await page.locator(".aki-history-grid b").count(), 0);
	assert.equal(await page.locator(".page-form").isVisible(), false);
	assert.equal(await page.locator(".standard-actions").isVisible(), false);
	const long_name = button(customer).first();
	assert.ok(await long_name.evaluate(el => el.scrollWidth > el.clientWidth));
	const collapsed_height = (await long_name.boundingBox()).height;
	await long_name.focus();
	await page.keyboard.press("Enter");
	assert.equal(await long_name.getAttribute("aria-expanded"), "true");
	assert.ok((await long_name.boundingBox()).height > collapsed_height);
	await long_name.click();
	const head = page.locator(".aki-history-table thead");
	assert.ok(await head.evaluate(el => el.offsetHeight < 50));
	await page.setViewportSize({width: 1198, height: 526});
	assert.ok(await page.locator(".aki-history-grid").evaluate(el => el.clientWidth >= el.scrollWidth - 1));
	assert.match(await page.getByRole("link", {name: "下载 Excel 原件"}).getAttribute("href"), /download_source\?data_import=Sales\+Order$/);

	const search = page.getByRole("searchbox");
	await search.fill("hidden-only");
	await search.press("Enter");
	await range("第 1–50 条，共 53 条");
	await button("下一页").click();
	await range("第 51–53 条，共 53 条");
	const before = reads.length;
	await button("查看全部原列").click();
	const blank_heading = await page.evaluate(() => __("Column {0}", [12]));
	assert.deepEqual((await headers()).slice(1), order.map(v => v || blank_heading));
	assert.equal(await page.locator(".aki-history-table tbody th").first().textContent(), "52");
	assert.equal((await values())[3], "2024-08-07 00:00:00");
	assert.deepEqual((await values()).slice(-3), ["空表头有值", "甲", "乙"]);
	assert.equal(await search.inputValue(), "hidden-only");
	await button("返回常用明细").click();
	await range("第 51–53 条，共 53 条");
	assert.equal(reads.length, before);
	await search.fill("absent");
	await search.press("Enter");
	await range("没有匹配的 Excel 行");
	await search.fill("");
	await search.press("Enter");
	await range("第 1–50 条，共 56 条");

	await page.setViewportSize({width: 390, height: 800});
	const grid = page.locator(".aki-history-grid");
	assert.ok(await grid.evaluate(el => el.scrollWidth > el.clientWidth));
	assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
	assert.ok(await page.locator(".main-section").evaluate(el => el.scrollWidth <= el.clientWidth + 1));
	await button("查看全部原列").click();
	const frozen = await grid.evaluate(el => {
		el.scrollTop = 120;
		el.scrollLeft = 250;
		const corner = el.querySelector("thead th").getBoundingClientRect(), box = el.getBoundingClientRect();
		return el.scrollTop > 0 && el.scrollLeft > 0 && Math.abs(corner.top - box.top) < 2 && Math.abs(corner.left - box.left) < 2;
	});
	assert.ok(frozen);
	await tab("现有单据").click();
	assert.equal(await page.locator(".page-form input").inputValue(), "saved customer");
	assert.equal(await page.locator(".page-form select").inputValue(), "Newest");
	assert.ok(await page.locator(".frappe-list").isVisible());

	await open("Delivery Note", "Delivery Note", "en");
	await tab("Archived sales records").click();
	await range("Rows 1–1 of 1");
	assert.deepEqual(await headers(), ["Delivery Note No", "Customer Name", "Delivery Note Date", "Customer PO No", "Product Code", "Quantity / Unit", "Unit Price"]);
	assert.deepEqual(await values(), ["00015", "客户乙", "2024-08-08", "PO-8", "0009", "4 箱", "80"]);
	assert.ok(await head.locator("th").evaluateAll(cells => cells.every(cell => cell.scrollWidth <= cell.clientWidth + 1)));
	await page.setViewportSize({width: 1366, height: 768});
	assert.ok(await grid.evaluate(el => el.clientWidth >= el.scrollWidth - 1));
	await open("Delivery Note", "delivery_zh");
	await tab("历史台账").click();
	await range("第 1–2 条，共 2 条");
	assert.deepEqual(await headers(), ["送货单号", "客户名称", "送货日期", "客户订单号", "产品代码", "数量 / 单位", "含税单价"]);
	assert.deepEqual(await values(), ["DN-001", "C-01", "2024-08-08", "PO-01", "0009", "0 件", "80.00"]);
	assert.equal((await values(1))[1], "客户乙");

	await open("Sales Order", "order_aliases");
	await tab("历史台账").click();
	await range("第 1–4 条，共 4 条");
	assert.deepEqual(await headers(), ["客户订单号", "产品代码", "内部机种", "商品名称", "不含税单价"]);
	assert.deepEqual(await values(), ["PO-1", "", "1034", "原表商品", "100.00 CNY"]);
	assert.deepEqual(await values(1), ["PO-2", "001036", "1036", "标准名称", "100.00 USD"]);
	assert.equal((await values(2)).at(-1), "0.00");
	assert.equal((await values(3)).at(-1), "");
	await button("查看全部原列").click();
	assert.deepEqual((await headers()).slice(1), books.order_aliases.columns);
	assert.deepEqual(await values(1), books.order_aliases.rows[1].values);

	for (const [caption, expected] of [
		["Tax-exclusive Unit Price (Delivery Note Item)", "Tax Exclusive Price"],
		["不含税单价（销售出库明细）", "Tax Exclusive Price"],
		["参考含税报价 [items.rate]", "Unit Price"],
	]) {
		books.price = {columns: [caption, "Price List Currency"], rows: [{row: 2, values: ["50", "EUR"]}]};
		await open("Delivery Note", "price", "en");
		await tab("Archived sales records").click();
		await range("Rows 1–1 of 1");
		assert.deepEqual(await headers(), [expected]);
		assert.deepEqual(await values(), ["50"]);
	}

	await open("Sales Order", "ragged");
	await tab("历史台账").click();
	await range("第 1–2 条，共 2 条");
	await button("查看全部原列").click();
	const fourth_column = await page.evaluate(() => __("Column {0}", [4]));
	assert.equal((await headers()).at(-1), fourth_column);
	assert.deepEqual(await values(), ["PO-7", "甲", "", ""]);
	await search.fill("无表头末列");
	await search.press("Enter");
	await range("第 1–1 条，共 1 条");
	assert.equal((await values()).at(-1), "无表头末列");

	await open("Sales Order", "short_names");
	await tab("历史台账").click();
	await range("第 1–50 条，共 51 条");
	assert.equal(await grid.getByRole("button").count(), 0);
	await grid.focus();
	await page.keyboard.press("Tab");
	assert.ok(await button("下一页").evaluate(el => el === document.activeElement));
	await page.keyboard.press("Enter");
	await range("第 51–51 条，共 51 条");

	await open("Sales Order", "resizable");
	await tab("历史台账").click();
	await range("第 1–1 条，共 1 条");
	assert.equal(await button(resizable_name).count(), 0);
	await page.setViewportSize({width: 390, height: 800});
	await button(resizable_name).focus();
	await page.keyboard.press("Space");
	assert.equal(await button(resizable_name).getAttribute("aria-expanded"), "true");
	await page.setViewportSize({width: 1366, height: 768});
	await button(resizable_name).waitFor({state: "detached"});
	assert.ok(await grid.getByText(resizable_name, {exact: true}).evaluate(el => el === document.activeElement));

	await open("Sales Order", "legacy");
	await tab("历史台账").click();
	await range("第 1–1 条，共 1 条");
	assert.equal(await button("查看全部原列").isVisible(), false);
	assert.deepEqual(await values(), ["旧值", "甲", "乙", "丙"]);

	await open("Sales Order");
	await page.evaluate(async book => {
		let size = book.rows.length;
		let archived = false;
		let confirmation = {currency: "", revision: 0};
		window.reviewArchivedWorkbook = () => { archived = true; };
		book.rows[0].values.push("预览中的末列");
		frappe.call = async ({args, method, type}) => {
			if (method.endsWith(".confirm_archive_currency")) {
				window.currencyChange = {args, type};
				confirmation = {currency: args.currency, reason: args.reason, revision: confirmation.revision + 1};
				return {message: confirmation};
			}
			if (args.search === "retry") throw new Error("fixture read error");
			if (args.start === 50) size = 8;
			const rows = book.rows.slice(0, size).slice(args.start, args.start + 50);
			return {message: {...book, sheet: "原表", file_name: "预览.xlsx", total: size,
				rows: archived ? rows : rows.map(row => ({row: row.row, values: row.values})), matched: size,
					start: args.start, page_size: 50, archived, can_archive: !archived, can_confirm_currency: archived,
					source_hash: "fixture-hash", currency_confirmation: confirmation}};
		};
		frappe.ui.Dialog = class {
			constructor(options) {
				this.$wrapper = $("<section>", {role: "dialog", "aria-label": options.title}).appendTo("body");
				this.fields_dict = {};
				for (const field of options.fields) {
					const wrapper = $("<div>").appendTo(this.$wrapper);
					const input = field.fieldtype === "HTML" ? null : $("<input>", {"aria-label": field.label})
						.val(field.default || "").appendTo(wrapper);
					this.fields_dict[field.fieldname] = {$wrapper: wrapper, input};
				}
				this.primary = $("<button>").appendTo(this.$wrapper);
				if (options.primary_action) {
					this.set_primary_action(options.primary_action_label, () => options.primary_action({
						currency: this.fields_dict.currency.input.val(), reason: this.fields_dict.reason.input.val(),
					}));
				}
			}
			show() {}
			hide() { this.$wrapper.remove(); }
			get_primary_btn() { return this.primary; }
			set_primary_action(label, action) { this.primary.removeClass("hide").text(label).off("click").on("click", action); }
		};
		await client_akivision.open_sales_history({doc: {name: "fixture", reference_doctype: "Sales Order"}});
	}, books["Sales Order"]);
	await range("归档 56 行");
	assert.equal((await headers())[0], "原 Excel 行号");
	assert.equal((await values()).at(-1), "预览中的末列");
	assert.equal((await values(1))[9], "");
	assert.equal(await page.getByRole("link", {name: "下载 Excel 原件"}).isVisible(), false);
	await button("下一页").click();
	await range("第 1–8 条，共 8 条");
	await search.fill("retry");
	await search.press("Enter");
	await range("暂时无法读取历史台账，请重新查询。");
	assert.equal(await button("归档 8 行").isVisible(), false);
	await search.fill("");
	await search.press("Enter");
	await button("归档 8 行").waitFor();
	assert.equal(await button("确认归档币种").isVisible(), false);
	await page.evaluate(() => reviewArchivedWorkbook());
	await search.press("Enter");
	await button("确认归档币种").waitFor();
	assert.equal((await values(1))[9], "");
	assert.equal((await values(2))[9], "0");
	await button("确认归档币种").click();
	const currency = page.getByRole("dialog", {name: "确认归档币种"});
	await currency.getByRole("textbox", {name: "货币"}).fill("CNY");
	await currency.getByRole("textbox", {name: "核对依据"}).fill("已核对原销售合同");
	await currency.getByRole("button", {name: "保存确认"}).click();
	await range("原表空白币种已确认为 CNY");
	assert.deepEqual(await page.evaluate(() => currencyChange), {
		type: "POST", args: {data_import: "fixture", currency: "CNY", reason: "已核对原销售合同",
			source_hash: "fixture-hash", revision: 0},
	});
	await button("确认归档币种").click();
	await currency.getByRole("textbox", {name: "货币"}).fill("");
	await currency.getByRole("textbox", {name: "核对依据"}).fill("撤销币种确认");
	await currency.getByRole("button", {name: "保存确认"}).click();
	await page.getByText("原表空白币种已确认为 CNY", {exact: true}).waitFor({state: "hidden"});
	assert.deepEqual(await page.evaluate(() => [currencyChange.args.currency, currencyChange.args.revision]), ["", 1]);
	eligible = false;
	await open("Sales Order");
	await page.waitForFunction(() => view._aki_sales_history_scope.retry === null);
	assert.equal(await page.getByRole("tab").count(), 0);
	assert.deepEqual(errors, []);
	console.log("Sales history browser checks passed for lists, column switching, paging, narrow screens and archive preview.");
} finally {
	await browser.close();
}
