function setup_aki_party_list_code(listview, fieldname) {
	const escape = frappe.utils.escape_html;
	const doctype = listview.doctype;
	listview.settings.formatters[fieldname] = function (value, _df, doc) {
		if (frappe.get_meta(doctype).masked_fields?.includes(fieldname)) {
			return `<span class="ellipsis">${escape(value || "-")}</span>`;
		}

		const has_code = String(value ?? "").trim() !== "";
		const filter_field = has_code ? fieldname : "name";
		const code = escape(has_code ? value : doc.name);
		const label = has_code ? "" : escape(__("System ID"));
		const prefix = label ? `<small class="text-muted">${label}</small> ` : "";
		return `<button type="button" class="btn btn-link p-0 mw-100 text-reset text-left ellipsis aki-party-code-filter"
			data-code-field="${filter_field}" data-code-value="${code}" title="${label ? label + " " : ""}${code}">${prefix}${code}</button>`;
	};

	const selector = ".aki-party-code-filter";
	listview.$result.off("click.akiPartyCode", selector).on("click.akiPartyCode", selector, async (event) => {
		event.stopPropagation();
		const { codeField, codeValue } = event.currentTarget.dataset;
		const filter_area = listview.filter_area;
		await filter_area.remove(codeField);
		// Add one equality filter without parsing the code as filter syntax.
		await filter_area.filter_list.add_filters([[doctype, codeField, "=", codeValue]]);
		filter_area.debounced_refresh_list_view();
	});
}
