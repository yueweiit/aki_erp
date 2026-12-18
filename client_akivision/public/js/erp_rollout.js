(() => {
	for (const doctype of ["Purchase Order", "Purchase Receiving Notice"]) frappe.ui.form.on(doctype, {
		async refresh(frm) {
			if (frm.doc.docstatus !== 1 || !frm.doc.company) return;
			if (frm.doc.custom_aki_direct_purchase_receipt || frm.doc.__onload?.aki_auto_receiving) {
				frm.remove_custom_button(__("创建质量检验"), __("创建"));
				frm.remove_custom_button(__("Purchase Receipt"), __("Create"));
				return;
			}
			const {message} = await frappe.call({method: "client_akivision.utils.quality_release.company_quality_mode", args: {company: frm.doc.company}});
			if (!message.quarantine || frm.doc.docstatus !== 1) return;
			if (doctype === "Purchase Receiving Notice") frm.remove_custom_button(__("创建质量检验"), __("创建"));
			frm.add_custom_button(__("Create Quarantine Receipt"), async () => {
				const {message: doc} = await frappe.call({method: "client_akivision.utils.quality_release.make_quarantine_receipt", args: doctype === "Purchase Order" ? {purchase_order: frm.doc.name} : {receiving_notice: frm.doc.name}});
				await openDocument(doc);
			}, __("创建"));
		}
	});
	const quality = "client_akivision.utils.quality_release.";
	const fulfilment = "client_akivision.utils.automatic_delivery.";
	async function openDocument(data) {
		await frappe.model.with_doctype(data.doctype);
		const docs = frappe.model.sync(data);
		await frappe.set_route("Form", docs[0].doctype, docs[0].name);
	}
	for (const doctype of ["Purchase Receipt", "Stock Entry"]) frappe.ui.form.on(doctype, {
		refresh(frm) {
			if (frm.doc.__onload?.aki_auto_receiving || frm.doc.docstatus !== 1 || !frm.doc.custom_aki_quarantine_receipt || !frappe.model.can_create("Quality Inspection")) return;
			frm.add_custom_button(__("Inspect Quarantine Stock"), () => {
				const rows = (frm.doc.items || []).filter(r => doctype === "Purchase Receipt" ? r.warehouse : r.t_warehouse);
				frappe.prompt({fieldname: "row", fieldtype: "Select", label: __("Receipt Item"), reqd: 1,
					options: rows.map(r => ({value: r.name, label: `${r.idx}: ${r.item_code}`}))}, async values => {
					const {message} = await frappe.call({method: quality + "make_inspection", args: {source_type: doctype, source_name: frm.doc.name, source_row: values.row}});
					await openDocument(message);
				});
			});
		}
	});
	frappe.ui.form.on("Quality Inspection", {refresh(frm) {
		if (frm.doc.__onload?.aki_auto_receiving || frm.doc.docstatus !== 1 || !frm.doc.custom_aki_source_row || !frappe.model.can_create("Stock Entry")) return;
		frm.add_custom_button(__("Release Inspected Stock"), async () => {
			const defaults = frm.doc.reference_type === "Stock Entry"
				? await frappe.xcall(quality + "sample_release_defaults", {inspection: frm.doc.name}) : {};
			frappe.prompt([
			{fieldname: "accepted_qty", fieldtype: "Float", label: __("Accepted Qty"), default: 0},
			{fieldname: "accepted_warehouse", fieldtype: "Link", options: "Warehouse", label: __("Accepted Warehouse"),
				default: defaults.accepted_warehouse, read_only: Boolean(defaults.is_sample),
				get_query: () => ({filters: {company: frm.doc.company, is_group: 0, disabled: 0, custom_aki_stock_state: "Available"}})},
			{fieldname: "rejected_qty", fieldtype: "Float", label: __("Rejected Qty"), default: 0},
			{fieldname: "rejected_warehouse", fieldtype: "Link", options: "Warehouse", label: __("Rejected Warehouse"),
				default: defaults.rejected_warehouse,
				get_query: () => ({filters: {company: frm.doc.company, is_group: 0, disabled: 0, custom_aki_stock_state: "Rejected"}})}
		], async values => {
			const {message} = await frappe.call({method: quality + "make_release", args: {inspection: frm.doc.name, ...values}});
			await openDocument(message);
			});
		});
	}});
	frappe.ui.form.on("Delivery Note", {refresh(frm) {
		if (!frm.fields_dict.custom_aki_dispatch_status) return;
		if (frm.doc.docstatus !== 1 || !frm.doc.custom_auto_fulfilment || frm.doc.custom_aki_dispatch_status === "Dispatched") return;
		if (!frappe.user.has_role(["Stock User", "Stock Manager"])) return;
		frm.add_custom_button(__("Confirm Physical Dispatch"), () => frappe.confirm(__("Confirm that these goods have physically left the warehouse. Stock has already been posted."), async () => {
			await frappe.call({method: fulfilment + "confirm_dispatch", args: {delivery_note: frm.doc.name}});
			await frm.reload_doc();
		}));
	}});
	frappe.ui.form.on("Sales Order", {refresh(frm) {
		if (!frm.fields_dict.custom_aki_fulfilment_paused) return;
		if (!frm.is_new()) frm.add_custom_button(__("Fulfilment Progress"), async () => {
			const {message: rows} = await frappe.call({method: "client_akivision.utils.rollout_selling.order_fulfilment", args: {sales_order: frm.doc.name}});
			const esc = v => frappe.utils.escape_html(String(v ?? ""));
			frappe.msgprint({title: __("Fulfilment Progress"), message: `<table class="table"><thead><tr>${["Item", "Qty", "UOM", "System Delivered Qty", "Physically Dispatched Qty"].map(x => `<th>${esc(__(x))}</th>`).join("")}</tr></thead><tbody>${rows.map(r => `<tr><td>${esc(r.item_code)}</td><td>${esc(r.qty)}</td><td>${esc(r.uom)}</td><td>${esc(r.delivered_qty)}</td><td>${esc(r.dispatched_qty === null ? __("Not recorded") : r.dispatched_qty)}</td></tr>`).join("")}</tbody></table>`});
		});
		if (frm.doc.company) frm.add_custom_button(__("Sales Summary"), () => frappe.prompt([
			{fieldname: "from_date", fieldtype: "Date", label: __("From Date"), reqd: 1, default: frappe.datetime.month_start()},
			{fieldname: "to_date", fieldtype: "Date", label: __("To Date"), reqd: 1, default: frappe.datetime.get_today()}
		], async values => {
			const {message: data} = await frappe.call({method: "client_akivision.utils.rollout_selling.sales_summary", args: {company: frm.doc.company, ...values}});
			const lines = [[__("Draft Orders"), data.drafts || 0], [__("Submitted Orders"), data.submitted || 0], [__("Fully Delivered Orders"), data.delivered_orders || 0], [__("Fully Billed Orders"), data.billed_orders || 0]];
			if (data.amount !== undefined) lines.push([__("Tax-inclusive Order Amount"), format_currency(data.amount, data.currency)]);
			frappe.msgprint(lines.map(([label, value]) => frappe.utils.escape_html(`${label}: ${value}`)).join("<br>"));
		}));
		if (frm.doc.docstatus === 1 && frm.doc.custom_aki_fulfilment_paused && frm.has_perm("write")) {
			frm.add_custom_button(__("Resume Automatic Fulfilment"), async () => {
				await frappe.call({method: fulfilment + "resume", args: {sales_order: frm.doc.name}});
				await frm.reload_doc();
			});
		}
	}});
})();
