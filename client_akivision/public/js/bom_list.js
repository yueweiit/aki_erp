(function () {
	const settings = frappe.listview_settings.BOM = frappe.listview_settings.BOM || {};
	const original_onload = settings.onload;
	settings.onload = function (listview) {
		if (original_onload) original_onload.call(this, listview);
		if (listview.__single_bom_entry) return;
		listview.__single_bom_entry = true;
		const get_representative_filters = async () => {
			const { message: names } = await frappe.call(
				"client_akivision.client_akivision.api.bom.get_bom_list_entries"
			);
			return [["BOM", "name", "in", names?.length ? names : [""]]];
		};
		// Report Builder calls onload before creating its footer.
		listview.aki_get_additional_filters = get_representative_filters;
		if (listview.aki_pager || listview.view_name === "Report") {
			// Resolve the versions for each page request. Only user filters belong in
			// the URL and changing the representative of an item needn't reset its page.
			if (listview.aki_pager) listview.aki_pager.get_additional_filters = get_representative_filters;
			return;
		}
		let representative_filters = [["BOM", "name", "in", [""]]];
		const original_filters = listview.get_filters_for_args.bind(listview);
		listview.get_filters_for_args = function () {
			return [...original_filters(), ...representative_filters];
		};
		const original_refresh = listview.refresh.bind(listview);
		let request = 0;
		listview.refresh = async function (...args) {
			const current = ++request;
			const filters = await get_representative_filters();
			if (current !== request) return;
			representative_filters = filters;
			return original_refresh(...args);
		};
	};
})();
