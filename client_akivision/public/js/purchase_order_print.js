(() => {
	const outputFor = frm => !frm.is_new() && frm.doc.__onload?.aki_purchase_order_output;
	const download = (frm, kind, inline = false) => open_url_post(
		"/api/method/client_akivision.utils.purchase_order_print.download",
		{ name: frm.doc.name, kind, inline: Number(inline) }, inline
	);

	function preview(frm) {
		if (frm.is_dirty()) {
			frappe.toast({
				message: __(
					"This document has unsaved changes which might not appear in final PDF. <br> Consider saving the document before printing."
				),
				indicator: "yellow",
			});
		}
		return download(frm, "pdf", true);
	}

	frappe.ui.form.on("Purchase Order", {
		setup(frm) {
			const nativePrint = frm.print_doc.bind(frm);
			frm.print_doc = (...args) => {
				if (frm.meta.default_print_format === "AKI Purchase Order" && outputFor(frm)) {
					return preview(frm);
				}
				return nativePrint(...args);
			};
		},
		refresh(frm) {
			const grid = frm.fields_dict.items?.grid;
			grid?.wrapper?.find(".grid-download").text(__("Download Detail Template"));
			const output = outputFor(frm);
			if (!output) return;

			const group = __("Purchase Order Output");
			frm.add_custom_button(__("Print Purchase Order"), () => preview(frm), group);
			frm.add_custom_button(__("Download PDF"), () => download(frm, "pdf"), group);
			if (output.xlsx) frm.add_custom_button(__("Export Excel"), () => download(frm, "xlsx"), group);
		},
	});
})();
