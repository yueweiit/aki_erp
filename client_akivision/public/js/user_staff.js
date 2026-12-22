// Staff controls live only on the active User draft. Native Desk saves the entire request once.
(() => {
	const eligible = (frm) => frm.can_edit_roles && frm.doc.enabled && frm.doc.user_type === "System User"
		&& !["Administrator", "Guest"].includes(frm.doc.name) && frappe.perm.has_perm("User", 1, "write", frm.doc);
	const shared = ["gender", "birth_date", "mobile_no"];
	const fullName = (doc) => [doc.first_name, doc.middle_name, doc.last_name].filter(Boolean).join(" ");
	// Desk reuses one form for several open documents. Keep controls with the draft,
	// without serializing personal data into local storage or copying it to another user.
	const drafts = new WeakMap();

	function makePanel(frm, options) {
		const doc = frm.doc;
		const draft = ((frm.is_new() || frm.is_dirty()) && drafts.get(doc)) || {};
		drafts.set(doc, draft);
		const $panel = $('<div class="form-section card-section aki-user-staff">')
			.insertAfter(frm.fields_dict.email.$wrapper.closest(".form-section"));
		const title = (text) => $('<div class="section-head">').text(text).appendTo($panel);
		const row = () => $('<div class="row mx-0">').appendTo($panel);
		const note = (text, parent = $panel) => $('<div class="small text-muted px-3 mb-2">').text(text).appendTo(parent);
		const link = (target, name, text, parent = $panel) => $('<a class="mb-3 mx-3 d-block text-primary">')
			.attr("href", frappe.utils.get_form_link(target, name)).text(text).appendTo(parent);
		const fields = {};

		function add($row, key, label, type, value, properties = {}, width = 4) {
			const $col = $('<div>').addClass("col-md-" + width).appendTo($row);
			const control = frappe.ui.form.make_control({
				parent: $col, render_input: true,
				df: {
					fieldname: "aki_staff_" + key, fieldtype: type, label, only_select: 1, ...properties,
					onchange() {
						if (frm.doc !== doc || frm.__aki_staff_panel?.$panel !== $panel) return;
						// Date pickers can fire change while initializing a hidden section.
						if (!hasEmployee && key !== "setup" && !fields.setup?.get_value()) return;
						if (shared.includes(key)) return frm.set_value(key, this.get_value() || null);
						draft[key] = this.get_value();
						frm.dirty();
						update();
					},
				},
			});
			const initial = Object.hasOwn(draft, key) ? draft[key] : value;
			control.set_input(initial ?? "");
			fields[key] = control;
			return $col;
		}

		function mode($row, key, create, existing, newLabel, existingLabel) {
			const choices = [];
			if (create) choices.push({value: "new", label: newLabel});
			if (existing) choices.push({value: "link", label: existingLabel});
			if (choices.length) add($row, key, __("Setup method"), "Select", choices[0].value, {options: choices});
		}

		const value = (key) => fields[key]?.get_value();
		const canSetup = options.create || options.link;
		const hasEmployee = Boolean(options.employee);
		const canSell = options.create_sales || options.link_sales;
		title(__("Employee record"));
		if (hasEmployee) {
			link("Employee", options.employee, [options.employee, options.employee_name].filter(Boolean).join(" · "));
		} else if (!canSetup) {
			note(options.blocked ? __("Check the existing employee link with HR.") :
				__("Employee setup requires permission to create or edit employees. Contact HR to link this account."));
		}
		if (!hasEmployee && canSetup) {
			add(row(), "setup", frm.is_new() ? __("Set up employee on save") : __("Create or link an employee"),
				"Check", frm.is_new() ? 1 : 0, {}, 6);
		}
		const $method = row();
		const $personal = row();
		const $restriction = row();
		let $existing, $details, $permissionNote;
		if (!hasEmployee && canSetup) {
			mode($method, "mode", options.create, options.link, __("New employee"), __("Link existing employee"));
			if (options.link) {
				$existing = add($method, "employee", __("Employee"), "Link", "", {
					options: "Employee", reqd: 1,
					get_query: () => ({filters: {status: "Active", user_id: ["is", "not set"]}}),
					description: __("The employee's existing details and permission settings will be used."),
				}, 8);
			}
			if (options.create) {
				$details = add($method, "company", __("Company"), "Link", options.company, {options: "Company", reqd: 1});
				$details = $details.add(add($method, "date_of_joining", __("Date of Joining"), "Date",
					frappe.datetime.get_today(), {reqd: 1}));
				add($personal, "gender", __("Gender"), "Link", doc.gender, {options: "Gender", reqd: 1}, 3);
				add($personal, "birth_date", __("Date of Birth"), "Date", doc.birth_date, {reqd: 1}, 3);
				add($personal, "mobile_no", __("Mobile No"), "Data", doc.mobile_no, {options: "Phone"}, 3);
				add($personal, "designation", __("Designation"), "Link", "", {options: "Designation"}, 3);
				add($restriction, "restrict", __("Create User Permission"), "Check", 1);
				$permissionNote = note(__("Adds user permissions for this employee and company. This may limit which records the user can see."));
			}
		}

		const $sales = title(__("Sales person record"));
		const $enableSales = row();
		const $salesFields = row();
		let $existingSales, $newSales, $salesNote;
		if (!options.sales_links?.length && canSell) {
			add($enableSales, "setup_sales", hasEmployee ? __("Create or link a sales person") :
				__("Set up sales person on save"), "Check", hasEmployee ? 0 : 1, {}, 6);
			mode($salesFields, "sales_mode", options.create_sales, options.link_sales,
				__("New sales person"), __("Link existing sales person"));
			if (options.link_sales) {
				$existingSales = add($salesFields, "sales_person", __("Sales Person"), "Link", "", {
					options: "Sales Person", reqd: 1,
					get_query: () => ({filters: {enabled: 1, is_group: 0, employee: ["is", "not set"]}}),
				}, 8);
			}
			if (options.create_sales) {
				$newSales = add($salesFields, "sales_name", __("Sales Person Name"), "Data", options.employee_name || fullName(doc));
				$newSales = $newSales.add(add($salesFields, "parent", __("Parent Sales Person"), "Link", "", {
					options: "Sales Person", get_query: () => ({filters: {enabled: 1, is_group: 1}}),
				}));
			}
		} else if (!canSell) {
			$salesNote = note(__("Contact a sales data manager to link the sales person."));
		}

		function salesJob() {
			return doc.role_profiles?.some((r) => options.sales_profiles?.includes(r.role_profile));
		}

		// An unassigned employee may already own a sales record. Do not ask for a second one.
		let checkedEmployee, lookup, linkedSales, ambiguousSales;
		const $salesLink = $('<div>').appendTo($panel);
		function showSalesLink(rows) {
			$salesLink.empty();
			ambiguousSales = rows.length > 1 || Boolean(cint(rows[0]?.is_group));
			linkedSales = rows[0];
			if (ambiguousSales) {
				note(__("Check the employee's sales person assignments before linking this user."), $salesLink);
			} else if (linkedSales) {
				link("Sales Person", linkedSales.name, linkedSales.name, $salesLink);
				if (!cint(linkedSales.enabled)) {
					note(__("This sales person is disabled. You can link the employee. Review and enable the existing sales person before entering sales orders."), $salesLink);
				}
			}
		}
		if (hasEmployee) showSalesLink(options.sales_links || []);

		function checkSales(employee) {
			if (hasEmployee || checkedEmployee === employee) return;
			checkedEmployee = employee;
			showSalesLink([]);
			lookup = null;
			if (!employee) return;
			const query = frappe.xcall("frappe.desk.reportview.get_list", {
				doctype: "Sales Person",
				filters: {employee}, fields: ["name", "enabled", "is_group"], limit: 2,
			}, "GET").then((rows) => {
				if (lookup !== query || frm.__aki_staff_panel?.$panel !== $panel) return;
				showSalesLink(rows);
				update();
			}).catch(() => {
				if (lookup !== query || frm.doc !== doc) return;
				checkedEmployee = null;
				return false;
			});
			lookup = query;
		}

		function update() {
			const setup = Boolean(value("setup"));
			const create = setup && value("mode") === "new";
			$method.toggle(setup);
			$existing?.toggle(!create);
			$details?.toggle(create);
			$personal.add($restriction).toggle(create);
			$permissionNote?.toggle(create && Boolean(value("restrict")));
			for (const key of shared) {
				if (fields[key] && (fields[key].value || "") !== (doc[key] || "")) fields[key].set_input(doc[key] || "");
			}
			const showSales = Boolean((hasEmployee || setup) && salesJob());
			checkSales(showSales && options.read_sales && setup && !create ? value("employee") : null);
			$sales.toggle(Boolean(linkedSales || showSales));
			$salesNote?.toggle(showSales && !linkedSales);
			$enableSales.toggle(showSales && canSell && !linkedSales);
			$salesFields.toggle(showSales && !linkedSales && Boolean(value("setup_sales")));
			$existingSales?.toggle(value("sales_mode") === "link");
			$newSales?.toggle(value("sales_mode") === "new");
			if (fields.sales_name && !Object.hasOwn(draft, "sales_name")) {
				fields.sales_name.set_input(options.employee_name || fullName(doc));
			}
		}

		function required(key) {
			const result = value(key);
			if (result) return result;
			frm.layout.tabs.find((tab) => tab.df.fieldname === "user_details_tab")?.set_active();
			fields[key].set_focus();
			frappe.throw(__("Please complete {0} in the employee section.", [fields[key].df.label]));
		}

		async function request() {
			update();
			const pending = lookup;
			if (pending && ((await pending) === false || pending !== lookup)) {
				frappe.throw(__("Could not check the employee's sales person. Please try again."));
			}
			const sales = salesJob() && !linkedSales && value("setup_sales");
			if (hasEmployee ? !sales : !value("setup")) return;
			const employee = hasEmployee || value("mode") === "link"
				? {action: "link", name: options.employee || required("employee")}
				: {
					action: "new", company: required("company"), date_of_joining: required("date_of_joining"),
					designation: value("designation"), create_user_permission: value("restrict"),
				};
			if (employee.action === "new") {
				required("gender");
				required("birth_date");
			} else if (salesJob()) {
				if (ambiguousSales) frappe.throw(__("Check the employee's sales person assignments before linking this user."));
				employee.expected_sales_person = linkedSales
					? {name: linkedSales.name, enabled: cint(linkedSales.enabled)} : null;
			}
			const result = {employee};
			if (sales) {
				result.sales_person = value("sales_mode") === "link"
					? {action: "link", name: required("sales_person")}
					: {action: "new", name: value("sales_name"), parent: value("parent")};
			}
			return result;
		}
		return {doc, options, $panel, update, request};
	}

	function clear(frm) {
		frm.__aki_staff_panel?.$panel.remove();
		delete frm.__aki_staff_panel;
	}

	function sync(frm) {
		// Desk can fire after_save even on HTTP 409. Rebuild only for a new document or fresh server data.
		const options = frm.doc.__onload?.aki_staff;
		const panel = frm.__aki_staff_panel;
		if (panel && (panel.doc !== frm.doc || panel.options !== options)) clear(frm);
		if (!eligible(frm) || !options) {
			frm.__aki_staff_panel?.$panel.hide();
			return;
		}
		frm.__aki_staff_panel ??= makePanel(frm, options);
		frm.__aki_staff_panel.$panel.show();
		frm.__aki_staff_panel.update();
	}

	frappe.ui.form.on("User", {
		before_load(frm) {
			clear(frm);
			const doc = frm.doc;
			// Desk's Duplicate action copies personal fields along with the role template.
			if (frm.is_new() && doc.__run_link_triggers === false && doc.creation === "") {
				for (const field of ["first_name", "middle_name", "last_name", "full_name", "username", "phone", ...shared]) {
					doc[field] = null;
				}
				for (const table of ["user_emails", "social_logins"]) frappe.model.clear_table(doc, table);
				delete doc.__run_link_triggers;
			}
		},
		refresh: sync, user_type: sync, enabled: sync, role_profiles: sync,
		first_name: sync, middle_name: sync, last_name: sync,
		gender: sync, birth_date: sync, mobile_no: sync,
		async before_save(frm) {
			const doc = frm.doc;
			// Only the save handler owns the payload. A late Link onchange must not erase it.
			delete doc.__aki_staff;
			if (!eligible(frm) || (!frm.is_new() && !doc.__onload?.aki_staff)) return;
			await frappe.after_ajax();
			const panel = frm.__aki_staff_panel;
			if (!panel || panel.doc !== doc || frm.doc !== doc) frappe.throw(__("Staff setup is loading. Please try again."));
			const request = await panel.request();
			if (frm.doc !== doc || frm.__aki_staff_panel !== panel || !eligible(frm)) {
				frappe.throw(__("Staff setup is loading. Please try again."));
			}
			if (request) doc.__aki_staff = request;
		},
	});
	frappe.ui.form.on("User Role Profile", {role_profiles_add: sync, role_profiles_remove: sync});
})();
