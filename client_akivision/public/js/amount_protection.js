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

	function snapshot(access) {
		const stringList = values => Array.isArray(values) && values.every(value => typeof value === "string");
		if (typeof access?.enabled !== "boolean" || typeof access.native_access_version !== "string"
			|| !access.native_access_version || !stringList(access.dashboard_companies)) {
			throw new Error("Invalid access response");
		}
		const permissions = new Set();
		const amountPermissions = new Set();
		for (const field of ["purchase_entry", "grants", "review"]) {
			const groups = access[field];
			if (!groups || typeof groups !== "object" || Array.isArray(groups)) throw new Error("Invalid access scope");
			for (const [scope, values] of Object.entries(groups)) {
				if (!stringList(values)) throw new Error("Invalid access scope");
				for (const value of values) {
					const permission = JSON.stringify([field, scope, value]);
					permissions.add(permission);
					if (field === "purchase_entry" || (field === "grants" &&
						!["review_sales", "review_purchase", "allow_output"].includes(value))) {
						amountPermissions.add(permission);
					}
				}
			}
		}
		for (const company of access.dashboard_companies) {
			permissions.add(JSON.stringify(["dashboard", company]));
		}
		// An older server omits timing. A null deadline is an explicit answer.
		let expiresIn;
		if ("next_expiry_at_ms" in access || "server_now_ms" in access) {
			const {server_now_ms: checkedAt, next_expiry_at_ms: expiresAt} = access;
			if (!Number.isSafeInteger(checkedAt)
				|| (expiresAt !== null && (!Number.isSafeInteger(expiresAt) || expiresAt <= checkedAt))) {
				throw new Error("Invalid access expiry");
			}
			expiresIn = expiresAt === null ? null : expiresAt - checkedAt;
		}
		return {enabled: access.enabled, nativeAccess: access.native_access_version, permissions, amountPermissions, expiresIn};
	}

	function changedAccess(initial, current) {
		if (current.enabled !== initial.enabled) return {reason: "protection", locked: true};
		if (current.nativeAccess !== initial.nativeAccess) return {reason: "document", locked: true};
		const locked = [...initial.permissions].some(permission => !current.permissions.has(permission))
			|| [...current.amountPermissions].some(permission => !initial.amountPermissions.has(permission));
		if (locked || current.permissions.size !== initial.permissions.size) return {reason: "amount", locked};
	}

	function noticeTitle(reason) {
		switch (reason) {
			case "protection": return __("Temporary amount protection settings changed");
			case "document": return __("Document permissions have changed");
			case "expiry": return __("A temporary grant is due for a permission check");
			case "session": return __("Could not confirm access to this session");
			default: return __("Amount permissions have changed");
		}
	}

	function showAccessNotice(locked, recheck) {
		const notice = document.createElement(locked ? "dialog" : "aside");
		notice.id = "aki-amount-access-notice";
		notice.setAttribute("aria-labelledby", "aki-amount-access-title");
		notice.setAttribute("aria-describedby", "aki-amount-access-message");
		notice.setAttribute("role", locked ? "alertdialog" : "status");

		const title = document.createElement("h2");
		title.id = "aki-amount-access-title";
		title.className = "h5";
		const message = document.createElement("p");
		message.id = "aki-amount-access-message";
		const status = document.createElement("p");
		status.setAttribute("role", "status");
		const check = document.createElement("button");
		check.type = "button";
		check.className = "btn btn-default btn-sm mr-2";
		check.textContent = __("Check Permissions Again");
		check.addEventListener("click", recheck);
		const reload = document.createElement("button");
		reload.type = "button";
		reload.className = "btn btn-primary btn-sm";
		reload.textContent = __("Reload");
		reload.addEventListener("click", () => window.location.reload());
		notice.append(title, message, status, check, reload);
		document.body.append(notice);

		if (locked) {
			// The opaque native modal covers cached forms, workspaces and other dialogs.
			notice.addEventListener("cancel", event => event.preventDefault());
			notice.showModal();
		}
		return {notice, title, message, status};
	}

	$(document).on("app_ready", () => {
		if (!frappe.boot?.aki_amount_protection || frappe.session.user === "Guest") return;
		const initial = snapshot(policy());
		const endpoint = "/api/method/client_akivision.utils.amount_protection.current_access?check_only=1";
		const retryDelays = [1000, 3000];
		const checkDelay = 100;
		const online = () => navigator.onLine !== false;
		let displayed, change, blocker, queued;
		let checkTimer, expiryTimer, deadline = null;
		let running = false, failed = false, retries = 0;

		function clearNotice() {
			if (displayed?.notice.open) displayed.notice.close();
			displayed?.notice.remove();
			displayed = undefined;
		}

		function updateNotice() {
			const state = blocker ? {reason: blocker, locked: true} : change;
			if (!state) {
				clearNotice();
				return;
			}
			if (!displayed || Boolean(displayed.notice.open) !== state.locked) {
				clearNotice();
				displayed = showAccessNotice(state.locked, () => requestCheck({manual: true}));
			}
			displayed.title.textContent = noticeTitle(state.reason);
			if (blocker) {
				displayed.message.textContent = __("Check your permissions again or reload Desk. Reloading may discard unsaved changes.");
			} else {
				displayed.message.textContent = state.locked
					? __("Reload Desk to apply your current permissions. Reloading may discard unsaved changes.")
					: __("Reload Desk to use your updated permissions.");
			}
			let status = "";
			if (running) status = __("Checking permissions…");
			else if (failed) status = __("Could not check permissions. Please try again.");
			else if (!online()) status = __("The permission check will resume when you are back online.");
			displayed.status.textContent = status;
			displayed.status.hidden = !status;
		}

		function currentTime() {
			return {monotonic: performance.now(), wall: Date.now()};
		}

		function timeUntilExpiry(time = currentTime()) {
			if (deadline === null) return Infinity;
			// A clock correction cannot delay the monotonic deadline. Wall time also counts sleep.
			return Math.min(deadline.monotonic - time.monotonic, deadline.wall - time.wall);
		}

		function noteExpiry() {
			if (timeUntilExpiry() <= 0 && blocker !== "session") blocker = "expiry";
		}

		function watchExpiry({expiresIn}, requestedAt, shortenOnly = false) {
			if (expiresIn === undefined || (shortenOnly && expiresIn === null)) return;
			// Anchor to request start so response latency cannot extend the old view's deadline.
			const next = expiresIn === null ? null : {
				monotonic: requestedAt.monotonic + expiresIn,
				wall: requestedAt.wall + expiresIn,
			};
			if (shortenOnly && deadline) {
				next.monotonic = Math.min(next.monotonic, deadline.monotonic);
				next.wall = Math.min(next.wall, deadline.wall);
				if (next.monotonic === deadline.monotonic && next.wall === deadline.wall) return;
			}
			clearTimeout(expiryTimer);
			deadline = next;
			if (deadline === null) return;
			function arm() {
				// A future grant can outlast the browser's maximum timer delay.
				const remaining = Math.max(0, timeUntilExpiry());
				expiryTimer = setTimeout(() => {
					if (timeUntilExpiry() <= 0) requestCheck();
					else arm();
				}, Math.min(remaining, 2147483647));
			}
			arm();
		}

		function scheduleCheck(delay, manual = false) {
			clearTimeout(checkTimer);
			checkTimer = setTimeout(() => runCheck(manual), delay);
		}

		// A suspended tab can miss the site event. Recheck effective permissions on
		// resume as well. The existence of pending review orders is not a permission.
		function requestCheck({manual = false, permissionsChanged = false} = {}) {
			noteExpiry();
			// The browser's network indicator can be wrong for an intranet site.
			if (running) {
				if (manual) queued = "manual";
				else if (!queued && (online() || permissionsChanged)) queued = "background";
			} else if ((manual || online()) && (checkTimer === undefined || manual)) {
				retries = 0;
				scheduleCheck(manual ? 0 : checkDelay, manual);
			}
			updateNotice();
		}

		async function runCheck(manual) {
			checkTimer = undefined;
			noteExpiry();
			if (!manual && !online()) {
				updateNotice();
				return;
			}
			const startedAt = currentTime();
			const controller = new AbortController();
			const timeout = setTimeout(() => controller.abort(), 8000);
			let retry = false;
			running = true;
			failed = false;
			updateNotice();
			try {
				// Background failures should not open Frappe's request error dialogs.
				const response = await fetch(endpoint, {
					method: "GET", headers: {Accept: "application/json"}, cache: "no-store", signal: controller.signal,
				});
				if (response.status === 401 || response.status === 403) {
					blocker = "session";
					return;
				}
				if (!response.ok) {
					failed = true;
					retry = response.status >= 500;
					return;
				}
				const access = snapshot((await response.json()).message);
				controller.signal.throwIfAborted();
				if (timeUntilExpiry() <= 0 && timeUntilExpiry(startedAt) > 0) {
					noteExpiry();
					queued ||= "background";
				}
				const difference = changedAccess(initial, access);
				if (!queued) {
					change = difference;
					blocker = undefined;
				} else if (difference?.locked) {
					// An older response may tighten the cover. Only the follow-up can clear it.
					change = difference;
				}
				watchExpiry(access, startedAt, Boolean(queued));
				noteExpiry();
			} catch {
				failed = true;
				retry = true;
			} finally {
				clearTimeout(timeout);
				running = false;
				if (queued) {
					const manualFollowUp = queued === "manual";
					queued = undefined;
					retries = 0;
					if (manualFollowUp || online()) scheduleCheck(manualFollowUp ? 0 : checkDelay, manualFollowUp);
				} else if (retry && online() && retries < retryDelays.length) {
					scheduleCheck(retryDelays[retries++]);
				}
				updateNotice();
			}
		}

		// Boot captures permissions during navigation, before Desk scripts finish loading.
		const bootTime = currentTime();
		watchExpiry(initial, {monotonic: 0, wall: bootTime.wall - bootTime.monotonic});
		const checkAccess = () => requestCheck();
		const checkChangedAccess = () => requestCheck({permissionsChanged: true});
		frappe.realtime?.on("aki_amount_protection_changed", checkChangedAccess);
		frappe.realtime?.on("update_user_permissions", checkChangedAccess);
		frappe.realtime?.on("connect", checkAccess);
		document.addEventListener("aki_amount_protection_saved", checkChangedAccess);
		window.addEventListener("keydown", event => {
			if (!displayed?.notice.open) return;
			// Frappe listens on window even when a native modal makes Desk inert.
			event.stopImmediatePropagation();
			if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === "s") event.preventDefault();
		}, true);
		window.addEventListener("focus", checkAccess);
		window.addEventListener("online", checkAccess);
		window.addEventListener("offline", updateNotice);
		window.addEventListener("pageshow", event => { if (event.persisted) checkAccess(); });
		document.addEventListener("visibilitychange", () => { if (!document.hidden) checkAccess(); });
	});
})();
