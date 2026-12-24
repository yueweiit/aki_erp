// Shared by the sample loan and return Desk forms.
function registerSampleWarehouses(doctype) {
	const outward = doctype === "Sample Loan Out";
	const physical = outward ? "source_warehouse" : "loan_warehouse";
	function showWarehouseNotice(frm, storages) {
		let message = "";
		if (!storages.length) {
			message = __("No accessible sample warehouse is marked for this company.");
		} else if ((frm.doc.items || []).some(row => row[physical] && !storages.includes(row[physical]))) {
			message = __("A selected sample warehouse is no longer available. Select a marked warehouse for the affected rows.");
		}
		if (message || frm._sample_warehouse_notice) frm.set_intro(message, "orange");
		frm._sample_warehouse_notice = message;
	}
	async function fill(frm) {
		const doc = frm.doc;
		const company = doc.company;
		if (doc.docstatus !== 0 || !company || (frm.perm && !frm.perm[0]?.write && !frm.is_new())) return;
		if (frm._sample_company !== company) {
			frm._sample_company = company;
			frm._sample_roles = frappe.xcall("client_akivision.utils.sample_loan_settings.get_sample_warehouses",
				{company, include_away: 0}).catch(error => {
					if (frm._sample_company === company) frm._sample_company = null;
					throw error;
				});
		}
		const request = frm._sample_roles;
		const {storages} = await request;
		if (frm._sample_roles !== request || frm.doc !== doc || doc.company !== company || doc.docstatus !== 0) return;
		for (const row of doc.items || []) {
			if (frm._sample_roles !== request || frm.doc !== doc || doc.company !== company) return;
			if (!row[physical] && storages.length === 1) {
				await frappe.model.set_value(row.doctype, row.name, physical, storages[0]);
			}
		}
		if (frm._sample_roles === request && frm.doc === doc && doc.company === company) showWarehouseNotice(frm, storages);
	}
	frappe.ui.form.on(doctype, {
		refresh(frm) {
			displayHistoricalSampleNumbers(frm);
			frm.fields_dict.items.grid.update_docfield_property("sample_number", "ignore_validation", true);
			if (outward && frm.fields_dict.handled_by) {
				frm.toggle_enable("handled_by", !frappe.boot?.aki_permission_policy?.sales_samples);
				frm.fields_dict.items.grid.update_docfield_property("loaned_by", "read_only", 1);
			}
			const returns = doctype + " Return";
			if (frm.doc.docstatus !== 0 && frappe.model.can_read(returns)) {
				const link = outward ? "sample_loan_out" : "sample_loan_in";
				const name = frm.doc.name;
				frm.add_custom_button(outward ? __("View Sample Receipts") : __("View Sample Returns"),
					() => frappe.set_route("List", returns, { [link]: name }));
			}
			frm._sample_company = null;
			return fill(frm);
		},
		handled_by(frm) {
			if (!outward || !frm.doc.handled_by || frm.doc.docstatus !== 0) return;
			for (const row of frm.doc.items || []) row.loaned_by = frm.doc.handled_by;
			frm.refresh_field("items");
		},
		company: fill,
		setup(frm) {
			frm.set_query(physical, "items", () => ({filters: {
				company: frm.doc.company, custom_aki_is_sample_warehouse: 1, disabled: 0, is_group: 0,
			}}));
			frm.set_query("batch_no", "items", (_, cdt, cdn) => ({filters: {item: locals[cdt][cdn].item_code, disabled: 0}}));
			frm.set_query("sample_number", "items", (_, cdt, cdn) => {
				const row = locals[cdt][cdn];
				return {query: "client_akivision.utils.sample_loan_ui.sample_numbers",
					params: {company: frm.doc.company, item_code: row.item_code, warehouse: row[physical], batch_no: row.batch_no, outward: Number(outward)}};
			});
			if (!outward) return;
			frm.set_query("item_code", "items", (_, cdt, cdn) => ({query: "client_akivision.utils.sample_loan_ui.available_items",
				filters: {company: frm.doc.company, warehouse: locals[cdt][cdn][physical]}}));
			frm.set_query("loan_in_item", "items", (_, cdt, cdn) => {
				const row = locals[cdt][cdn];
				return {query: "client_akivision.utils.sample_loan_ui.loan_rows", filters: {
					onward: 1, company: frm.doc.company, warehouse: row[physical], loan_date: frm.doc.loan_date,
					item_code: row.item_code, sample_number: row.sample_number, batch_no: row.batch_no,
				}};
			});
		},
	});
	frappe.ui.form.on(doctype + " Item", {
		items_add(frm, cdt, cdn) {
			if (outward && frm.doc.handled_by) locals[cdt][cdn].loaned_by = frm.doc.handled_by;
			return fill(frm);
		},
		async [physical](frm) {
			const request = frm._sample_roles;
			if (!request) return;
			const {storages} = await request;
			if (frm._sample_roles === request && frm.doc.company === frm._sample_company) showWarehouseNotice(frm, storages);
		},
		sample_number(frm, cdt, cdn) {
			const row = locals[cdt][cdn];
			if (row.serial_no && row.serial_no !== row.sample_number) return frappe.model.set_value(cdt, cdn, "serial_no", "");
		},
	});
}

function displayHistoricalSampleNumbers(frm) {
	let changed = false;
	for (const row of frm.doc.items || []) {
		if (!row.sample_number && row.serial_no) {
			row.sample_number = row.serial_no;
			changed = true;
		}
	}
	if (changed) frm.refresh_field("items");
}

async function fillSampleRow(frm, cdt, cdn, doctype, field, parent) {
	const row = locals[cdt][cdn];
	const name = row[field];
	const company = frm.doc.company;
	const {item_code, source_warehouse, sample_number} = row;
	if (!name || !company) return;
	const selected = await frappe.xcall("client_akivision.utils.sample_loan_ui.row_details", {
		doctype, name, company, parent_name: parent || null,
	});
	if (row[field] !== name || frm.doc.company !== company || locals[cdt]?.[cdn] !== row) return;
	if (!parent && (row.item_code !== item_code || row.source_warehouse !== source_warehouse || row.sample_number !== sample_number)) return;
	const {warehouses, ...values} = selected;
	if (parent) {
		row._sample_return_warehouses = warehouses;
	} else {
		delete values.loan_warehouse;
		delete values.qty;
		if (row.sample_number) {
			delete values.sample_number;
			delete values.serial_no;
		}
	}
	await frappe.model.set_value(cdt, cdn, values);
}

function registerSampleReturn(doctype, original, field, link) {
	frappe.ui.form.on(doctype, {
		refresh: displayHistoricalSampleNumbers,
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
