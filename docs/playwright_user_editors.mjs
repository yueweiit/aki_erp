// Default is read-only. First-save tests require an isolated QA site and
// ERP_QA_CREATE_USER=1; ERP_QA_MODULE_PROFILE optionally checks profile locking.
import assert from "node:assert/strict";
import fs from "node:fs/promises";

const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
const baseUrl = process.env.ERP_SITE_URL;
assert(baseUrl && process.env.ERP_USER && process.env.ERP_PASSWORD, "ERP login environment is required");
const existingUser = process.env.ERP_TEST_EXISTING_USER || process.env.ERP_USER;
const browser = await chromium.launch({
	headless: true,
	...(process.env.CHROMIUM_EXECUTABLE_PATH ? { executablePath: process.env.CHROMIUM_EXECUTABLE_PATH } : {}),
	args: ["--no-sandbox"],
});
const result = { checks: [], errors: [] };

try {
	for (const newFirst of [true, false]) {
		const context = await browser.newContext({ viewport: { width: 1366, height: 1000 } });
		const page = await context.newPage();
		page.on("pageerror", (error) => result.errors.push(error.message));
		await page.goto(`${baseUrl}/login`);
		await page.fill("#login_email", process.env.ERP_USER);
		await page.fill("#login_password", process.env.ERP_PASSWORD);
		await page.click(".btn-login");
		await page.waitForURL("**/desk**");
		await page.waitForLoadState("networkidle");

		async function checkModules(label) {
			await page.waitForFunction(() => Boolean(cur_frm?.roles_editor));
			// An intercepted request can leave Playwright's networkidle state set
			// before its released response has reached the form.
			await page.waitForFunction(() => Boolean(cur_frm?.module_editor && cur_frm.doc.__onload?.all_modules?.length));
			await page.waitForLoadState("networkidle");
			await page.evaluate(() => cur_frm.layout.tabs.find((tab) => tab.df.fieldname === "roles_permissions_tab").set_active());
			const state = await page.evaluate(() => ({
				rolesEditor: Boolean(cur_frm.roles_editor),
				moduleEditor: Boolean(cur_frm.module_editor),
				allModules: cur_frm.doc.__onload?.all_modules || [],
				blocked: cur_frm.doc.block_modules.map((row) => row.module),
				checked: cur_frm.module_editor?.multicheck.get_checked_options() || [],
				inputs: cur_frm.fields_dict.modules_html.$wrapper.find('input[type="checkbox"]').length,
				controls: cur_frm.fields_dict.modules_html.$wrapper.find('[data-fieldtype="MultiCheck"]').length,
				profile: Boolean(cur_frm.doc.module_profile),
				automatic: !cur_frm.doc.module_profile && cur_frm.doc.custom_aki_module_selection === "By Role Profile",
				visibleInputs: cur_frm.fields_dict.modules_html.$wrapper.find('input[type="checkbox"]:visible').length,
				disabled: Boolean(cur_frm.module_editor?.disable),
				disabledInputs: cur_frm.fields_dict.modules_html.$wrapper.find('input[type="checkbox"]:disabled').length,
				visible: cur_frm.fields_dict.modules_html.$wrapper.is(":visible"),
				bulkDisabled: cur_frm.fields_dict.modules_html.$wrapper.find(".select-all, .deselect-all").map((_, el) => el.disabled).get(),
				roleProfile: Boolean(cur_frm.doc.role_profiles?.length),
				roleBulkDisabled: cur_frm.fields_dict.roles_html.$wrapper.find(".select-all, .deselect-all").map((_, el) => el.disabled).get(),
			}));
			result.checks.push({ label, ...state });
			assert(state.rolesEditor && state.moduleEditor && state.allModules.length > 0, label);
			assert(state.visible, `${label}: module choices are visible`);
			assert.equal(state.inputs, state.allModules.length, `${label}: all module options`);
			assert.equal(state.controls, 1, `${label}: no duplicate editor`);
			assert.deepEqual([...state.checked].sort(), state.allModules.filter((module) => !state.blocked.includes(module)).sort(), `${label}: saved module selection`);
			const locked = state.profile || state.automatic;
			assert.equal(state.disabled, locked, `${label}: profile lock`);
			assert.equal(state.disabledInputs, locked ? state.inputs : 0, `${label}: checkbox lock`);
			assert.equal(state.visibleInputs, state.automatic ? state.checked.length : state.inputs, `${label}: relevant module choices`);
			assert.deepEqual(state.bulkDisabled, [locked, locked], `${label}: module bulk actions follow the selection mode`);
			assert.deepEqual(state.roleBulkDisabled, [state.roleProfile, state.roleProfile], `${label}: role bulk actions follow only the role profile`);
		}

		async function setRoleProfile(profile) {
			await page.evaluate(async (value) => {
				if (value) {
					const row = cur_frm.add_child("role_profiles", { role_profile: value });
					await cur_frm.script_manager.trigger("role_profiles_add", "User Role Profile", row.name);
				} else {
					for (const row of [...cur_frm.doc.role_profiles]) frappe.model.clear_doc(row.doctype, row.name);
					await cur_frm.script_manager.trigger("role_profiles_remove", "User Role Profile");
				}
			}, profile);
			await page.waitForLoadState("networkidle");
		}

		async function openExisting(name) {
			await page.evaluate((value) => frappe.set_route("Form", "User", value), name);
			await page.waitForFunction((value) => cur_frm?.doctype === "User" && cur_frm.doc?.name === value, name);
			await page.waitForLoadState("networkidle");
		}

		async function checkStaffDraft(staff) {
			const field = (key) => staff.locator('input[data-fieldname="aki_staff_' + key + '"]');
			const details = () => page.evaluate(() => cur_frm.layout.tabs.find(
				(tab) => tab.df.fieldname === "user_details_tab").set_active());
			const draft = await page.evaluate(() => cur_frm.doc.name);
			const date = await page.evaluate(() => frappe.datetime.str_to_user("2020-03-01"));
			await details();
			await field("date_of_joining").fill(date);
			await field("date_of_joining").press("Tab");
			await field("sales_name").fill("QA-Sales-Draft");
			await field("sales_name").press("Tab");
			await field("restrict").uncheck();
			await field("setup_sales").uncheck();
			await field("setup").uncheck();
			await openExisting(existingUser);
			await openExisting(draft);
			await details();
			assert.equal(await field("setup").isChecked(), false);
			await field("setup").check();
			assert.equal(await field("date_of_joining").inputValue(), date);
			assert.equal(await field("restrict").isChecked(), false);
			assert.equal(await field("setup_sales").isChecked(), false);
			await field("setup_sales").check();
			assert.equal(await field("sales_name").inputValue(), "QA-Sales-Draft");
			result.checks.push({ label: "staff settings survive switching users on an unsaved draft" });
		}

		async function checkDuplicateIdentity() {
			// Use only synthetic identities and keep both documents in the browser.
			await page.evaluate(() => frappe.new_doc("User"));
			await page.waitForFunction(() => cur_frm.is_new() && cur_frm.__aki_staff_panel?.doc === cur_frm.doc);
			const original = await page.evaluate(() => {
				const doc = cur_frm.doc;
				Object.assign(doc, { first_name: "QA", phone: "5551000", mobile_no: "5552000" });
				cur_frm.add_child("user_emails", { email_id: "qa-copy@example.invalid" });
				cur_frm.add_child("social_logins", { provider: "frappe", userid: "qa-copy" });
				cur_frm.copy_doc();
				return doc.name;
			});
			await page.waitForFunction((name) => cur_frm.is_new() && cur_frm.doc.name !== name
				&& cur_frm.__aki_staff_panel?.doc === cur_frm.doc, original);
			assert(await page.evaluate(() => {
				const doc = cur_frm.doc;
				return !doc.first_name && !doc.phone && !doc.mobile_no && !doc.user_emails?.length
					&& !doc.social_logins?.length && !doc.__aki_staff;
			}), "duplicating a user clears phone and account identity rows");
			result.checks.push({ label: "duplicated users start without the source account's identity" });
		}

		async function checkPendingEmployeeLink(staff) {
			// Exercise before_save without posting an account or requiring an unassigned employee.
			const name = "QA-PENDING-EMPLOYEE";
			const url = "**/api/method/frappe.client.validate_link_and_fetch*";
			let release;
			const gate = new Promise((resolve) => { release = resolve; });
			const intercept = async (route) => {
				const req = route.request();
				const args = new URLSearchParams(req.postData() || new URL(req.url()).search);
				if (args.get("docname") !== name) return route.fallback();
				await gate;
				await route.fulfill({ json: { message: { name } } });
			};
			await page.route(url, intercept);
			try {
				const employee = staff.locator('input[data-fieldname="aki_staff_employee"]');
				const pending = page.waitForRequest(url);
				await employee.fill(name);
				await employee.press("Tab");
				await pending;
				await page.evaluate(() => {
					cur_frm.__qa_save = cur_frm.script_manager.trigger("before_save");
				});
				release();
				const payload = await page.evaluate(async () => {
					await cur_frm.__qa_save;
					await frappe.after_ajax();
					return cur_frm.doc.__aki_staff?.employee;
				});
				assert.deepEqual(payload, { action: "link", name });
				result.checks.push({ label: "saving during link validation retains the employee" });
			} finally {
				release();
				await page.unroute(url, intercept);
				await page.evaluate(() => {
					delete cur_frm.__qa_save;
					delete cur_frm.doc.__aki_staff;
				});
			}
		}

		if (newFirst) {
			await page.evaluate(() => frappe.new_doc("User"));
			await page.waitForFunction(() => cur_frm?.doctype === "User" && cur_frm.is_new()
				&& cur_frm.roles_editor && cur_frm.doc.__onload?.all_modules?.length);
			await page.waitForLoadState("networkidle");
			const staff = page.locator(".page-container:visible .aki-user-staff");
			const setup = staff.locator('input[data-fieldname="aki_staff_setup"]');
			const capabilities = await page.evaluate(() => cur_frm.doc.__onload?.aki_staff);
			if (await page.evaluate(() => frappe.session.user === "Administrator")) {
				assert(capabilities?.create && capabilities?.link, "Administrator can create or link staff");
			}
			if (capabilities?.create) {
				assert(await setup.isChecked(), "system users start with employee setup enabled");
				assert(await staff.locator('input[data-fieldname="aki_staff_restrict"]').isChecked(),
					"company and employee permissions are selected by default");
				if (capabilities.link) {
					const mode = staff.locator('[data-fieldname="aki_staff_mode"] select');
					await mode.selectOption("link");
					assert(await staff.locator('[data-fieldname="aki_staff_employee"]').first().isVisible());
					assert(await staff.locator('[data-fieldname="aki_staff_company"]').first().isHidden());
					await checkPendingEmployeeLink(staff);
					await mode.selectOption("new");
				}
				result.checks.push({ label: "new system user staff options" });
			}
			await checkModules("unsaved user shows full module selection");
			assert(await page.locator('.page-container:visible [data-fieldname="modules_html"]').count(), "new draft has module editor");
			await page.evaluate(() => cur_frm.refresh());
			await checkModules("refresh unsaved user keeps one module editor");

			if (process.env.ERP_TEST_ROLE_PROFILE) {
				await setRoleProfile(process.env.ERP_TEST_ROLE_PROFILE);
				if (capabilities?.create && capabilities.create_sales) {
					const sales = staff.locator('input[data-fieldname="aki_staff_setup_sales"]');
					const isSales = ["AKI Sales", "AKI Sales Lead"].includes(process.env.ERP_TEST_ROLE_PROFILE);
					assert.equal(await sales.evaluate((el) => el.closest(".row").style.display !== "none"), isSales);
					if (isSales) {
						assert(await sales.isChecked(), "sales profiles propose a sales person");
						await checkStaffDraft(staff);
					}
				}
				const recommended = await page.evaluate((profile) => cur_frm.doc.__onload.aki_profile_modules?.[profile], process.env.ERP_TEST_ROLE_PROFILE);
				if (recommended) {
					await checkModules("AKI job selects and locks only relevant modules");
					const grants = await page.evaluate(() => cur_frm.doc.roles.map(row => row.custom_aki_from_job_profile));
					assert(grants.length && grants.every(Number), "the native picker identifies grants from the job");
					const selection = await page.evaluate(() => ({
						mode: cur_frm.doc.custom_aki_module_selection,
						checked: cur_frm.module_editor.multicheck.get_checked_options(),
						all: cur_frm.doc.__onload.all_modules,
					}));
					assert.equal(selection.mode, "By Role Profile");
					assert.deepEqual(selection.checked.sort(), selection.all.filter((module) => recommended.includes(module)).sort());
					await page.evaluate(() => cur_frm.set_value("custom_aki_module_selection", "Choose Modules Manually"));
				}
				await checkModules("manual module selection remains editable with a role profile");
				await page.locator('[data-fieldname="modules_html"] .deselect-all').click();
				assert(await page.evaluate(() => cur_frm.doc.block_modules.length === cur_frm.doc.__onload.all_modules.length), "module unselect-all works with a role profile");
				await page.locator('[data-fieldname="modules_html"] .select-all').click();
				assert.equal(await page.evaluate(() => cur_frm.doc.block_modules.length), 0, "module select-all works with a role profile");
				await setRoleProfile("");
				await checkModules("removing role profile restores role bulk actions");
				if (recommended) {
					assert.deepEqual(await page.evaluate(() => cur_frm.roles_editor.multicheck.get_checked_options()), [],
						"removing the last AKI job clears its role checkboxes before saving");
				}
			}

			if (process.env.ERP_QA_CREATE_USER === "1") {
				// This scenario checks a login with manual module grants and no staff record.
				if (await setup.count()) {
					await page.evaluate(() => cur_frm.layout.tabs.find((tab) => tab.df.fieldname === "user_details_tab").set_active());
					await setup.uncheck();
					await checkModules("opting out of employee setup retains the module selection");
				}
				if (process.env.ERP_QA_MODULE_PROFILE) {
					await page.evaluate((profile) => cur_frm.set_value("module_profile", profile), process.env.ERP_QA_MODULE_PROFILE);
					await checkModules("new user module profile locks all module actions");
					if (process.env.ERP_TEST_ROLE_PROFILE) {
						await setRoleProfile(process.env.ERP_TEST_ROLE_PROFILE);
						await checkModules("role profile addition preserves module profile lock");
						await setRoleProfile("");
						await checkModules("role profile removal preserves module profile lock");
					}
					await page.evaluate(() => cur_frm.set_value("module_profile", ""));
					await checkModules("clearing module profile unlocks manual editing");
					assert(await page.evaluate(() => cur_frm.doc.block_modules.some((row) => row.module === "Stock")), "clearing profile retains its current restrictions");
					await page.locator('[data-fieldname="modules_html"] input[data-unit="Buying"]').uncheck();
					assert(await page.evaluate(() => cur_frm.doc.block_modules.some((row) => row.module === "Buying")), "manual module change works after clearing profile");
				}
				const email = `qa-user-editors-${Date.now()}@example.test`;
				await page.evaluate(async (value) => {
					const roles = cur_frm.roles_editor.multicheck;
					roles.selected_options = ["Manufacturing User"];
					roles.refresh_input();
					cur_frm.roles_editor.set_roles_in_table();
					const modules = cur_frm.module_editor.multicheck;
					modules.selected_options = modules.get_checked_options().filter((module) => module !== "Stock");
					modules.refresh_input();
					cur_frm.module_editor.set_modules_in_table();
					await cur_frm.set_value("email", value);
					await cur_frm.set_value("first_name", "QA User Editors");
					await cur_frm.set_value("send_welcome_email", 0);
					await cur_frm.save();
				}, email);
				await page.waitForFunction(() => !cur_frm.is_new());
				await checkModules("first save initializes module editor");
				assert(await page.evaluate(() => cur_frm.doc.roles.some((row) => row.role === "Manufacturing User")), "first save retains roles");
				assert(await page.evaluate(() => cur_frm.doc.block_modules.some((row) => row.module === "Stock")), "first save retains module restrictions");
				await page.evaluate(() => cur_frm.reload_doc());
				await checkModules("reload preserves first-save module restrictions");
				if (capabilities?.create) {
					assert.equal(await setup.isChecked(), false, "a saved login requires explicit employee setup");
					assert.equal(await page.evaluate(() => Boolean(cur_frm.is_dirty())), false,
						"hidden employee defaults do not modify a saved login");
				}
				if (process.env.ERP_QA_MODULE_PROFILE) {
					await page.evaluate((profile) => cur_frm.set_value("module_profile", profile), process.env.ERP_QA_MODULE_PROFILE);
					await page.waitForFunction(() => cur_frm.module_editor.disable);
					await page.evaluate(() => cur_frm.save());
					await checkModules("module profile remains locked after save");
					await openExisting(existingUser);
					await checkModules("switch away from profiled user");
					await openExisting(email);
					await checkModules("switch back preserves module profile");
				}
			}
		}

		await openExisting(existingUser);
		await checkModules(newFirst ? "existing user after new form" : "existing user opened first");
		await page.evaluate(() => cur_frm.refresh());
		await checkModules(newFirst ? "refresh after new form" : "refresh existing user");
		if (!newFirst) {
			// Change only the browser draft of the existing user, never save it.
			await page.locator('[data-fieldname="modules_html"] input[data-unit="Stock"]').uncheck();
			let release;
			const gate = new Promise((resolve) => { release = resolve; });
			let pending = false;
			await page.route("**/api/method/client_akivision.utils.user_form.get_module_options*", async (route) => {
				pending = true;
				await gate;
				await route.continue();
			});
			try {
				// Do not await new_doc: its promise waits for the delayed request.
				await page.evaluate(() => { frappe.new_doc("User"); });
				await page.waitForFunction(() => cur_frm?.doctype === "User" && cur_frm.is_new());
				await expectPending();
				await page.evaluate(() => cur_frm.layout.tabs.find((tab) => tab.df.fieldname === "roles_permissions_tab").set_active());
				const state = await page.evaluate(() => ({
					blocked: cur_frm.doc.block_modules.map((row) => row.module),
					visible: cur_frm.fields_dict.modules_html.$wrapper.is(":visible"),
					disabledInputs: cur_frm.fields_dict.modules_html.$wrapper.find('input[type="checkbox"]:disabled').length,
					inputs: cur_frm.fields_dict.modules_html.$wrapper.find('input[type="checkbox"]').length,
					bulkDisabled: cur_frm.fields_dict.modules_html.$wrapper.find(".select-all, .deselect-all").map((_, el) => el.disabled).get(),
				}));
				result.checks.push({ label: "pending metadata hides and locks previous user module choices", ...state });
				assert.deepEqual(state.blocked, []);
				assert.equal(state.visible, false);
				assert.equal(state.disabledInputs, state.inputs);
				assert.deepEqual(state.bulkDisabled, [true, true]);
			} finally {
				release();
			}
			await checkModules("delayed module list starts from the new user choices");
			await page.locator('[data-fieldname="modules_html"] input[data-unit="Buying"]').uncheck();
			assert.deepEqual(await page.evaluate(() => cur_frm.doc.block_modules.map((row) => row.module)), ["Buying"], "previous user's Stock restriction is never copied");

			async function expectPending() {
				for (let i = 0; i < 100 && !pending; i++) await page.waitForTimeout(50);
				assert(pending, "module metadata request was intercepted");
			}
		}
		if (newFirst && await page.evaluate(() => frappe.session.user === "Administrator")) {
			await checkDuplicateIdentity();
		}
		await context.close();
	}
	assert.deepEqual(result.errors, []);
	result.passed = true;
	console.log(JSON.stringify({ passed: true, checks: result.checks.length, errors: result.errors }));
} finally {
	if (process.env.ERP_USER_EDITORS_RESULT_PATH) {
		await fs.writeFile(process.env.ERP_USER_EDITORS_RESULT_PATH, JSON.stringify(result, null, 2));
	}
	await browser.close();
}
