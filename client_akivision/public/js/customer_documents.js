(() => {
	if (window.akiCustomerDocuments) return;
	window.akiCustomerDocuments = true;
	const contract = "AKI Sales Contract";

	function formats(doctype) {
		return frappe.get_list("Print Format", {doc_type: doctype})
			.filter(format => !format.disabled && !format.raw_printing && format.print_format_type !== "JS")
			.map(format => format.name);
	}

	function preview(frm, format) {
		if (cur_frm !== frm || frm.is_dirty()) return frappe.msgprint(__("Save your changes before printing."));
		const params = new URLSearchParams({
			doctype: frm.doctype, name: frm.doc.name, format, _lang: frappe.boot.lang,
		});
		window.open("/printview?" + params, "_blank", "noopener");
	}

	function delivery(frm) {
		const doc = frm.doc;
		const options = ["Standard", ...formats(frm.doctype)];
		const verified = doc.customer && doc.__onload?.aki_print_customer === doc.customer;
		const preferred = verified && doc.__onload?.aki_delivery_print_format;
		const standard = [frm.meta.default_print_format, "Delivery Note Standard", "Standard"]
			.find(name => options.includes(name));
		let selected = preferred || standard;
		let description = "";
		if (!verified) {
			selected = "";
			description = __("The customer's default format could not be verified. Select a format before printing.");
		} else if (!options.includes(selected)) {
			selected = standard;
			description = __("Customer format unavailable. Confirm the replacement before printing.");
		}
		frappe.prompt([{
			fieldtype: "Select", fieldname: "format", label: __("Print Format"), reqd: 1,
			options: verified ? options : ["", ...options],
			default: selected,
			description,
		}], ({format}) => {
			if (frm.doc === doc && options.includes(format)) preview(frm, format);
		}, __("Customer Delivery Note"), __("Preview"));
	}

	for (const doctype of ["Sales Order", "Quality Inspection", "Delivery Note"]) {
		frappe.ui.form.on(doctype, {
			refresh(frm) {
				if (frm.is_new() || frm.doc.docstatus === 2) return;
				if (doctype !== "Delivery Note" && frm.has_perm("write") && frm.doc.docstatus === 0) {
					const label = doctype === "Quality Inspection" ? __("Attach Inspection Files") : __("Attach Customer Contract");
					frm.add_custom_button(label, () => {
						const doc = frm.doc;
						new frappe.ui.FileUploader({
							doctype, docname: doc.name, allow_multiple: true,
							make_attachments_public: false, allow_toggle_private: false,
							on_success(file) {
								if (frm.doc === doc) frm.attachments.update_attachment(file);
							},
						});
					});
				}
				if (doctype === "Quality Inspection" || !frappe.model.can_print(doctype, frm)) return;
				if (doctype === "Delivery Note") {
					frm.add_custom_button(__("Customer Delivery Note"), () => delivery(frm));
				} else if (formats(doctype).includes(contract)) {
					frm.add_custom_button(__("Sales Contract"), () => preview(frm, contract));
				}
			},
		});
	}
})();
