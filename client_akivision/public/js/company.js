frappe.ui.form.on("Company", {
	refresh(frm) {
		if (frm.fields_dict.custom_aki_direct_purchase_receipt) {
			frm.toggle_display("custom_aki_direct_purchase_receipt", false);
		}
		if (!frm.is_new()) return;

		["company_name", "abbr", "default_currency"].forEach((fieldname) => {
			frm.set_df_property(fieldname, "hidden", 0);
			frm.set_df_property(fieldname, "read_only", 0);
			frm.toggle_display(fieldname, true);
			frm.toggle_enable(fieldname, true);
		});

		frm.refresh_fields(["company_name", "abbr", "default_currency"]);
	},
});
