(() => {
	frappe.provide("aki");
	if (aki.purchase_receiving_drafts_loaded) return;
	aki.purchase_receiving_drafts_loaded = true;
	const api = "client_akivision.utils.purchase_receiving_automation.";
	const issueField = "custom_aki_purchase_receiving_issue";
	const generatedField = "custom_aki_purchase_receiving_draft";

	for (const doctype of ["Purchase Order", "Purchase Receiving Notice", "Purchase Receipt", "Quality Inspection", "Stock Entry"]) {
		frappe.ui.form.on(doctype, {
			async refresh(frm) {
				if (doctype === "Purchase Receiving Notice") {
					frm.toggle_reqd("posting_date", !frm.doc[generatedField]);
				}
				if (doctype === "Quality Inspection") {
					frm.toggle_reqd("inspected_by", true);
					if (frm.doc.docstatus === 0 && frm.doc[generatedField] && frappe.model.can_write(doctype)) {
						const label = frm.doc.reference_type === "Stock Entry" ? __("Claim Finished Goods Inspection") : __("Claim Incoming Inspection");
						frm.add_custom_button(label, async () => {
							await frappe.call({
								method: api + "claim_inspection", type: "POST", args: { name: frm.doc.name }, freeze: true,
							});
							await frm.reload_doc();
						});
					}
				}
				if (frm.doc.docstatus !== 1 || !frm.fields_dict[issueField]) return;
				if (doctype === "Stock Entry" && (frm.doc.purpose !== "Manufacture" || !frm.doc.work_order || !frm.doc.custom_aki_quarantine_receipt)) return;
				const name = frm.doc.name;
				const args = { doctype, name };
				const { message } = await frappe.call({ method: api + "get_next_step", type: "GET", args });
				if (frm.doc.name !== name || !message) return;
				const { doctype: target, drafts, issue, can_retry: canRetry } = message;
				if (issue) frm.dashboard.add_comment(frappe.utils.escape_html(issue), "orange", true);
				if (drafts.length) {
					frm.add_custom_button(__("Open Next Drafts"), () => openDrafts(target, drafts));
				}
				if (canRetry && (!drafts.length || issue)) {
					frm.add_custom_button(__("Prepare Next Draft Again"), async () => {
						await frappe.call({ method: api + "retry_next_step", type: "POST", args, freeze: true });
						frappe.show_alert(__("Next fulfilment draft preparation queued."));
					}, __("Create"));
				}
			},
		});
	}

	function openDrafts(doctype, names) {
		if (names.length === 1) {
			frappe.set_route("Form", doctype, names[0]);
			return;
		}
		const dialog = new frappe.ui.Dialog({
			title: __("Open Next Drafts"),
			fields: [{ fieldname: "drafts", fieldtype: "HTML" }],
		});
		const list = $('<ul class="list-unstyled"></ul>').appendTo(dialog.fields_dict.drafts.$wrapper);
		for (const name of names) {
			const row = $("<li></li>").appendTo(list);
			$('<button type="button" class="btn btn-link"></button>').text(name).appendTo(row).on("click", () => {
				dialog.hide();
				frappe.set_route("Form", doctype, name);
			});
		}
		dialog.show();
	}
})();
