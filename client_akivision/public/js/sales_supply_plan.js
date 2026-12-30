(() => {
	const api = "client_akivision.utils.supply_view.";
	const escape = (value) => frappe.utils.escape_html(String(value ?? ""));
	const amount = (value) => escape(format_number(value || 0, null, 4));
	const method = (route) => route === "Manufacture" ? __("Make in-house") : __("Buy externally");

	async function show_plan(frm) {
		const show_sales_qty = frm.doctype === "Sales Order";
		const source = {doctype: frm.doctype, name: frm.doc.name};
		const rows = await frappe.xcall(api + "get_plan", source);
		if (!rows?.length) {
			frappe.msgprint(__("No supply demands have been planned for this document yet."));
			return;
		}
		const dialog = new frappe.ui.Dialog({
			title: __("Supply Plan"), size: "extra-large",
			fields: [{fieldname: "detail", fieldtype: "HTML"}],
		});
		const body = rows.map((row, index) => {
			const sales_qty = row.ordered_qty == null ? "" : amount(row.ordered_qty) + " / " + amount(row.delivered_qty);
			const refs = row.references.map((ref) =>
				frappe.utils.get_form_link(ref.doctype, ref.name, true, escape(ref.name))
			).join("<br>");
			const choice = row.can_choose && row.available_routes?.length ?
				'<br><button type="button" class="btn btn-xs btn-default" data-choose="' + index + '">' +
				escape(row.status === "Review" ? __("Change supply method") : __("Select supply method")) + '</button>' : "";
			const methods = (row.supply_methods || []).map(route => escape(method(route))).join(" / ");
			const status = row.status === "Open" ? "Awaiting recalculation" : row.status;
			const notes = [status, row.reason, row.buying_note, ...(row.next_actions || [])]
				.filter(Boolean).map(note => escape(__(note))).join("<br>");
			return '<tr><td>' + escape(row.customer_order_no) + '<br>' + escape(row.work_order || "") +
				'</td><td>' + escape(row.item_code) + '<br>' + escape(row.warehouse) + '<br>' + escape(__(row.stock_uom || "")) +
				'</td><td>' + (methods || "—") + choice + '</td><td>' + escape(row.decision_reason || "—") +
				'</td><td>' + escape(frappe.datetime.str_to_user(row.need_date)) +
				(show_sales_qty ? '</td><td>' + sales_qty : '') +
				'</td><td>' + amount(row.required_qty) + '</td><td>' + amount(row.stock_qty) +
				'</td><td>' + amount(row.incoming_qty) + '</td><td>' + amount(row.held_qty) +
				'</td><td>' + amount(row.arranged_qty) + '</td><td>' + amount(row.shortage_qty) +
				'</td><td>' + notes + '</td><td>' + refs + '</td></tr>';
		}).join("");
		const labels = ["Customer Order / Work Order", "Item / Warehouse", "Supply Method", "Supply Decision Basis",
			"Required By", "Outstanding Demand",
			"Available Stock Allocated", "Allocated Incoming Quantity", "Awaiting Quality Release",
			"Planned Supply", "Unplanned Shortage", "Status", "Supply References"];
		if (show_sales_qty) labels.splice(5, 0, "Ordered / Delivered");
		const detail = dialog.fields_dict.detail.$wrapper;
		detail.html('<div class="table-responsive"><table class="table table-bordered" style="overflow-wrap:anywhere"><thead><tr>' +
			labels.map((label, i) => '<th style="min-width:' +
				(i < 4 || i >= labels.length - 2 ? 124 : 88) + 'px">' + escape(__(label)) + "</th>").join("") + "</tr></thead><tbody>" +
			body + "</tbody></table></div>");
		detail.on("click", "[data-choose]", function () {
			const row = rows[Number(this.dataset.choose)];
			const select = new frappe.ui.Dialog({
				title: row.status === "Review" ? __("Change supply method") : __("Select supply method"),
				fields: [{fieldtype: "Select", fieldname: "route", label: __("Selected Supply Method"),
					description: escape(row.item_code) + " · " + amount(row.shortage_qty) + " " + escape(row.stock_uom),
					options: [{label: "", value: ""}, ...row.available_routes.map(value => ({label: method(value), value}))],
					reqd: 1}],
				primary_action_label: __("Confirm"),
				async primary_action(values) {
					await frappe.xcall(api + "choose_source", {...source, demand: row.name, route: values.route,
						revision: row.choice_revision});
					select.hide();
					dialog.hide();
					frappe.show_alert(__("Supply planning has been queued."));
				},
			});
			select.show();
		});
		dialog.show();
	}

	function adjust_work_order_plan(frm) {
		if (frm.is_dirty()) {
			frappe.msgprint(__("Save the work order before adjusting planned production."));
			return;
		}
		const name = frm.doc.name;
		const modified = frm.doc.modified;
		const dialog = new frappe.ui.Dialog({
			title: __("Adjust Planned Production Quantity"),
			fields: [{
				fieldtype: "Float", fieldname: "quantity", label: __("Planned Production Quantity"),
				default: frm.doc.qty, reqd: 1,
				description: __("Sales allocation {0}. Additional units are planned for stock.", [
					format_number(flt(frm.doc.qty) - flt(frm.doc.custom_aki_stock_build_qty)),
				]),
			}],
			primary_action_label: __("Confirm"),
			async primary_action(values) {
				await frappe.call({
					method: "client_akivision.utils.work_order_plan_quantity.adjust",
					args: {work_order: name, quantity: values.quantity, modified},
					btn: dialog.get_primary_btn(),
					freeze: true,
				});
				dialog.hide();
				await frm.reload_doc();
			},
		});
		dialog.show();
	}

	for (const doctype of ["Sales Order", "Work Order", "Material Request"]) {
		frappe.ui.form.on(doctype, {refresh(frm) {
			if (frm.is_new() || !frm.doc.__onload?.aki_has_supply_plan) return;
			frm.add_custom_button(__("Supply Plan"), () => show_plan(frm));
			if (doctype === "Work Order" && frm.doc.__onload.aki_independent_supply && frm.perm?.[0]?.write) {
				frm.add_custom_button(__("Recalculate supply plan"), async () => {
					await frappe.xcall("client_akivision.utils.supply_work_orders.replan_work_order",
						{work_order: frm.doc.name});
					frappe.show_alert(__("Supply planning has been queued."));
				});
			}
			if (doctype === "Work Order" && frm.doc.__onload.aki_can_adjust_planned_production) {
				frm.add_custom_button(__("Adjust Planned Production Quantity"), () => adjust_work_order_plan(frm));
			}
		}});
	}
})();
