(() => {
	if (frappe.aki_order_ledger_link) return;
	frappe.aki_order_ledger_link = true;
	for (const [doctype, route] of [["Sales Order", "order-receivables"], ["Purchase Order", "order-payables"]]) {
		frappe.ui.form.on(doctype, {
			refresh(frm) {
				if (!frm.doc.docstatus || !frappe.boot.page_info?.[route]) return;
				const rights = frappe.boot.aki_amount_protection;
				if (rights?.enabled) {
					const categories = rights.grants?.[frm.doc.company] || [];
					if (!categories.includes("finance") || !categories.includes(doctype === "Sales Order" ? "sales" : "purchase")) return;
				}
				frm.add_custom_button(__("Order Payment History"), () => {
					frappe.route_options = {company: frm.doc.company, order: frm.doc.name};
					frappe.set_route(route);
				});
			},
		});
	}
})();
