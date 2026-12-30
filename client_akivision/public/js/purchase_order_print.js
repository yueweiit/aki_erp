frappe.ui.form.on("Purchase Order", {
	refresh(frm) {
		const grid = frm.fields_dict.items?.grid;
		grid?.wrapper?.find(".grid-download").text(__("Download Detail Template"));
		const output = frm.doc.__onload?.aki_purchase_order_output;
		if (frm.is_new() || !output) return;

		const group = __("Purchase Order Output");
		const download = kind => open_url_post(
			"/api/method/client_akivision.utils.purchase_order_print.download", { name: frm.doc.name, kind }
		);
		const protection = frappe.boot.aki_amount_protection;
		if (!protection?.enabled) {
			frm.add_custom_button(__("Print Purchase Order"), () => {
				const options = new URLSearchParams({
					doctype: frm.doctype, name: frm.doc.name, format: "AKI Purchase Order",
					no_letterhead: 1, trigger_print: 1,
				});
				window.open("/printview?" + options.toString(), "_blank", "noopener");
			}, group);
		}
		frm.add_custom_button(__("Download PDF"), () => download("pdf"), group);
		if (output.xlsx) frm.add_custom_button(__("Export Excel"), () => download("xlsx"), group);
	},
});
