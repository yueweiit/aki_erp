(() => {
	const desk = (window.client_akivision ||= {});
	if (desk.unreadFormInstalled) return;
	desk.unreadFormInstalled = true;
	let firstSave = null;

	// The automatic new-name route after Save is part of the same editing visit.
	frappe.router.on("change", () => {
		if (!firstSave) return;
		const [view, type, name] = frappe.get_route();
		if (view !== "Form" || type !== "Sales Order" ||
			(name !== firstSave && name !== frappe.model.new_names[firstSave])) firstSave = null;
	});

	for (const doctype of Object.values(desk.unreadDraftTypes)) {
		frappe.ui.form.on(doctype, {
			before_save(frm) {
				if (doctype === "Sales Order" && frm.is_new()) firstSave = frm.doc.name;
			},
			after_save(frm) {
				if (doctype === "Sales Order" && firstSave && frappe.model.new_names[firstSave] === frm.doc.name &&
					!window.frameElement?.closest(".aki-order-entry")) desk.unreadDraftsChanged();
			},
			refresh(frm) {
				const name = frm.doc.name;
				const [view, type, active] = frappe.get_route();
				if (frm.is_new() || frm.doc.docstatus !== 0 || view !== "Form" || type !== doctype || active !== name) return;
				if (doctype === "Sales Order" && (!Number(frm.doc.custom_aki_manual_order_entry) ||
					(firstSave && frappe.model.new_names[firstSave] === name))) return;
				const pending = (frm._aki_pending_draft_reads ||= new Set());
				if (pending.has(name) || frm._aki_last_read_draft === name) return;
				pending.add(name);
				Promise.resolve(frappe.call({
					method: "client_akivision.utils.auto_draft_read.mark_auto_draft_read", args: {doctype, name},
				})).then(({message}) => {
					if (message?.read) {
						frm._aki_last_read_draft = name;
						desk.unreadDraftsChanged();
					}
				}).catch(() => {}).finally(() => pending.delete(name));
			},
		});
	}
})();
