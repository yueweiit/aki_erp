(() => {
	const api = "client_akivision.utils.material_watch.";
	const active = ["Not Started", "In Process", "Stock Reserved", "Stock Partially Reserved"];

	async function open_watch(frm) {
		const doc = frm.doc;
		const rows = await frappe.xcall(api + "get_options", {work_order: doc.name}, "GET");
		if (frm.doc !== doc || window.cur_frm !== frm) return;
		if (!rows.length) return frappe.msgprint(__("No eligible source locations for this work order."));
		const selected = () => rows[Number(dialog.get_value("component"))];
		const apply = async (cancel) => {
			if (window.cur_frm !== frm || frm.doc !== doc || frm.is_dirty()) {
				return frappe.msgprint(__("Refresh the work order before changing alerts."));
			}
			const row = selected();
			const qty = cancel ? 0 : flt(dialog.get_value("qty"));
			if (!cancel && !(qty > 0)) return frappe.msgprint(__("Enter a positive quantity."));
			await frappe.call({
				method: api + "set_watch", type: "POST", freeze: true,
				args: {work_order: doc.name, item_code: row.item_code, warehouse: row.warehouse, qty},
			});
			dialog.hide();
			frappe.show_alert(cancel ? __("Arrival alert cancelled.") : __("Arrival alert saved."));
		};
		let dialog;
		function sync() {
			if (!dialog || !selected()) return;
			dialog.set_value("qty", selected().qty || null);
			dialog.get_secondary_btn().toggle(Boolean(selected().qty));
		}
		dialog = new frappe.ui.Dialog({
			title: __("Material Arrival Alert"),
			fields: [
				{fieldname: "component", label: __("Component and Source Location"), fieldtype: "Select",
					options: rows.map((row, index) => ({value: String(index), label:
						row.item_code + " · " + row.warehouse + (row.qty ? " · " + __("Waiting") : "")})),
					default: "0", onchange: sync},
				{fieldname: "qty", label: __("Notify When Available"), fieldtype: "Float", reqd: 1,
					description: __("Enter the required stock quantity. You will receive one desk alert once it is available.")},
			],
			primary_action_label: __("Save Alert"), primary_action: () => apply(false),
			secondary_action_label: __("Cancel Alert"), secondary_action: () => apply(true),
		});
		dialog.show();
		sync();
	}

	frappe.ui.form.on("Work Order", {
		refresh(frm) {
			if (frm.doc.docstatus !== 1 || !active.includes(frm.doc.status) ||
				!frappe.user.has_role(["Manufacturing User", "Manufacturing Manager", "System Manager"])) return;
			frm.add_custom_button(__("Material Arrival Alert"), () => open_watch(frm));
		},
	});
})();
