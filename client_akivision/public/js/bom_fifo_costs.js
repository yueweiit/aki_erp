(() => {
	if (frappe.aki_fifo_cost_scripts_loaded) return;
	frappe.aki_fifo_cost_scripts_loaded = true;
	const service = "client_akivision.utils.bom_fifo_costs.";
	const esc = value => frappe.utils.escape_html(String(value ?? ""));
	const table = (headers, rows) => `<div class="table-responsive"><table class="table table-bordered">
		<thead><tr>${headers.map(label => `<th>${esc(__(label))}</th>`).join("")}</tr></thead>
		<tbody>${rows.join("")}</tbody></table></div>`;
	const row = values => "<tr>" + values.map(value => `<td>${esc(value)}</td>`).join("") + "</tr>";
	const wrapper = dialog => dialog.fields_dict.result.$wrapper;

	frappe.ui.form.on("Company", {
		refresh(frm) {
			if (frm.is_new() || !frappe.user.has_role("System Manager") || !frm.fields_dict.custom_aki_fifo_bom_cost) return;
			if (frm.doc.custom_aki_plan_supply) {
				frm.add_custom_button(__("Review unfulfilled orders"), async () => {
					const api = "client_akivision.utils.supply_backfill.";
					const company = frm.doc.name;
					const entries = [];
					const dialog = new frappe.ui.Dialog({
						title: __("Review unfulfilled orders"), size: "large",
						fields: [{fieldname: "result", fieldtype: "HTML"}],
						primary_action_label: __("Recalculate supply plan"),
						async primary_action() {
							await frappe.call({method: api + "queue_recovery", args: {company}, freeze: true});
							dialog.hide();
							frappe.show_alert(__("Supply planning has been queued."));
						},
					});
					async function load_page(after = "") {
						const {message} = await frappe.call({method: api + "preview", args: {company, after}, freeze: true});
						entries.push(...message.rows);
						wrapper(dialog).html(table(["Sales Order", "Item Code", "Warehouse", "Outstanding Demand"],
							entries.map(entry => row([entry.order, entry.item, entry.warehouse, entry.qty]))));
						if (message.next) {
							$("<button type='button' class='btn btn-default btn-sm'>").text(__("Load More"))
								.appendTo(wrapper(dialog)).one("click", () => load_page(message.next));
						}
					}
					await load_page();
					dialog.show();
				});
			}
			frm.add_custom_button(__("Purchase FIFO BOM Cost"), async () => {
				const company = frm.doc.name;
				const {message} = await frappe.call({method: service + "preview_switch", args: {company}, freeze: true});
				const dialog = new frappe.ui.Dialog({
					title: __("Purchase FIFO BOM Cost"), size: "extra-large",
					fields: [{fieldname: "result", fieldtype: "HTML"}],
					primary_action_label: message.enabled ? __("Restore Previous Cost Method") : __("Enable Purchase FIFO BOM Cost"),
					primary_action() {
						frappe.confirm(message.enabled
							? __("Restore the previous pricing method on BOMs affected by purchase FIFO costing for this company?")
							: __("Apply the previewed purchase FIFO method to active BOMs for this company?"),
						async () => {
							await frappe.call({
								method: service + "switch_costing", args: {company, activate: message.enabled ? 0 : 1},
								freeze: true,
							});
							dialog.hide();
							frappe.show_alert(__("BOM cost update queued."));
						});
					},
				});
				let entries = [];
				const render = page => {
					entries.push(...page.rows);
					wrapper(dialog).html(table(["BOM", "Currency", "Previous Material Cost", "FIFO Material Cost",
						"Previous Total Cost", "FIFO Total Cost", "Status", "Missing / Unpriced Stock"],
					entries.map(entry => row([
						entry.name, entry.currency, entry.old_material, entry.new_material, entry.old_total,
						entry.new_total, __(entry.status),
						[...entry.incomplete.map(part => `${part.item_code} (${part.missing} / ${part.unpriced})`),
							...entry.invalid_boms].join(", "),
					]))));
					if (page.next) {
						$("<button type='button' class='btn btn-default btn-sm'>").text(__("Load More"))
							.appendTo(wrapper(dialog)).on("click", async function () {
								$(this).prop("disabled", true);
								try {
									const next = await frappe.call({method: service + "preview_switch", args: {company, after: page.next}});
									render(next.message);
								} finally {
									$(this).prop("disabled", false);
								}
							});
					}
				};
				render(message);
				dialog.show();
			});
		},
	});

	frappe.ui.form.on("BOM", {
		refresh(frm) {
			if (frm.is_new() || !frm.doc.__onload?.aki_fifo_costs_view) return;
			frm.add_custom_button(__("Purchase FIFO Cost Sources"), async () => {
				const {message} = await frappe.call({
					method: service + "detail", args: {name: frm.doc.name}, freeze: true,
				});
				const dialog = new frappe.ui.Dialog({
					title: __("Purchase FIFO Cost Sources"), size: "extra-large",
					fields: [{fieldname: "result", fieldtype: "HTML"}],
				});
				const updated = message.updated ? frappe.datetime.str_to_user(message.updated) : "";
				const batches = item => item.batches.map(batch => [
					batch.warehouse, batch.purchase_order, batch.receipt, batch.release,
					batch.available_since, batch.qty,
					batch.rate === null ? __("Unpriced") : format_currency(batch.rate, message.currency),
				].filter(Boolean).join(" · ")).join("\n");
				wrapper(dialog).html(`<p>${esc(__(message.status || ""))} · ${esc(updated)}</p>`
					+ table(["Item Code", "Usage Quantity", "Shortage", "Unpriced Stock", "Material Cost", "Purchase Batches"],
						(message.items || []).map(item => row([
							item.item_code, item.qty, item.missing_qty, item.unpriced_qty,
							format_currency(item.amount, message.currency), batches(item),
						])))
					+ (message.invalid_boms?.length
						? `<p>${esc(__("Review referenced BOMs"))} · ${esc(message.invalid_boms.join(", "))}</p>` : ""));
				wrapper(dialog).find("tbody td:last-child").css("white-space", "pre-line");
				dialog.show();
			});
		},
	});
})();
