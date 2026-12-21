// Contract prices belong to the order line. Amending or mapping a source document
// keeps its terms. Duplicating an order starts a fresh negotiation.
(() => {
	function reset_line(row) {
		for (const key of [
			"price_list_rate", "base_price_list_rate", "rate", "base_rate", "amount", "base_amount",
			"net_rate", "base_net_rate", "net_amount", "base_net_amount", "stock_uom_rate",
			"discount_percentage", "discount_amount", "distributed_discount_amount",
			"margin_rate_or_amount", "rate_with_margin", "base_rate_with_margin", "blanket_order_rate",
			"custom_cost_quotation_batch", "custom_cost_quotation_price_used", "custom_excel_order_amount",
		]) {
			if (key in row) row[key] = 0;
		}
		for (const key of ["custom_cost_quotation", "pricing_rules", "margin_type", "blanket_order",
			"prevdoc_docname", "quotation_item", "custom_aki_source_amount_status"]) {
			if (key in row) row[key] = "";
		}
	}

	frappe.ui.form.on("Sales Order", {
		setup(frm) {
			const copy = frm.copy_doc.bind(frm);
			frm.copy_doc = (onload, from_amend) => copy(doc => {
				if (!from_amend) {
					for (const row of doc.items || []) reset_line(row);
					doc.pricing_rules = [];
					for (const key of ["additional_discount_percentage", "discount_amount", "base_discount_amount",
						"grand_total", "base_grand_total", "net_total", "base_net_total", "total", "base_total",
						"rounded_total", "base_rounded_total", "total_taxes_and_charges", "base_total_taxes_and_charges"]) {
						if (key in doc) doc[key] = 0;
					}
				}
				onload?.(doc);
			}, from_amend);
		},

		onload(frm) {
			if (frm.is_new() && !frm.doc.amended_from) frm.doc.ignore_pricing_rule = 1;
		},

		refresh(frm) {
			frm.toggle_display("ignore_pricing_rule", false);
		},

		async before_submit(frm) {
			if (frappe.validated === false) return;
			// A pending price review has its own mandatory free-item check.
			if (frappe.boot?.aki_amount_protection?.enabled || frm.doc.__onload?.aki_price_review?.pending) return;
			const free = (frm.doc.items || []).filter(row => !flt(row.rate));
			if (!free.length) return;
			const escape = value => frappe.utils.escape_html(String(value ?? ""));
			const lines = free.map(row => "<li>" + __("Row {0}", [escape(row.idx)]) + " · "
				+ escape(row.item_code || row.item_name) + "</li>").join("");
			const accepted = await new Promise(resolve => frappe.confirm(
				__("The following items have a blank or zero unit price. Submit this order at zero for these items?")
					+ "<ul>" + lines + "</ul>",
				() => resolve(true), () => resolve(false), __("Submit at zero price"), __("Return to edit")
			));
			if (!accepted) frappe.validated = false;
		},
	});
})();
