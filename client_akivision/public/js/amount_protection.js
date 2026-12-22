// Desk mirrors the server policy. No decision here grants server permission.
(() => {
	const settings = "AKI Temporary Amount Protection";
	const policy = () => frappe.boot?.aki_amount_protection || {};
	const rights = frm => policy().grants?.[frm.doc.company] || [];
	const priceEntry = frm => policy().purchase_entry?.[frm.doctype]?.includes(frm.doc.company);
	const sheets = {
		"Sales Order": "sales", "Delivery Note": "sales", Quotation: "sales",
		"Purchase Order": "purchase", "Purchase Receipt": "purchase", "Supplier Quotation": "purchase",
		"Sales Invoice": "finance", "Purchase Invoice": "finance",
		"Stock Entry": "cost", "Work Order": "cost", "Material Request": "purchase",
	};
	const formTypes = [...Object.keys(sheets), "Project", "Task", "Timesheet", "BOM", "Production Plan",
		"Item", "Stock Reconciliation", "Job Card", "Customer", "Supplier", "Company", "Employee",
		"Payment Entry", "Journal Entry", "Bin", "Stock Ledger Entry", "Price List", "Workstation",
		"Sales Person", "Opportunity", "Serial No", "Blanket Order", "Purchase Receiving Notice"];
	const maps = new Map();
	const get = (method, args) => frappe.call({
		method: "client_akivision.utils.amount_protection." + method, type: "GET", args,
	}).then(r => r.message);

	frappe.ui.form.on("AKI Permission Settings", {
		refresh(frm) {
			if (frappe.session.user === "Administrator") {
				frm.add_custom_button(__(settings), () => frappe.set_route("Form", settings));
			}
		},
	});

	function applyFields(frm, map) {
		const granted = rights(frm);
		const changes = frm.__akiHiddenFields ||= new Map();
		const previouslyHidden = new Set(changes.keys());
		for (const [df, original] of changes) Object.assign(df, original);
		changes.clear();
		function hide(df) {
			if (!df || changes.has(df)) return;
			changes.set(df, {hidden: df.hidden, reqd: df.reqd, in_list_view: df.in_list_view});
			Object.assign(df, {hidden: 1, reqd: 0, in_list_view: 0});
		}
		function restricted(df, dt) {
			const required = map?.[dt]?.[df.fieldname];
			return required ? required.some(r => r === "purchase_entry"
				? !granted.includes("purchase") && !priceEntry(frm) : !granted.includes(r)) : !map && df.fieldtype === "Currency";
		}
		for (const control of Object.values(frm.fields_dict)) {
			const df = control.df;
			if (restricted(df, frm.doctype)) {
				hide(df);
			}
			if (changes.has(df) || previouslyHidden.has(df)) control.refresh();
			const grid = control.grid;
			if (!grid) continue;
			let changed = false;
			for (const child of grid.docfields || []) {
				if (restricted(child, df.options)) {
					hide(child);
					changed = true;
				}
			}
			if (changed || grid.__akiAmountHidden) {
				grid.__akiAmountHidden = changed;
				grid.visible_columns = undefined;
				grid.refresh();
			}
		}
	}

	async function fields(frm) {
		if (!policy().enabled) return;
		const dt = frm.doctype;
		if (frm.doc.__onload?.aki_amount_fields) maps.set(dt, frm.doc.__onload.aki_amount_fields);
		if (!maps.has(dt)) {
			applyFields(frm, null);
			maps.set(dt, await get("get_field_map", {doctype: dt}));
		}
		applyFields(frm, maps.get(dt));
	}

	function output(frm) {
		const category = sheets[frm.doctype];
		if (!category || frm.is_new() || !policy().enabled) return;
		const group = __("Controlled Output");
		const args = {doctype: frm.doctype, name: frm.doc.name};
		const download = kind => open_url_post("/api/method/client_akivision.utils.amount_output.download", {...args, kind});
		const permitted = name => frm.perm?.[0]?.[name] || frappe.model["can_" + name]?.(frm.doctype);
		if (permitted("print")) frm.add_custom_button(__("Print Quantity Sheet"), () => download("quantity"), group);
		if (!rights(frm).includes(category) || !rights(frm).includes("allow_output")) return;
		if (permitted("print")) frm.add_custom_button(__("Print with Amounts"), () => download("pdf"), group);
		if (permitted("export")) frm.add_custom_button(__("Export with Amounts"), () => download("xlsx"), group);
		if (permitted("email")) frm.add_custom_button(__("Email with Amounts"), () => {
			frappe.prompt([{fieldtype: "Data", options: "Email", fieldname: "recipient", label: __("Recipient"), reqd: 1}],
				values => frappe.call({
					method: "client_akivision.utils.amount_output.email", args: {...args, ...values},
					callback: () => frappe.show_alert(__("Email queued for permission verification.")),
				}), __("Email with Amounts"), __("Send"));
		}, group);
	}

	function review(frm) {
		if (frm.doc.docstatus || !["Sales Order", "Purchase Order"].includes(frm.doctype)) return;
		const status = frm.doc.__onload?.aki_price_review;
		if (!policy().enabled && !status?.pending) return;
		const authorized = status?.can_review ?? policy().review?.[frm.doctype]?.includes(frm.doc.company);
		frm.set_intro(authorized
			? __("Awaiting price review. Check each line price and submit this order directly.")
			: priceEntry(frm)
				? __("Enter the negotiated unit prices and save. A price reviewer will submit this order.")
				: __("Awaiting price review. Save the party, items, quantities and dates. A reviewer will submit the order."),
			authorized ? "blue" : "orange");
		if (!authorized && !frm.is_new() && !frm.is_dirty()) frm.page.clear_primary_action();
	}

	// Native quantity changes request price lists and discounts independently.
	// Keep the purchase controller's tax calculation, but leave manual rows
	// and protected previews to the scoped buyer workflow.
	function purchasePricing(frm) {
		if (!["Purchase Order", "Supplier Quotation"].includes(frm.doctype)) return;
		const controller = frm.cscript;
		if (!controller?._get_args || controller.__akiPriceChoice) return;
		controller.__akiPriceChoice = true;
		// ERPNext adds these actions after Desk has run the form event handlers.
		const refresh = controller.refresh;
		if (policy().enabled && frm.doctype === "Purchase Order" && refresh) {
			controller.refresh = function (...params) {
				const result = refresh.apply(this, params);
				if (frm.doc.docstatus === 0) {
					frm.remove_custom_button(__("Update Rate as per Last Purchase"), __("Tools"));
				} else if (frm.doc.docstatus === 1) {
					frm.remove_custom_button(__("Update Items"));
				}
				return result;
			};
		}
		const keep = row => {
			const line = row?.name && locals[frm.doctype + " Item"]?.[row.name];
			return policy().enabled || Number(line?.custom_aki_manual_price) === 1
				|| (frm.doctype === "Supplier Quotation" && priceEntry(frm) && line?.rate);
		};
		const args = controller._get_args;
		controller._get_args = function (...params) {
			const data = args.apply(this, params);
			data.items = data.items.filter(row => !keep(row));
			return data;
		};
		const remove = controller.remove_pricing_rule_for_item;
		if (remove) controller.remove_pricing_rule_for_item = function (item) {
			if (!keep(item)) return remove.call(this, item);
		};
	}

	for (const dt of formTypes) {
		frappe.ui.form.on(dt, {
			setup: purchasePricing, onload: fields, company: fields,
			async refresh(frm) {
				purchasePricing(frm);
				if (policy().enabled) {
					await fields(frm);
					output(frm);
				}
				review(frm);
			},
			onload_post_render: fields,
		});
	}

	// A suspended tab can miss the site event. Only access changes require a
	// fresh boot, not normal changes to the number of orders awaiting review.
	function accessKey(access) {
		const grants = access.grants || {};
		return JSON.stringify([
			access.enabled,
			access.purchase_entry || {},
			Object.keys(grants).sort().map(company => [company, grants[company]]),
			[...(access.dashboard_companies || [])].sort(),
		]);
	}

	$(document).on("app_ready", () => {
		if (!frappe.boot?.aki_amount_protection || frappe.session.user === "Guest") return;
		const initial = accessKey(policy());
		let timer, revision = 0;

		function reloadDesk() {
			clearTimeout(timer);
			revision++;
			// The settings form reloads after its own save has completed.
			if (window.cur_frm?.doctype === settings && frappe.ui.form.is_saving) return;
			window.location.reload();
		}

		function checkAccess() {
			clearTimeout(timer);
			const request = ++revision;
			timer = setTimeout(async () => {
				try {
					const access = await get("current_access");
					if (request !== revision) return;
					if (typeof access?.enabled !== "boolean") throw new Error("Invalid access response");
					if (accessKey(access) !== initial) reloadDesk();
				} catch (error) {
					// Never infer that protection ended from a failed network request.
					console.warn("Unable to refresh temporary amount access", error?.status || error?.name);
				}
			}, 100);
		}

		frappe.realtime?.on("aki_amount_protection_changed", reloadDesk);
		frappe.realtime?.on("connect", checkAccess);
		window.addEventListener("focus", checkAccess);
		window.addEventListener("online", checkAccess);
		window.addEventListener("pageshow", event => { if (event.persisted) checkAccess(); });
		document.addEventListener("visibilitychange", () => { if (!document.hidden) checkAccess(); });
	});
})();
