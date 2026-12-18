(() => {
	frappe.provide("aki");
	if (aki.purchaseDestination) return;
	const deferred = doc => !Number(doc.is_subcontracted) && !Number(doc.is_return)
		&& (doc.doctype !== "Material Request" || doc.material_request_type === "Purchase");

	function clearDefault(doc, fieldname, parent) {
		if (!doc.__islocal || !doc[fieldname]) return;
		const df = frappe.meta.get_docfield(doc.doctype, fieldname, doc.name);
		if (df && doc[fieldname] === frappe.model.get_default_value(df, doc, parent)) {
			doc[fieldname] = null;
		}
	}

	function clearNewRow(frm, row) {
		if (!row || !deferred(frm.doc) || frm.doc.set_warehouse || frm.doc.auto_created_via_reorder
			|| row.material_request_item || row.request_for_quotation_item || row.supplier_quotation_item) return;
		clearDefault(row, "warehouse", frm.doc);
	}

	const planning = ["Material Request", "Request for Quotation", "Supplier Quotation", "Purchase Comparison", "Purchase Order"];
	for (const dt of planning) {
		frappe.ui.form.on(dt + " Item", {
			items_add(frm, cdt, cdn) { clearNewRow(frm, frappe.get_doc(cdt, cdn)); },
		});
	}

	function update(frm) {
		const doc = frm.doc;
		frm.defer_purchase_warehouse = deferred(doc);
		const hide = frm.defer_purchase_warehouse && !doc.set_warehouse && !(doc.items || []).some(row => row.warehouse);
		if (frm.fields_dict.set_warehouse) frm.toggle_display("set_warehouse", !hide);
		if (doc.doctype === "Material Request" && frm.fields_dict.custom_shortage_source_allocations) {
			frm.toggle_display("custom_shortage_source_allocations", !hide
				|| Boolean(doc.custom_production_shortage_request || doc.custom_shortage_source_allocations?.length));
		}
		const grid = frm.fields_dict.items?.grid;
		if (!grid?.get_docfield("warehouse")) return;
		// Frappe caches the inline column layout separately from the expanded row.
		const field = grid.get_docfield("warehouse");
		if (Boolean(field.hidden) !== hide) {
			// Keep expanded rows, including newly added ones, in sync with the list.
			field.hidden = Number(hide);
			grid.toggle_display("warehouse", !hide);
		}
		if (grid._akiDestinationHidden !== hide) {
			grid._akiDestinationHidden = hide;
			if (grid.set_column_disp_in_list_view) grid.set_column_disp_in_list_view("warehouse", !hide);
			else grid.reset_grid();
		}
	}

	aki.purchaseDestination = update;
	for (const dt of [...planning, "Purchase Receiving Notice"]) {
		frappe.ui.form.on(dt, {
			setup(frm) { frm.defer_purchase_warehouse = deferred(frm.doc || {doctype: dt}); },
			onload(frm) {
				const doc = frm.doc;
				if (!doc.__islocal || !deferred(doc) || doc.auto_created_via_reorder
					|| dt === "Purchase Receiving Notice") return;
				clearDefault(doc, "set_warehouse");
				for (const row of doc.items || []) clearNewRow(frm, row);
			},
			refresh: update,
			onload_post_render: update,
			material_request_type: update,
			is_subcontracted: update,
		});
	}
})();
