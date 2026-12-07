frappe.ui.form.on("Asset", {
	refresh(frm) {
		frm.set_df_property("item_code", "label", __("Item Code"));
	},
});
