// Administrator-only access review. Text is inserted with .text(), never as HTML.
(() => {
	const dt = "AKI Temporary Amount Protection";
	const grants = {
		sales: __("Sales Prices"), purchase: __("Purchase Prices"), cost: __("Cost and Valuation"),
		finance: __("Financial Amounts"), profit: __("Profit and Margins"), review_sales: __("Review Sales Prices"),
		review_purchase: __("Review Purchase Prices"), allow_output: __("Output with Amounts"),
	};
	const actions = {
		read: __("Read"), create: __("Create"), write: __("Write"), submit: __("Submit"),
		print: __("Print"), export: __("Export"), email: __("Email"),
	};
	const inspect = (args = {}) => frappe.call({
		method: "client_akivision.utils.amount_protection.inspect_access", type: "GET", args,
	}).then(r => r.message);
	function pending(data) {
		return __("Awaiting price review") + " · " + Object.entries(data.pending)
			.map(([key, count]) => __(key) + " " + count).join(" / ");
	}
	async function draw(frm, user = "", start = 0) {
		const holder = frm.fields_dict.summary.$wrapper;
		const revision = (frm.__inspectionRevision || 0) + 1;
		frm.__inspectionRevision = revision;
		const data = await inspect({user, start});
		if (frm.__inspectionRevision !== revision) return;
		holder.empty();
		const button = (label, fn) => $("<button type='button' class='btn btn-default btn-xs mr-2'>")
			.text(label).on("click", fn).appendTo(holder);
		$("<p>").text(pending(data)).appendTo(holder);
		if (!data.enabled) {
			$("<p>").text(__("Turning on protection will cover {0} sales drafts and {1} purchase drafts.",
				[data.drafts["Sales Order"], data.drafts["Purchase Order"]])).appendTo(holder);
			$("<p>").text(__("Pending emails will be held for review. Turning protection off will not resend them.")).appendTo(holder);
		}
		$("<p class='text-muted'>").text(__("Saved permissions only. Company, record scope and field permissions still apply.")).appendTo(holder);
		for (const [company, missing] of Object.entries(data.missing_reviewers)) {
			$("<p class='text-warning'>").text(__("No eligible reviewer found for {0} in {1}.", [missing.map(d => __(d)).join(", "), company])).appendTo(holder);
		}
		$("<p>").text(__("Check public attachments ({0}) and queued messages ({1}) before distribution.", [data.public_files, data.queued_mail])).appendTo(holder);
		button(__("Inspect User"), () => frappe.prompt([{fieldtype:"Link",options:"User",label:__("User"),fieldname:"user",reqd:1}],
			values => draw(frm, values.user), __("Inspect User")));
		button(__("All Users"), () => draw(frm));
		if (start) button(__("Previous"), () => draw(frm,user,start-50));
		if (data.more) button(__("Next"), () => draw(frm,user,start+50));
		const table = $("<table class='table table-bordered mt-3'>").appendTo($("<div class='table-responsive'>").appendTo(holder));
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const label of [__("User"),__("Roles"),__("User Permissions"),__("Temporary Amount Grants"),__("Warnings"),__("Document Permissions")]) {
			$("<th>").text(label).appendTo(head);
		}
		const body = $("<tbody>").appendTo(table);
		for (const row of data.rows) {
			const tr = $("<tr>").appendTo(body);
			function cell(lines) {
				const td = $("<td>").css({minWidth:"145px",overflowWrap:"anywhere"}).appendTo(tr);
				for (const line of lines.filter(Boolean)) $("<div>").text(line).appendTo(td);
				if (!td.children().length) td.text("—");
			}
			cell([row.full_name,row.user,row.department]);
			cell(row.roles.map(r => __(r)));
			cell(row.scope.map(s => [__(s.allow),s.for_value,s.applicable_for && __(s.applicable_for)].filter(Boolean).join(" · ")));
			cell(row.grants.map(r => [r.company, ...Object.keys(grants).filter(k => r[k]).map(k => grants[k]),
				r.expires_on && frappe.datetime.str_to_user(r.expires_on)].filter(Boolean).join(" · ")));
			cell(row.warnings);
			const details = $("<details>").appendTo($("<td>").appendTo(tr));
			$("<summary>").text(__("Details")).appendTo(details);
			for (const [doctype, rights] of Object.entries(row.actions)) {
				$("<p>").text(__(doctype) + " · " + (rights.map(r => actions[r]).join(", ") || "—")).appendTo(details);
			}
		}
	}

	frappe.ui.form.on(dt, {
		refresh(frm) {
			frm.__amountWasEnabled = Boolean(frm.doc.enabled);
			frm.add_custom_button(__("Refresh Access Review"), () => draw(frm));
			frm.add_custom_button(__("AKI Price Review"), () => frappe.set_route("List","AKI Price Review"));
			return draw(frm);
		},
		async before_save(frm) {
			delete frm.doc.__confirm_amount_exit;
			if (!frm.__amountWasEnabled && frm.doc.enabled) {
				const data = await inspect();
				if (data.queued_mail && !await new Promise(resolve => frappe.confirm(
					__("Pending emails will be held for review. Turning protection off will not resend them."),
					() => resolve(true), () => resolve(false)))) frappe.validated = false;
				return;
			}
			if (!frm.__amountWasEnabled || frm.doc.enabled) return;
			const data = await inspect();
			const ok = await new Promise(resolve => frappe.confirm(
				pending(data) + "<br>" + __("I have checked the original permissions. Restore them and keep outstanding drafts subject to review?"),
				() => resolve(true), () => resolve(false)));
			if (!ok) frappe.validated = false;
			else frm.doc.__confirm_amount_exit = 1;
		},
		after_save(frm) {
			delete frm.doc.__confirm_amount_exit;
			return frappe.call({method:"client_akivision.utils.amount_protection.current_access", type:"GET"})
				.then(r => { frappe.boot.aki_amount_protection = r.message; });
		},
	});
})();
