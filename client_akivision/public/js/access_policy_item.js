frappe.ui.form.on("Item", {
	refresh(frm) {
		const access = frappe.boot.aki_amount_protection;
		const companies = access?.purchase_entry?.["Item Supplier Pricing Rule"];
		const legacy = frappe.boot.aki_permission_policy?.enabled && !access?.enabled && !companies?.length;
		if ((!companies?.length && !legacy) || frm.is_new() || !frappe.user.has_role("AKI Purchase Price Entry")) return;
		if (companies?.length && (!frm.doc.is_purchase_item || frm.doc.disabled || frm.doc.has_variants)) return;
		frm.add_custom_button(__("Supplier Price Entry"), async () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the item before entering supplier prices."));
				return;
			}
			if (companies?.length) {
				const preferred = frappe.defaults.get_default("company");
				const dialog = new frappe.ui.Dialog({
					title: __("Supplier Price Entry"),
					fields: [
						{ fieldname: "company", fieldtype: "Select", label: __("Company"), reqd: 1,
							options: companies, default: companies.includes(preferred) ? preferred : companies[0],
							read_only: companies.length === 1 },
						{ fieldname: "supplier", fieldtype: "Link", options: "Supplier", label: __("Supplier"),
							reqd: 1, only_select: 1, get_query: () => ({filters: {disabled: 0}}),
							description: __("Saving the first price links this supplier to the item.") },
					],
					primary_action_label: __("Continue"),
					async primary_action(values) {
						await open_item_supplier_pricing_dialog(frm, {
							supplier: values.supplier, entry_company: values.company,
						});
						dialog.hide();
					},
				});
				dialog.show();
				return;
			}
			const { message: rows = [] } = await frappe.call({
				method: "client_akivision.utils.access_policy_pricing.supplier_rows",
				args: { item_code: frm.doc.name },
			});
			if (!rows.length) {
				frappe.msgprint(__("No supplier within your responsibility is linked to this item."));
				return;
			}
			const dialog = new frappe.ui.Dialog({
				title: __("Supplier Price Entry"),
				fields: [{ fieldname: "supplier", fieldtype: "Select", label: __("Supplier"), reqd: 1,
					options: rows.map((row) => row.supplier), default: rows[0].supplier }],
				primary_action_label: __("Continue"),
				primary_action(values) {
					dialog.hide();
					open_item_supplier_pricing_dialog(frm, rows.find((row) => row.supplier === values.supplier));
				},
			});
			dialog.show();
		});
	},
});
