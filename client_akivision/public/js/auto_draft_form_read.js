(() => {
	const desk = (window.client_akivision ||= {});
	if (desk.unreadFormInstalled) return;
	desk.unreadFormInstalled = true;
	let firstSave = null;

	// The automatic new-name route after Save is part of the same editing visit.
	frappe.router.on("change", () => {
		if (!firstSave) return;
		const [view, type, name] = frappe.get_route();
		if (view !== "Form" || type !== firstSave.doctype ||
			(name !== firstSave.name && name !== frappe.model.new_names[firstSave.name])) firstSave = null;
	});

	for (const doctype of Object.values(desk.unreadDraftTypes)) {
		const isSalesOrder = doctype === "Sales Order";
		const revisionManaged = desk.unreadDraftRevisionDoctypes?.has(doctype);
		const isFirstSaveVisit = (name) => firstSave?.doctype === doctype &&
			frappe.model.new_names[firstSave.name] === name;
		frappe.ui.form.on(doctype, {
			before_save(frm) {
				if (frm.is_new() && (isSalesOrder || revisionManaged)) firstSave = {doctype, name: frm.doc.name};
			},
			after_save(frm) {
				if (!isFirstSaveVisit(frm.doc.name)) return;
				if ((revisionManaged && frm.doc[desk.unreadDraftRevisionField]) ||
					(isSalesOrder && !window.frameElement?.closest(".aki-order-entry"))) desk.unreadDraftsChanged();
			},
			refresh(frm) {
				const name = frm.doc.name;
				const [view, type, active] = frappe.get_route();
				if (frm.is_new() || frm.doc.docstatus !== 0 || view !== "Form" || type !== doctype || active !== name) return;
				if (isFirstSaveVisit(name) || (isSalesOrder && !Number(frm.doc.custom_aki_manual_order_entry))) return;
				const revision = frm.doc[desk.unreadDraftRevisionField];
				if (revisionManaged && !revision) return;
				const key = JSON.stringify([name, revision]);
				const pending = (frm._aki_pending_draft_reads ||= new Set());
				if (pending.has(key) || frm._aki_last_read_draft === key) return;
				pending.add(key);
				const args = {doctype, name};
				if (revision) args.revision = revision;
				Promise.resolve(frappe.call({
					method: "client_akivision.utils.auto_draft_read.mark_auto_draft_read", args,
				})).then(({message}) => {
					if (message?.read) {
						if (frm.doc.name === name && frm.doc[desk.unreadDraftRevisionField] === revision) {
							frm._aki_last_read_draft = key;
						}
						desk.unreadDraftsChanged();
					}
				}).catch(() => {}).finally(() => pending.delete(key));
			},
		});
	}
})();
