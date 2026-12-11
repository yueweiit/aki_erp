// Shared by the stock sample form scripts through doctype_js.
function registerSampleWarehouses(doctype) {
	const outward = doctype === "Sample Loan Out";
	async function fill(frm, replace = false) {
		const company = frm.doc.company;
		if (!company || frm.doc.docstatus !== 0) return;
		if (frm._sample_company !== company) {
			frm._sample_company = company;
			frm._sample_roles = frappe.xcall("client_akivision.utils.sample_loan_settings.get_sample_warehouses", {company, include_away: Number(outward)})
				.catch(error => { frm._sample_company = null; throw error; });
		}
		const doc = frm.doc;
		const roles = await frm._sample_roles;
		if (frm.doc !== doc || doc.company !== company || doc.docstatus !== 0) return;
		const expected = outward ? {source_warehouse: roles.storage, loan_warehouse: roles.away} : {loan_warehouse: roles.storage};
		for (const row of doc.items || []) {
			for (const [key, value] of Object.entries(expected)) {
				if ((replace || !row[key]) && (row[key] || "") !== (value || "")) {
					await frappe.model.set_value(row.doctype, row.name, key, value || "");
				}
			}
		}
		if (!roles.storage || (outward && !roles.away)) {
			frm.set_intro(__("Configure the sample warehouses for company {0}.", [company]), "orange");
		}
	}
	frappe.ui.form.on(doctype, {
		refresh: frm => fill(frm),
		company: frm => fill(frm, true),
		setup(frm) {
			frm.set_query("batch_no", "items", (_, cdt, cdn) => ({filters: {item: locals[cdt][cdn].item_code, disabled: 0}}));
			if (!outward) {
				frm.set_query("serial_no", "items", (_, cdt, cdn) => {
					const row = locals[cdt][cdn];
					const filters = {warehouse: ["is", "not set"], company: frm.doc.company};
					if (row.item_code) filters.item_code = row.item_code;
					return {filters};
				});
				return;
			}
			frm.set_query("item_code", "items", () => ({query: "client_akivision.utils.sample_loan_ui.available_items",
				filters: {company: frm.doc.company}}));
			frm.set_query("serial_no", "items", (_, cdt, cdn) => {
				const row = locals[cdt][cdn];
				const filters = {warehouse: row.source_warehouse || ["in", []], status: "Active"};
				if (row.item_code) filters.item_code = row.item_code;
				if (row.batch_no) filters.batch_no = row.batch_no;
				return {filters};
			});
			frm.set_query("loan_in_item", "items", (_, cdt, cdn) => ({query: "client_akivision.utils.sample_loan_ui.loan_rows",
				filters: {company: frm.doc.company, item_code: locals[cdt][cdn].item_code, serial_no: locals[cdt][cdn].serial_no}}));
		},
	});
	frappe.ui.form.on(doctype + " Item", {items_add: frm => fill(frm)});
}

async function fillSampleRow(frm, cdt, cdn, doctype, field, parent) {
	const row = locals[cdt][cdn];
	const name = row[field];
	const company = frm.doc.company;
	if (!name || !company) return;
	const selected = await frappe.xcall("client_akivision.utils.sample_loan_ui.row_details", {
		doctype, name, company, parent_name: parent || null,
	});
	if (row[field] !== name || frm.doc.company !== company || !locals[cdt]?.[cdn]) return;
	const {warehouses, ...values} = selected;
	if (parent) {
		row._sample_return_warehouses = warehouses;
	} else {
		delete values.loan_warehouse;
		delete values.qty;
	}
	await frappe.model.set_value(cdt, cdn, values);
}

function registerSampleReturn(doctype, original, field, link) {
	frappe.ui.form.on(doctype, {
		setup(frm) {
			frm.set_query(link, () => ({filters: {docstatus: 1, company: frm.doc.company, status: ["in", ["Loaned", "Partially Returned"]]}}));
			frm.set_query(field, "items", () => ({query: "client_akivision.utils.sample_loan_ui.loan_rows",
				filters: {parent: frm.doc[link] || "", company: frm.doc[link] ? frm.doc.company : ""}}));
			frm.set_query("loan_warehouse", "items", (_, cdt, cdn) => {
				const row = locals[cdt][cdn];
				const available = Object.keys(row._sample_return_warehouses || {});
				return {filters: {company: frm.doc.company, name: ["in", available.length ? available : [row.loan_warehouse || ""]]}};
			});
		},
		async [link](frm) {
			const name = frm.doc[link];
			if (!name) return;
			const r = await frappe.db.get_value(original, name, "company");
			if (frm.doc[link] === name && r.message?.company) await frm.set_value("company", r.message.company);
		},
	});
	frappe.ui.form.on(doctype + " Item", {
		[field]: (frm, cdt, cdn) => fillSampleRow(frm, cdt, cdn, original + " Item", field, frm.doc[link]),
	});
}
