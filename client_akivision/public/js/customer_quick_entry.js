// Put the customer number and collection mode with the basic quick-entry fields.
(() => {
	const prototype = frappe.ui.form.QuickEntryForm.prototype;
	const render_dialog = prototype.render_dialog;
	prototype.render_dialog = function (...args) {
		if (this.doctype === "Customer") {
			const name_field = this.docfields.find((field) => field.fieldname === "__newname");
			const code_field = frappe.meta.get_docfield("Customer", "custom_customer_code");
			if (name_field) name_field.label = __(code_field?.label || "Customer Code");
			const extra_fields = new Set([
				"custom_customer_code", "custom_excel_contact_name", "custom_excel_contact_phone",
				"custom_excel_address", "payment_terms", "custom_credit_days", "custom_responsible_sales_person",
			]);
			this.docfields = this.docfields.filter((field) => !extra_fields.has(field.fieldname));
			let position = this.docfields.findIndex((field) => field.fieldname === "customer_name") + 1;
			if (!name_field && this.doc?.__islocal && code_field && !code_field.hidden &&
				frappe.perm.has_perm("Customer", code_field.permlevel, "read", this.doc)) {
				const label = frappe.utils.escape_html(__(code_field.label));
				const description = frappe.utils.escape_html(frappe.boot?.aki_customer_auto_numbering
					? __("The AC customer number is assigned on save.")
					: __("Assigned on save from the customer naming rule."));
				this.docfields.splice(position, 0, {
					fieldname: "aki_customer_code_note",
					fieldtype: "HTML",
					options: `<div class="form-group"><div class="control-label">${label}</div><div class="text-muted aki-field-note">${description}</div></div>`,
				});
				position += 1;
			}
			// Frappe reattaches the document's field metadata when it refreshes the dialog.
			const docname = this.doc?.name;
			const payment_terms = docname && frappe.meta.get_docfield("Customer", "payment_terms", docname);
			if (payment_terms && frappe.perm.get_field_display_status(payment_terms, this.doc) === "Write") {
				payment_terms.label = __("Default Collection Mode");
				payment_terms.description = __("Used as the default on new sales orders and invoices.");
				this.docfields.splice(position, 0, payment_terms);
			}
			const credit_days = docname && frappe.meta.get_docfield("Customer", "custom_credit_days", docname);
			if (credit_days) credit_days.label = __("Reference Credit Days");
			const fields = [
				{ fieldname: "custom_party_quick_entry_section", label: __("客户信息"), fieldtype: "Section Break" },
				{ fieldname: "custom_excel_contact_name", label: __("联系人"), fieldtype: "Data" },
				{ fieldname: "custom_excel_contact_phone", label: __("联系电话"), fieldtype: "Data" },
				{ fieldname: "custom_excel_address", label: __("地址"), fieldtype: "Small Text" },
				{ fieldname: "custom_party_quick_entry_column", fieldtype: "Column Break" },
				credit_days,
				{ fieldname: "custom_responsible_sales_person", label: __("业务人员"), fieldtype: "Link", options: "Sales Person" },
			];
			this.docfields.push(...fields.filter(Boolean));
			const salesperson = this.docfields.find((field) => field.fieldname === "custom_responsible_sales_person");
			if (salesperson) salesperson.get_query = () => ({ filters: { is_group: 0, enabled: 1 } });
		}
		return render_dialog.apply(this, args);
	};
})();
