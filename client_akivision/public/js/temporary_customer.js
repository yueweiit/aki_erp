frappe.provide("client_akivision.temporary_customer");

(() => {
	const api = "client_akivision.utils.temporary_customer";
	const ui = client_akivision.temporary_customer;
	ui.can_create = () => frappe.boot?.aki_temporary_customers && frappe.model.can_create("Customer");

	ui.create = (initial_name, select_customer) => {
		const dialog = new frappe.ui.Dialog({
			title: __("Add Temporary Customer"),
			fields: [
				{ fieldname: "short_name", label: __("Customer Short Name"), fieldtype: "Data",
					reqd: 1, default: initial_name || "", maxlength: 140 },
				{ fieldname: "matches", fieldtype: "HTML" },
			],
			primary_action_label: __("Save"),
			async primary_action(values) {
				const button = dialog.get_primary_btn().prop("disabled", true);
				try {
					const { message } = await frappe.call({ method: api + ".create", args: values });
					dialog.hide();
					await select_customer(message, values.short_name.trim());
				} finally {
					button.prop("disabled", false);
				}
			},
		});
		const input = dialog.fields_dict.short_name.$input;
		const matches = dialog.fields_dict.matches.$wrapper;
		const suggest = frappe.utils.debounce(async () => {
			const term = input.val().trim();
			if (!term || !dialog.display || !frappe.model.can_read("Customer")) return;
			const rows = await frappe.db.get_list("Customer", {
				fields: ["name", "customer_name"], filters: { disabled: 0 }, limit: 5,
				or_filters: { customer_name: term, custom_aki_customer_short_name: term },
			});
			if (!dialog.display || input.val().trim() !== term || !rows.length) return;
			matches.empty();
			$("<div>").addClass("text-muted small").text(__("Existing customers with this name")).appendTo(matches);
			for (const row of rows) {
				$("<button type='button'>").addClass("btn btn-default btn-xs mr-2")
					.text(row.customer_name + " · " + row.name).appendTo(matches).on("click", () => {
						dialog.hide();
						select_customer(row.name, row.customer_name);
					});
			}
		}, 200);
		input.on("input", () => { matches.empty(); suggest(); });
		dialog.on_page_show = suggest;
		dialog.show();
	};

	ui.promote = (frm) => {
		const dialog = new frappe.ui.Dialog({
			title: __("Convert to Formal Customer"),
			fields: [{ fieldname: "full_name", label: __("Official Customer Name"), fieldtype: "Data",
				reqd: 1, default: frm.doc.customer_name, maxlength: 140 }],
			primary_action_label: __("Convert to Formal Customer"),
			primary_action: ({ full_name }) => submit(full_name, false),
		});
		async function submit(full_name, confirm_distinct) {
			const button = dialog.get_primary_btn().prop("disabled", true);
			try {
				const { message } = await frappe.call({ method: api + ".promote",
					args: { temporary_number: frm.doc.custom_aki_temporary_number, full_name, confirm_distinct } });
				if (message.review_required) {
					if (message.can_confirm) {
						frappe.confirm(__("A formal customer already has this name. Confirm these are different customers?"),
							() => submit(full_name, true));
					} else {
						frappe.msgprint(__("A formal customer already has this name. Ask a master data maintainer to review it."));
					}
					return;
				}
				dialog.hide();
				frappe.show_alert({ message: __("Formal customer number {0} assigned.", [message.name]), indicator: "green" });
				await frappe.set_route("Form", "Customer", message.name);
			} finally {
				button.prop("disabled", false);
			}
		}
		dialog.show();
	};

	const previous = frappe.ui.form.ControlLink.link_options;
	const addOption = "aki_temporary_customer__link_option";
	const boundInputs = new WeakSet();
	function bindOrderPicker(control) {
		const input = control?.input;
		if (!input || boundInputs.has(input)) return;
		boundInputs.add(input);
		let query;
		input.addEventListener("input", () => {
			query = { order: control.frm.doc, text: control.get_label_value() };
		});
		input.addEventListener("blur", () => { query = undefined; });
		input.addEventListener("awesomplete-select", (event) => {
			if (event.text?.value !== addOption) {
				query = undefined;
				return;
			}
			const displayed = control.get_label_value();
			if (event.originalEvent?.keyCode === 9 && (!displayed || !control.input_matches_item(displayed.toLowerCase(), event.text))) {
				return;
			}
			const order = control.frm.doc;
			// A form refresh can redraw the Link while its search request is still pending.
			const typed = query?.order === order ? query.text : displayed;
			query = undefined;
			// ControlLink normally writes an empty value for action options. This picker
			// edits an order only when the user actually chooses a replacement.
			event.preventDefault();
			event.stopImmediatePropagation();
			event.originalEvent?.preventDefault?.();
			control.autocomplete_open = false;
			control.awesomplete.close();
			control.set_formatted_input(order.customer);
			ui.create(typed, (name, title) => {
				if (control.frm.doc !== order) return;
				frappe.utils.add_link_title("Customer", name, title);
				control.$input._created_new_doc = true;
				return control.set_value(name);
			});
		}, true);
	}
	frappe.ui.form.on("Sales Order", {
		refresh(frm) {
			if (ui.can_create()) bindOrderPicker(frm.fields_dict.customer);
		},
	});
	frappe.ui.form.ControlLink.link_options = function (control) {
		const options = previous?.call(this, control) || [];
		if (control.frm?.doctype !== "Sales Order" || control.df.fieldname !== "customer" || !ui.can_create()) {
			return options;
		}
		const label = __("Add Temporary Customer");
		bindOrderPicker(control);
		return options.concat({ value: addOption, label,
			html: $("<span>").addClass("link-option").text("+ " + label)[0].outerHTML,
		});
	};
})();
