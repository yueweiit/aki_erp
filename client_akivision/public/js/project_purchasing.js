(() => {
	const method = "client_akivision.utils.project_purchasing.";
	const esc = value => frappe.utils.escape_html(String(value ?? ""));
	frappe.ui.form.on("Project", {
		refresh(frm) {
			if (frm.is_new()) return;
			if (frappe.model.can_read("Sales Order")) {
				frm.add_custom_button(__("Sales Orders"), () => frappe.set_route("List", "Sales Order", {project: frm.doc.name}));
			}
			if (!frm.fields_dict.custom_purchase_links) return;
			const policy = frappe.boot.aki_permission_policy;
			if (!policy?.project_finance) return;
			if (!frappe.perm.has_perm("Project", 9, "read", frm.doc)) return;
			const protection = frappe.boot.aki_amount_protection;
			const grants = protection?.grants?.[frm.doc.company] || [];
			const canRead = frappe.model.can_read("Purchase Order");
			if (canRead && (!protection?.enabled || (grants.includes("purchase") && grants.includes("cost")))) {
				frm.add_custom_button(__("Purchase Commitments"), () => show(frm), __("Purchasing"));
			}
			if (frappe.boot.read_only) return;
			if (frappe.model.can_create("Purchase Order")) {
				frm.add_custom_button(__("New Purchase Order"), () => frappe.new_doc("Purchase Order", {project: frm.doc.name, company: frm.doc.company}), __("Purchasing"));
			}
			if (canRead && !protection?.enabled && !frm.read_only && frm.has_perm("write")) {
				frm.add_custom_button(__("Associate Historical Purchases"), () => associate(frm), __("Purchasing"));
			}
		}
	});
	async function show(frm) {
		let start = 0;
		const dialog = new frappe.ui.Dialog({title: __("Purchase Commitments"), size: "extra-large", fields: [{fieldname: "results", fieldtype: "HTML"}]});
		async function render() {
			const {message: data} = await frappe.call({method: method + "get_overview", args: {project: frm.doc.name, start, page_length: 50}});
			const summary = data.restricted ? __("Visible subtotal only; some purchase records are restricted.") : __("Purchase Order Net Amount");
			const $box = dialog.fields_dict.results.$wrapper;
			$box.html(`<p>${esc(summary)}: <strong>${esc(format_currency(data.visible_subtotal, data.currency))}</strong></p><table class="table table-bordered"><thead><tr>${["Purchase Order", "Supplier", "Item", "Qty", "Net Amount", "Base Net Amount", "Status", "Association Source"].map(x => `<th>${esc(__(x))}</th>`).join("")}</tr></thead><tbody>${data.rows.map(r => `<tr><td><a data-order="${esc(r.purchase_order)}">${esc(r.purchase_order)}</a></td><td>${esc(r.supplier)}</td><td>${esc(r.item_code)}</td><td>${esc(r.qty)}</td><td>${esc(format_currency(r.net_amount, r.currency))}</td><td>${esc(format_currency(r.base_net_amount, data.currency))}</td><td>${esc(__(r.status))}</td><td>${esc(__(r.association_source))}${r.association_source === "Historical" && !frappe.boot.aki_amount_protection?.enabled && !frappe.boot.read_only && !frm.read_only && frm.has_perm("write") ? `<button class="btn btn-xs btn-default" data-unlink="${esc(r.purchase_order_item)}">${esc(__("Remove Association"))}</button>` : ""}</td></tr>`).join("")}</tbody></table><button class="btn btn-default prev">${esc(__("Previous"))}</button> <button class="btn btn-default next">${esc(__("Next"))}</button>`);
			$box.find("[data-order]").on("click", function () {frappe.set_route("Form", "Purchase Order", this.dataset.order);});
			$box.find(".prev").prop("disabled", !start).on("click", () => {start -= 50; render();});
			$box.find(".next").prop("disabled", start + 50 >= data.visible_count).on("click", () => {start += 50; render();});
			$box.find("[data-unlink]").on("click", function () {
				frappe.prompt({fieldname: "reason", fieldtype: "Small Text", label: __("Reason"), reqd: 1}, async values => {
					await frappe.call({method: method + "unlink_item", args: {project: frm.doc.name, purchase_order_item: this.dataset.unlink, reason: values.reason}});
					await frm.reload_doc(); await render();
				});
			});
		}
		dialog.show(); await render();
	}
	function associate(frm) {
		let request = 0;
		const dialog = new frappe.ui.Dialog({title: __("Associate Historical Purchases"), fields: [
			{fieldname: "purchase_order", fieldtype: "Link", options: "Purchase Order", label: __("Purchase Order"), reqd: 1, get_query: () => ({filters: {company: frm.doc.company, docstatus: 1}}), onchange: async () => {
				const seq = ++request; const po = dialog.get_value("purchase_order");
				dialog.fields_dict.items.df.data = []; dialog.fields_dict.items.grid.refresh();
				if (!po) return;
				const {message} = await frappe.call({method: method + "available_items", args: {project: frm.doc.name, purchase_order: po}});
				if (seq !== request) return;
				dialog.fields_dict.items.df.data = message.map(r => ({
					purchase_order_item: r.name, source_line: frappe.aki_source_lines.lineText(r), qty: r.qty, selected: 1,
				}));
				dialog.fields_dict.items.grid.refresh();
			}},
			{fieldname: "items", fieldtype: "Table", label: __("Purchase Items"), cannot_add_rows: true, cannot_delete_rows: true, fields: [
				{fieldname: "selected", fieldtype: "Check", label: __("Select"), in_list_view: 1},
				{fieldname: "purchase_order_item", fieldtype: "Data", hidden: 1},
				{fieldname: "source_line", fieldtype: "Data", label: __("Source Line"), read_only: 1,
					in_list_view: 1, columns: 6, formatter: (_value, _df, _options, row) => esc(row?.source_line)},
				{fieldname: "qty", fieldtype: "Float", label: __("Qty"), read_only: 1, in_list_view: 1}
			]}
		], primary_action_label: __("Associate"), primary_action: async values => {
			await frappe.call({method: method + "link_items", args: {project: frm.doc.name, purchase_order: values.purchase_order, items: (values.items || []).filter(r => r.selected).map(r => r.purchase_order_item)}});
			dialog.hide(); await frm.reload_doc();
		}});
		dialog.show();
	}
})();
