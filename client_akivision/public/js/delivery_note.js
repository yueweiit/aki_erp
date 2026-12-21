frappe.ui.form.on("Delivery Note", {
	refresh(frm) {
		frm._akiCustomerOrders?.remove();
		const orders = frm.doc.__onload?.aki_customer_orders || {};
		if (Object.keys(orders).length) {
			const panel = frm._akiCustomerOrders = $("<div>", {class: "aki-step-info"}).prependTo(frm.layout.wrapper);
			$("<span>").text(__("Customer PO No")).appendTo(panel);
			for (const [name, po] of Object.entries(orders)) {
				$("<a>", {href: frappe.utils.get_form_link("Sales Order", name)})
					.text(po + " · " + name).appendTo(panel);
			}
		}
		// The standard customer_name already displays the customer name.
		if (frm.fields_dict.custom_excel_customer_name) {
			frm.set_df_property("custom_excel_customer_name", "hidden", 1);
			frm.toggle_display("custom_excel_customer_name", false);
		}
	},
});
