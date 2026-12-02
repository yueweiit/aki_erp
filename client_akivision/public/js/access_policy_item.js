frappe.ui.form.on("Item", {
	refresh(frm) {
		if (!frappe.boot.aki_permission_policy?.enabled || frm.is_new() || !frappe.user.has_role("AKI Purchase Price Entry")) return;
		frm.add_custom_button(__("Supplier Price Entry"), async () => {
			if (frm.is_dirty()) {
				frappe.msgprint(__("Save the item before entering supplier prices."));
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
