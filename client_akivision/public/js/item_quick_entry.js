(() => {
	const aki = window.client_akivision ||= {};

	aki.item_creation_serial_fields = function () {
		if (!cint(frappe.user_defaults?.enable_serial_and_batch_no_for_item)) return [];

		const fields = [];
		const doc = { doctype: "Item", __islocal: 1 };
		for (const fieldname of ["has_serial_no", "serial_no_series"]) {
			const meta = frappe.meta.get_docfield("Item", fieldname);
			if (!meta) break;
			const field = { ...meta };
			if (frappe.perm.get_field_display_status(field, doc) !== "Write") break;
			fields.push(field);
		}
		return fields;
	};

	aki.bind_item_creation_serial_fields = function (dialog) {
		if (!dialog.get_field("has_serial_no")) return;

		dialog.$wrapper.on(
			"change.akiItemSerial",
			'input[data-fieldname="is_stock_item"], input[data-fieldname="has_serial_no"]',
			({ target }) => {
				if (target.checked) return;
				if (target.dataset.fieldname === "is_stock_item") {
					return dialog.set_values({ has_serial_no: 0, serial_no_series: "" });
				}
				return dialog.set_value("serial_no_series", "");
			}
		);
	};

	const ItemQuickEntry = frappe.ui.form.ItemQuickEntryForm || frappe.ui.form.QuickEntryForm;
	frappe.ui.form.ItemQuickEntryForm = class extends ItemQuickEntry {
		render_dialog() {
			if (this.doc.__islocal) {
				const stock_index = this.docfields.findIndex((field) => field.fieldname === "is_stock_item");
				if (stock_index !== -1) {
					const fields = aki.item_creation_serial_fields().filter(
						(field) => !this.docfields.some((existing) => existing.fieldname === field.fieldname)
					);
					this.docfields.splice(stock_index + 1, 0, ...fields);
				}
			}
			super.render_dialog();
			if (this.doc.__islocal) aki.bind_item_creation_serial_fields(this);
		}
	};
})();
