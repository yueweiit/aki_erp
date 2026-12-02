// Read-only regression: legacy metadata changes stay in browser memory; no orders are saved.
import assert from "node:assert/strict";
import fs from "node:fs/promises";

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const baseUrl = process.env.ERP_SITE_URL;
assert(baseUrl, "ERP_SITE_URL is required");
assert(process.env.ERP_SESSION_ID || (process.env.ERP_USER && process.env.ERP_PASSWORD),
	"ERP login environment is required");
const result = { checks: [], errors: [] };
const browser = await chromium.launch({
	headless: true,
	...(process.env.CHROMIUM_EXECUTABLE_PATH ? { executablePath: process.env.CHROMIUM_EXECUTABLE_PATH } : {}),
	args: ["--no-sandbox"],
});

try {
	for (const legacy of [false, true]) {
		const label = legacy ? "legacy" : "current";
		const context = await browser.newContext({ viewport: { width: 1440, height: 1000 },
			permissions: ["clipboard-read", "clipboard-write"] });
		try {
			if (process.env.ERP_SESSION_ID) {
				await context.addCookies([{ name: "sid", value: process.env.ERP_SESSION_ID,
					url: baseUrl, httpOnly: true, sameSite: "Lax" }]);
			}
			const page = await context.newPage();
			page.on("pageerror", error => result.errors.push(error.message));
			if (!process.env.ERP_SESSION_ID) {
				await page.goto(`${baseUrl}/login`);
				await page.fill("#login_email", process.env.ERP_USER);
				await page.fill("#login_password", process.env.ERP_PASSWORD);
				await page.click(".btn-login");
				await page.waitForURL("**/desk**");
			} else {
				await page.goto(`${baseUrl}/desk`);
			}
			await page.waitForFunction(() => window.frappe?.boot?.user);
			await page.evaluate(async legacy => {
				await frappe.model.with_doctype("Sales Order");
				if (legacy) {
					const fields = frappe.get_meta("Sales Order").fields;
					const [po] = fields.splice(fields.findIndex(field => field.fieldname === "po_no"), 1);
					fields.splice(fields.findIndex(field => field.fieldname === "additional_info_section") + 1, 0, po);
					fields.forEach((field, index) => { field.idx = index + 1; });
				}
				const prototype = frappe.ui.form.Layout.prototype;
				const original = prototype.make_field;
				prototype.make_field = function (df, ...args) {
					const value = original.call(this, df, ...args);
					if (this.doctype === "Sales Order" && df.fieldname === "po_no") {
						const control = this.fields_dict.po_no;
						const properties = ["label", "hidden", "read_only", "permlevel", "reqd", "depends_on"];
						window.initialCustomerPo = { control, tab: control.tab, section: control.section,
							properties: Object.fromEntries(properties.map(key => [key, control.df[key]])) };
					}
					return value;
				};
				frappe.new_doc("Sales Order");
			}, legacy);
			await page.waitForFunction(() => window.cur_frm?.doc?.__islocal && window.initialCustomerPo
				&& cur_frm.fields_dict.po_no?.$wrapper.closest(".akv-so-header-grid").length);
			await page.evaluate(() => new Promise(resolve => frappe.after_ajax(resolve)));
			const check = (name, value) => {
				assert.ok(value, `${label}: ${name}`);
				result.checks.push(`${label}: ${name}`);
				console.log(`PASS ${label}: ${name}`);
			};
			const state = await page.evaluate(() => {
				const po = cur_frm.fields_dict.po_no;
				const customer = cur_frm.fields_dict.customer;
				return {
					initialTab: initialCustomerPo.tab?.df.fieldname,
					sameControl: initialCustomerPo.control === po,
					sameTab: po.tab === customer.tab,
					sameSection: po.section === customer.section,
					oldSectionReleased: initialCustomerPo.section === customer.section
						|| (!initialCustomerPo.section.fields_list.includes(po)
							&& !initialCustomerPo.section.fields_dict.po_no),
					registeredOnce: customer.section.fields_list.filter(field => field === po).length === 1
						&& cur_frm.layout.fields_list.filter(field => field === po).length === 1,
					propertiesPreserved: Object.entries(initialCustomerPo.properties)
						.every(([key, value]) => po.df[key] === value),
				};
			});
			if (legacy) check("form was built with the real legacy tab binding", state.initialTab === "more_info");
			check("same native control has consistent tab and section bindings",
				state.sameControl && state.sameTab && state.sameSection && state.oldSectionReleased && state.registeredOnce);
			check("field label and permission properties are preserved", state.propertiesPreserved);
			const input = page.locator('.akv-so-header-grid [data-fieldname="po_no"] input');
			check("customer order number is visible", await input.isVisible());
			await page.evaluate(() => cur_frm.fields_dict.customer.$input.focus());
			await page.keyboard.press("Tab");
			check("Tab from customer focuses customer order number", await input.evaluate(node => node === document.activeElement));
			await page.keyboard.press("Shift+Tab");
			check("reverse Tab returns to customer", await page.evaluate(() =>
				document.activeElement === cur_frm.fields_dict.customer.$input[0]));
			check("native layout navigation reaches customer order number", await page.evaluate(() => {
				cur_frm.layout.handle_tab("Sales Order", "customer", false);
				return document.activeElement === cur_frm.fields_dict.po_no.$input[0];
			}));
			await input.focus();
			await input.pressSequentially("PO-KEYBOARD-001");
			await input.press("Tab");
			await page.waitForFunction(() => cur_frm.doc.po_no === "PO-KEYBOARD-001");
			check("typed value reaches the native document", true);
			await page.evaluate(() => navigator.clipboard.writeText("PO-PASTE-002"));
			await input.focus();
			await input.press("Control+A");
			await input.press("Control+V");
			await input.press("Tab");
			await page.waitForFunction(() => cur_frm.doc.po_no === "PO-PASTE-002");
			await page.evaluate(() => {
				cur_frm.layout.select_tab("more_info");
				cur_frm.scroll_to_field("po_no");
			});
			check("native field location activates Details and keeps the control visible", await input.isVisible()
				&& await page.evaluate(() => cur_frm.fields_dict.customer.tab.is_active()));
			await page.evaluate(async () => { await cur_frm.refresh(); await cur_frm.refresh(); });
			check("repeated refresh preserves the pasted value and unique binding", await input.count() === 1
				&& await input.inputValue() === "PO-PASTE-002"
				&& await page.evaluate(() => {
					const po = cur_frm.fields_dict.po_no;
					return po.section.fields_list.filter(field => field === po).length === 1
						&& cur_frm.layout.fields_list.filter(field => field === po).length === 1;
				}));
			await page.evaluate(async () => {
				cur_frm.set_df_property("po_no", "read_only", 1);
				cur_frm.set_df_property("po_no", "hidden", 1);
				await cur_frm.refresh();
			});
			check("refresh retains explicit hidden and read-only restrictions", !await input.isVisible()
				&& await page.evaluate(() => cur_frm.fields_dict.po_no.df.read_only === 1
					&& cur_frm.fields_dict.po_no.df.hidden === 1));
		} finally {
			await context.close();
		}
	}
	assert.deepEqual(result.errors, []);
	result.passed = true;
	console.log(JSON.stringify(result));
} finally {
	await browser.close();
	if (process.env.ERP_HEADER_RESULT_PATH) {
		await fs.writeFile(process.env.ERP_HEADER_RESULT_PATH, JSON.stringify(result, null, 2));
	}
}
