(() => {
	const ns = window.client_akivision ||= {};
	const api = "client_akivision.utils.desk_data_export.";

	ns.export_workspace = function (root, {doctype, view, set_enabled}) {
		const names = view?.get_checked_items(true) || [];
		const list_filters = view?.get_filters_for_args() || [];
		const product = Boolean(view?._sales_product_view);
		const product_scope = product ? view.product_scope : undefined;
		let picker, filter_group, request = 0;
		const controls = $("<div>", {class: "aki-transfer-controls"}).appendTo(root);

		function select(label, role, options) {
			const wrapper = $("<label>", {text: label}).appendTo(controls);
			const input = $("<select>", {class: "form-control", "data-role": role}).appendTo(wrapper);
			for (const [value, title] of options) input.append(new Option(title, value));
			return input;
		}
		const register = view?.register_update;
		const purposes = [["update", __("Update template")]];
		if (!register) purposes.unshift(["view", __("Business data")]);
		const purpose = select(__("Export purpose"), "export-purpose", purposes);
		const format = select(__("File Type"), "export-format", [["Excel", "Excel (.xlsx)"], ["CSV", "CSV"]]);
		const scopes = [];
		if (names.length) scopes.push(["selected", __("Selected records ({0})", [names.length])]);
		if (list_filters.length) scopes.push(["filtered", __("Current filters (all pages)")]);
		if (!register) {
			const all_label = view?.akiSubcontracting ? __("All subcontracting records")
				: product ? __("All permitted products") : __("All permitted records");
			scopes.push(["all", all_label]);
		}
		else if (!names.length) scopes.push(["filtered", __("System records matching the current filters (all pages)")]);
		const scope = select(__("Records to export"), "export-scope", scopes);
		if (!view) {
			const filter_area = $("<div>", {class: "aki-export-filters"}).appendTo(root);
			filter_group = new frappe.ui.FilterGroup({
				parent: filter_area, doctype,
				on_change() {
					const has_filters = Boolean(filter_group?.get_filters().length);
					scope[0].options[0] = new Option(has_filters ? __("Current filters (all pages)") : __("All permitted records"),
						has_filters ? "filtered" : "all");
				},
			});
			scope.prop("disabled", true);
		}
		const hint = $("<p>", {class: "text-muted small", hidden: true,
			text: __("Keep the document ID and the IDs of included detail rows when updating.")}).appendTo(root);
		const fields = $("<div>", {"data-role": "export-fields"}).appendTo(root);

		async function load_fields() {
			const revision = ++request;
			set_enabled(false);
			picker?.dispose();
			picker = null;
			fields.empty().text(__("Loading..."));
			const mode = purpose.val();
			hint.prop("hidden", mode !== "update");
			let message;
			try {
				({message} = await frappe.call(api + "get_export_options", {doctype, purpose: mode}));
			} catch {
				if (revision === request) {
					fields.empty();
					$("<button>", {type: "button", class: "btn btn-default btn-sm", text: __("Retry")})
						.one("click", load_fields).appendTo(fields);
				}
				return;
			}
			if (revision !== request) return;
			purpose.find('option[value="update"]').prop("disabled", !message.can_update);
			const groups = message.groups;
			if (view && mode === "view") {
				const default_columns = view.export_columns ?? view.columns ?? [];
				const default_fields = new Set(default_columns.map(column => column.df?.fieldname)
					.map(name => name === "custom_order_number" ? "name" : name));
				const main = groups.find(g => g.key === doctype);
				if (main?.fields.some(f => default_fields.has(f.fieldname))) {
					const by_name = new Map(main.fields.map(f => [f.fieldname, f]));
					for (const field of main.fields) field.default_selected = default_fields.has(field.fieldname);
					main.fields = [...Array.from(default_fields, name => by_name.get(name)).filter(Boolean),
						...main.fields.filter(f => !f.default_selected)];
				}
			}
			picker = ns.transfer_field_picker(fields, groups);
			set_enabled(true);
		}
		purpose.on("change", load_fields);
		if (!register) purpose.find('option[value="update"]').prop("disabled", true);
		load_fields();
		return {
			download() {
				if (!picker) return;
				const selected = picker.selected();
				if (!selected[doctype]?.length) return frappe.msgprint(__("Select at least one main document field."));
				if (register) {
					return open_url_post("/api/method/client_akivision.client_akivision.api.sales_register_export.download_register", {
						doctype, purpose: "update", fields: selected, file_type: format.val(),
						filters: register.filters, ...(names.length ? {names} : {}),
					});
				}
				const filters = filter_group ? filter_group.get_filters().map(f => f.slice(0, 4)) : list_filters;
				const range = filter_group ? (filters.length ? "filtered" : "all") : scope.val();
				open_url_post("/api/method/" + api + "download_desk_export", {
					doctype, purpose: purpose.val(), fields: selected, file_type: format.val(),
					scope: range, filters: range === "filtered" ? filters : [],
					names: range === "selected" ? names : [], product_table: Number(product),
					...(product_scope ? {product_scope} : {}),
					...(view?.akiSubcontracting ? {aki_subcontracting: 1} : {}),
				});
			},
			dispose() {
				request++;
				picker?.dispose();
				root.empty();
			},
		};
	};

	ns.open_list_export = function (view) {
		let workspace;
		const dialog = new frappe.ui.Dialog({
			title: __("Export {0}", [__(view.doctype)]), size: "extra-large",
			fields: [{fieldname: "options_html", fieldtype: "HTML"}],
			primary_action_label: __("Export"), primary_action: () => workspace.download(),
		});
		workspace = ns.export_workspace(dialog.fields_dict.options_html.$wrapper, {
			doctype: view.doctype, view, set_enabled: enabled => dialog.get_primary_btn().prop("disabled", !enabled),
		});
		dialog.onhide = () => workspace.dispose();
		dialog.show();
	};

	const install = () => {
		const proto = window.frappe?.views?.ListView?.prototype;
		if (!proto || proto.aki_export_workspace) return Boolean(proto);
		const original_menu = proto.get_menu_items;
		const original_actions = proto.get_actions_menu_items;
		proto.get_menu_items = function () {
			const items = original_menu.call(this);
			if (frappe.model.can_export(this.doctype)) {
				items.push({label: __("Export"), standard: true, action: () => ns.open_list_export(this)});
			}
			return items;
		};
		proto.get_actions_menu_items = function () {
			const items = original_actions.call(this);
			const label = __("Export", null, "Button in list view actions menu");
			// Frappe adds the bulk action unconditionally, even for read-only users.
			const is_export = i => i.standard && i.label === label;
			if (!frappe.model.can_export(this.doctype)) return items.filter(i => !is_export(i));
			const item = items.find(is_export);
			if (item) item.action = () => ns.open_list_export(this);
			return items;
		};
		proto.aki_export_workspace = true;
		return true;
	};
	if (!install()) $(document).on("app_ready.akiDataExport", install);
})();
