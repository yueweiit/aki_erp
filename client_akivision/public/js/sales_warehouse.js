(() => {
	const awaiting = "Awaiting Warehouse";
	const pending = "custom_aki_awaiting_warehouse";
	const pickWarehouse = __("Specify Source Warehouse");
	const confirm = __("Confirm Warehouse and Deliver Available Stock");
	const tools = __("Tools");
	const regular = doc => doc?.doctype === "Sales Order"
		&& frappe.meta.has_field("Sales Order", pending)
		&& (!doc.order_type || doc.order_type === "Sales")
		&& !Number(doc.is_subcontracted) && !Number(doc.is_internal_customer)
		&& !Number(doc.skip_delivery_note) && !doc.inter_company_order_reference;

	// Preserve explicit values from route options, mapped documents and edited rows.
	const getDefault = frappe.model.get_default_value;
	frappe.model.get_default_value = function (field, doc, parent) {
		if (doc.doctype === "Sales Order" && field.fieldname === "set_warehouse" && regular(doc)) return;
		if (doc.doctype === "Sales Order Item" && field.fieldname === "warehouse" && regular(parent)) return;
		return getDefault.apply(this, arguments);
	};

	function orderWarehouse(frm) {
		if (!frappe.meta.has_field("Sales Order", pending)) return;
		frm.remove_custom_button(pickWarehouse, tools);
		if (!regular(frm.doc) || frm.doc.docstatus || frm.doc.set_warehouse || frm._akiShowWarehouse === frm.doc.name) {
			frm.toggle_display("set_warehouse", true);
			return;
		}
		frm.toggle_display("set_warehouse", false);
		frm.add_custom_button(pickWarehouse, () => {
			frm._akiShowWarehouse = frm.doc.name;
			frm.toggle_display("set_warehouse", true);
			frm.remove_custom_button(pickWarehouse, tools);
			frm.get_field("set_warehouse")?.set_focus();
		}, tools);
	}

	frappe.ui.form.on("Sales Order", {
		refresh: orderWarehouse,
		order_type: orderWarehouse,
		is_subcontracted: orderWarehouse,
	});

	function awaitingWarehouse(frm) {
		return frm.doc.docstatus === 0 && frm.doc.custom_aki_dispatch_status === awaiting;
	}

	function installWarehouseControls(frm) {
		if (frm._akiWarehouseControls) return;
		frm._akiWarehouseControls = true;
		const setWarehouse = frm.cscript.set_warehouse;
		const headerQuery = frm.fields_dict.set_warehouse.get_query;
		const lineQuery = frm.fields_dict.items.grid.get_field("warehouse").get_query;
		const restrictWarehouse = original => function () {
			if (!awaitingWarehouse(frm)) return original?.apply(this, arguments);
			return {
				filters: {
					company: frm.doc.company,
					name: ["in", frm.doc.__onload?.aki_source_warehouses || []],
				},
			};
		};
		frm.set_query("set_warehouse", restrictWarehouse(headerQuery));
		frm.set_query("warehouse", "items", restrictWarehouse(lineQuery));
		frm.cscript.set_warehouse = function () {
			if (!awaitingWarehouse(frm)) return setWarehouse?.apply(this, arguments);
			const fixed = frm.doc.__onload?.aki_fixed_warehouses || {};
			return Promise.all(frm.doc.items.map(row => frappe.model.set_value(
				row.doctype, row.name, "warehouse", fixed[row.so_detail] || frm.doc.set_warehouse || "",
			)));
		};
	}

	frappe.ui.form.on("Delivery Note", {
		refresh(frm) {
			if (!awaitingWarehouse(frm)) return;
			frm.set_intro(__("Select the source warehouse and confirm to process the available quantity."), "orange");
			if (!frm.doc.__onload?.aki_can_confirm_warehouse) return;
			installWarehouseControls(frm);
			const choices = Object.entries(frm.doc.__onload.aki_warehouse_suggestions || {});
			if (choices.length) {
				const suggestions = choices.map(([item, warehouse]) => `${item} · ${warehouse}`).join(" / ");
				frm.set_df_property("set_warehouse", "description",
					__("Suggested warehouses: {0}", [frappe.utils.escape_html(suggestions)]));
			}
			frm.add_custom_button(confirm, async () => {
				if (frm.is_dirty()) {
					await frm.save();
					if (frm.is_dirty()) return;
				}
				const { message } = await frappe.call({
					method: "client_akivision.utils.sales_warehouse.confirm_delivery_warehouse",
					type: "POST",
					args: { delivery_note: frm.doc.name, modified: frm.doc.modified },
					freeze: true,
					freeze_message: __("Confirming Source Warehouse"),
				});
				if (!message?.confirmed) return;
				await frm.reload_doc();
				frappe.show_alert({
					message: message.queued ? __("Warehouse confirmed. Fulfilment has been queued.") : __("Source warehouse confirmed."),
					indicator: "green",
				});
			});
			frm.change_custom_button_type(confirm, null, "primary");
		},
	});
})();
