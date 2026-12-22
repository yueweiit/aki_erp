// Run against demo records only. All test descriptions are browser-local.
import assert from "node:assert/strict";
import { pathToFileURL } from "node:url";

export async function verifyFormLayout(page, { user, other, customer, so }) {
	assert(user && other && other !== user && customer && so, "Provide two demo users, a customer and a sales order");
	const errors = [];
	page.on("pageerror", error => errors.push(error.message));
	page.setDefaultTimeout(10000);
	const button = page.locator(".aki-sidebar-toggle:visible");
	const popup = page.locator(".aki-help-popup");
	const wait = async () => {
		await page.evaluate(() => new Promise(resolve => frappe.after_ajax(resolve)));
		await page.waitForTimeout(250);
	};
	const open = async (doctype, name) => {
		await page.evaluate(args => { frappe.set_route("Form", ...args); }, [doctype, name]);
		await page.waitForFunction(([dt, id]) => window.cur_frm?.doctype === dt &&
			cur_frm.doc?.name === id && cur_frm.$wrapper.is(":visible"), [doctype, name]);
		await wait();
		await button.waitFor();
		assert.equal(await button.count(), 1);
		assert.equal(await button.getAttribute("aria-expanded"), "false");
	};
	const width = () => page.evaluate(() => cur_frm.page.main.outerWidth());
	const roleTab = () => page.locator('.nav-link[data-fieldname="roles_permissions_tab"]:visible').click();
	const side = page.locator(".form-sidebar:visible");

	await page.setViewportSize({ width: 1580, height: 974 });
	await open("User", user);
	await roleTab();
	await page.locator('[data-fieldname="roles_html"]:visible input[type=checkbox]').first().waitFor();
	assert.equal(await side.count(), 0);
	const closedWidth = await width();
	await button.click();
	await side.waitFor();
	const openWidth = await width();
	assert(openWidth < closedWidth);
	for (const width of [991, 992, 1580]) {
		await page.setViewportSize({ width, height: 974 });
		await wait();
		assert(await page.evaluate(() => {
			const panel = cur_frm.sidebar.sidebar[0].getBoundingClientRect();
			return panel.width > 0 && panel.right <= innerWidth + 1 &&
				cur_frm.page.main[0].getBoundingClientRect().right <= panel.left + 1;
		}));
	}
	await page.locator(".form-tabs-list:visible .nav-link:visible").first().click();
	await roleTab();
	await page.evaluate(() => { cur_frm.refresh(); });
	await wait();
	assert.equal(await button.getAttribute("aria-expanded"), "true");
	assert.equal(await button.count(), 1);
	await button.click();
	assert.equal(await width(), closedWidth);
	await page.evaluate(() => { cur_frm.toolbar.setup_sidebar_toggle(cur_frm.page.sidebar); });
	assert.equal(await button.getAttribute("aria-expanded"), "true");
	await open("User", other);
	assert.equal(await side.count(), 0);
	await button.click();
	await page.reload();
	await button.waitFor();
	assert.equal(await button.getAttribute("aria-expanded"), "false");

	await open("Customer", customer);
	const customerName = page.locator('.frappe-control[data-fieldname="customer_name"]:visible input:visible').first();
	const creditField = page.locator('.frappe-control[data-fieldname="custom_credit_days"]:visible');
	const credit = creditField.locator(".aki-field-help");
	assert.equal(await credit.count(), 1);
	await customerName.focus();
	await customerName.evaluate(input => input.setSelectionRange(1, 1));
	await credit.hover();
	await popup.waitFor();
	assert((await popup.innerText()).trim());
	await page.keyboard.press("Escape");
	assert.equal(await popup.count(), 0);
	assert(await customerName.evaluate(input => input === document.activeElement && input.selectionStart === 1));
	await credit.click();
	await page.mouse.move(5, 100);
	await page.waitForTimeout(340);
	assert(await popup.isVisible());
	await page.keyboard.press("Escape");
	assert.equal(await popup.count(), 0);
	await credit.focus();
	await page.keyboard.press("Enter");
	await popup.waitFor();
	await page.locator('[data-fieldname="customer_name"]:visible .control-label').first().click();
	assert.equal(await popup.count(), 0);
	assert.equal(await page.evaluate(() => !!cur_frm.is_dirty()), false);

	// Some validators only mark the existing text as feedback.
	const note = creditField.locator(".help-box");
	for (const [attribute, value] of [["role", "alert"], ["aria-live", "assertive"], ["aria-invalid", "true"]]) {
		await credit.click();
		await popup.waitFor();
		await note.evaluate((el, [key, val]) => el.setAttribute(key, val), [attribute, value]);
		await note.waitFor({ state: "visible" });
		assert.equal(await popup.count(), 0);
		assert.equal(await credit.count(), 0);
		await note.evaluate((el, key) => el.removeAttribute(key), attribute);
		await credit.waitFor();
		assert.equal(await credit.count(), 1);
		assert.equal(await note.isVisible(), false);
	}

	// Cover the actual after-save refresh without sending a document to the server.
	await button.click();
	await page.evaluate(async () => {
		const original = frappe.ui.form.save;
		let refreshed = false;
		try {
			frappe.ui.form.save = (frm, action, callback) => {
				refreshed = true;
				callback({ docs: [frm.doc] });
			};
			await cur_frm.save();
			if (!refreshed) throw new Error("Customer save callback was not exercised");
		} finally {
			frappe.ui.form.save = original;
		}
	});
	await wait();
	assert.equal(await button.getAttribute("aria-expanded"), "true");
	await button.click();

	// Native InfoCard and password feedback share label/help containers.
	await page.evaluate(() => {
		const parent = $('<div class="aki-layout-test">').appendTo(cur_frm.page.main);
		for (const fieldtype of ["Data", "Password"]) {
			frappe.ui.form.make_control({
				parent, doctype: "Customer", render_input: true,
				df: {
					fieldtype, label: fieldtype, fieldname: "test_" + fieldtype,
					description: "Layout test", show_description_on_click: fieldtype === "Data",
				},
			});
		}
	});
	const fixture = page.locator(".aki-layout-test");
	const info = fixture.locator('[data-fieldname="test_Data"] .info-trigger');
	await info.waitFor();
	assert.equal(await fixture.locator('[data-fieldname="test_Data"] .aki-field-help').count(), 1);
	await info.click();
	await popup.waitFor();
	assert.equal(await fixture.locator(".info-card[data-show]").count(), 0);
	await page.keyboard.press("Escape");
	const password = fixture.locator('.frappe-control[data-fieldname="test_Password"]');
	await password.evaluate(el => el.fieldobj.set_new_description("Strength feedback"));
	await password.locator(".help-box").waitFor();
	await fixture.evaluate(el => el.remove());

	for (const dt of ["Customer", "Supplier"]) {
		await page.evaluate(doctype => { frappe.ui.form.make_quick_entry(doctype); }, dt);
		await page.waitForFunction(doctype => window.cur_dialog?.is_visible && cur_dialog.doctype === doctype, dt);
		const dialog = page.locator(".modal:visible");
		await dialog.locator(".aki-field-help:visible").first().click();
		await dialog.locator(".aki-help-popup").waitFor();
		if (dt === "Customer") {
			const next = dialog.locator('[data-fieldname="custom_credit_days"] .aki-field-help');
			await next.evaluate(el => el.scrollIntoView({ block: "center", behavior: "instant" }));
			await popup.waitFor({ state: "detached" });
			await next.hover();
			await popup.waitFor();
			assert.equal(await next.getAttribute("aria-expanded"), "true");
		}
		await page.keyboard.press("Escape");
		assert.equal(await popup.count(), 0);
		assert(await dialog.isVisible());
		await page.evaluate(() => cur_dialog.hide());
		await dialog.waitFor({ state: "hidden" });
	}

	await open("Sales Order", so);
	for (const width of [1280, 1024]) {
		await page.setViewportSize({ width, height: 900 });
		await wait();
		assert(await page.evaluate(() => {
			const head = cur_frm.$wrapper.find(".page-head")[0];
			return head.scrollWidth <= head.clientWidth + 1 &&
				head.querySelector(".standard-actions").getBoundingClientRect().right <= innerWidth;
		}));
	}
	await page.setViewportSize({ width: 1580, height: 974 });
	await page.evaluate(() => { cur_frm.fields_dict.items.grid.grid_rows[0].toggle_view(true); });
	await wait();
	const row = page.locator(".form-in-grid:visible");
	const item = row.locator('[data-fieldname="item_code"].frappe-control');
	// The demo order may have no configured help in its child rows.
	await item.evaluate(el => el.fieldobj.set_description('Details <a href="/desk/item">Item</a>'));
	await item.locator(".aki-field-help").click();
	assert.equal(await popup.locator("a").getAttribute("href"), "/desk/item");
	await page.keyboard.press("Tab");
	assert(await popup.locator("a").evaluate(el => el === document.activeElement));
	await page.keyboard.press("Escape");
	assert(await item.locator(".aki-field-help").evaluate(el => el === document.activeElement));
	await item.locator(".aki-field-help").click();
	await popup.waitFor();
	await item.evaluate(el => el.fieldobj.set_new_description("Validation message"));
	await item.locator(".help-box").waitFor();
	assert.equal(await item.locator(".aki-field-help").count(), 0);
	assert.equal(await popup.count(), 0);
	const checkbox = row.locator('[data-fieldname="reserve_stock"].frappe-control');
	const description = await checkbox.evaluate(el => {
		el.fieldobj.set_description("Reservation");
		return el.querySelector(".help-box").textContent.trim();
	});
	const checked = () => checkbox.evaluate(el => el.fieldobj.get_value());
	const value = await checked();
	await checkbox.locator(".aki-field-help").click();
	assert.equal((await popup.innerText()).trim(), description);
	assert.equal(await checked(), value);
	await page.evaluate(() => { cur_frm.fields_dict.items.grid.grid_rows[0].toggle_view(false); });
	await popup.waitFor({ state: "detached" });

	await page.setViewportSize({ width: 390, height: 844 });
	await page.reload();
	await button.waitFor();
	await wait();
	const overlay = page.locator(".form-sidebar.opened");
	const overflow = () => page.evaluate(() => document.documentElement.style.overflowY);
	const originalOverflow = await overflow();
	for (const action of ["backdrop", "panel", "toolbar", "resize"]) {
		if (action === "panel") {
			await page.evaluate(() => cur_frm.toolbar.setup_sidebar_toggle(cur_frm.page.sidebar));
		} else {
			await button.click();
		}
		await overlay.waitFor();
		assert.equal(await page.locator(".close-sidebar:visible").count(), 1);
		assert.equal(await overflow(), "hidden");
		// Check the wrapper as well as the panel for accumulated delegated clicks.
		assert.equal(await overlay.evaluate(el => [el.parentElement, el].reduce((sum, node) =>
			sum + ($._data(node, "events")?.click || []).filter(handler =>
				handler.selector === "button:not(.dropdown-toggle)").length, 0)), 1);
		if (action === "resize") {
			await page.setViewportSize({ width: 1580, height: 974 });
		} else if (action === "toolbar") {
			await page.evaluate(() => cur_frm.toolbar.close_sidebar());
		} else if (action === "panel") {
			await overlay.evaluate(el => {
				const testButton = document.createElement("button");
				testButton.type = "button";
				el.append(testButton);
				testButton.click();
				testButton.remove();
			});
		} else {
			await page.mouse.click(375, 460);
		}
		await overlay.waitFor({ state: "detached" });
		assert.equal(await page.locator(".close-sidebar:visible").count(), 0);
		assert.equal(await overflow(), originalOverflow);
		assert.equal(await button.getAttribute("aria-expanded"), "false");
	}
	await page.evaluate(() => {
		frappe.boot.desk_settings.form_sidebar = 0;
		cur_frm.refresh();
	});
	await wait();
	assert.equal(await button.count(), 0);
	await page.evaluate(() => { frappe.boot.desk_settings.form_sidebar = 1; });
	await page.evaluate(() => { frappe.set_route("List", "Customer"); });
	await wait();
	assert.equal(await button.count(), 0);
	await page.evaluate(() => { frappe.new_doc("Sales Order"); });
	await page.waitForFunction(() => window.cur_frm?.doctype === "Sales Order" && cur_frm.is_new());
	await wait();
	assert.equal(await button.count(), 0);

	// These compact layouts previously hid the entire help box with !important.
	for (const [doctype, fieldname] of [
		["Material Stocktake Summary", "posting_time"],
		["Stock Entry", "posting_time"],
		["Work Order", "fg_warehouse"],
		["Material Request", "material_request_type"],
	]) {
		await page.evaluate(dt => { frappe.new_doc(dt); }, doctype);
		await page.waitForFunction(dt => window.cur_frm?.doctype === dt && cur_frm.is_new(), doctype);
		await wait();
		const control = page.locator('.aki-document-form:visible .frappe-control[data-fieldname="' + fieldname + '"]').first();
		await control.evaluate(el => {
			el.fieldobj.df.description = "Layout test";
			el.fieldobj.set_description();
		});
		await control.locator(".aki-field-help").waitFor();
		const message = control.locator(".help-box");
		await message.evaluate(el => el.setAttribute("role", "alert"));
		await message.waitFor({ state: "visible" });
		assert.equal(await control.locator(".aki-field-help").count(), 0);
		await message.evaluate(el => el.removeAttribute("role"));
		await control.locator(".aki-field-help").waitFor();
		await control.evaluate(el => el.fieldobj.set_new_description("Validation message"));
		await message.waitFor({ state: "visible" });
	}
	assert.deepEqual(errors, []);
	return { closedWidth, openWidth };
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) {
	const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
	const env = process.env;
	assert(env.ERP_SITE_URL && env.ERP_USER && env.ERP_PASSWORD, "ERP login environment is required");
	const browser = await chromium.launch({ executablePath: env.CHROMIUM_EXECUTABLE_PATH });
	try {
		const page = await browser.newPage();
		await page.goto(env.ERP_SITE_URL + "/login");
		await page.fill("#login_email", env.ERP_USER);
		await page.fill("#login_password", env.ERP_PASSWORD);
		await page.click(".btn-login");
		await page.waitForURL("**/desk**");
		await page.waitForFunction(() => window.frappe?.boot?.user);
		console.log(await verifyFormLayout(page, {
			user: env.ERP_LAYOUT_USER, other: env.ERP_LAYOUT_SECOND_USER,
			customer: env.ERP_LAYOUT_CUSTOMER, so: env.ERP_LAYOUT_ORDER,
		}));
	} finally {
		await browser.close();
	}
}
