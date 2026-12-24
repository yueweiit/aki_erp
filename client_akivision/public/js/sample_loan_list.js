// Show the original loan alongside each receipt. Keep non-sales list preferences intact.
(() => {
	const sales = frappe.boot?.aki_permission_policy?.sales_samples;
	for (const dt of ["Sample Loan Out", "Sample Loan In", "Sample Loan Out Return", "Sample Loan In Return"]) {
		const outward = dt.startsWith("Sample Loan Out");
		const returned = dt.endsWith(" Return");
		if (!sales && returned) continue;
		const settings = (frappe.listview_settings[dt] ||= {});
		if (settings.aki_sample_columns) continue;
		settings.aki_sample_columns = true;
		const handler = outward ? "handled_by" : "loaned_by";
		if (!returned) {
			// Joining User for the title also filters out historical loans with no linked account.
			const onload = settings.onload;
			settings.onload = function (list) {
				onload?.call(this, list);
				delete list.link_field_title_fields?.[handler];
			};
			settings.formatters ||= {};
			settings.formatters[handler] ||= (value, df, doc) => {
				const label = frappe.boot.user_info?.[value]?.fullname || value || doc.loaned_by || "—";
				return `<span class="ellipsis">${frappe.utils.escape_html(label)}</span>`;
			};
			if (outward) settings.add_fields = [...new Set([...(settings.add_fields || []), "loaned_by"])];
		}
		if (!sales) continue;
		const fields = returned ? [
			outward ? ["sample_loan_out", __("Sample Loan Out")] : ["sample_loan_in", __("Sample Loan In")],
			["return_date", outward ? __("Received Back Date") : __("Return Date")],
			["return_qty", outward ? __("Received Back Qty") : __("Return Qty")],
			["status", __("Status")],
		] : [
			[handler, __("Sample Handler")],
			["loan_date", outward ? __("Loan Date") : __("Borrow Date")],
			["expected_return_date", __("Expected Return Date")],
			["total_qty", outward ? __("Lent Qty") : __("Borrowed Qty")],
			["returned_qty", outward ? __("Received Back Qty") : __("Returned Qty")],
			["status", __("Status")],
		];
		const required = fields.map(([key]) => key);
		settings.add_fields = [...new Set([...(settings.add_fields || []), ...required])];
		const onload = settings.onload;
		settings.onload = function (list) {
			onload?.call(this, list);
			const setup = list.setup_columns.bind(list);
			list.setup_columns = function () {
				setup();
				this.columns = this.columns.filter(col => ["Subject", "Tag"].includes(col.type));
				for (const [fieldname, label] of fields) {
					const field = frappe.meta.get_docfield(dt, fieldname);
					if (field) this.columns.push({type: "Field", df: {...field, label}});
				}
			};
			list.setup_columns();
			list.render_header(true);
		};
	}
})();
