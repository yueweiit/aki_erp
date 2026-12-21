frappe.ui.form.on("Customer", {
	setup(frm) {
		frm.set_query("custom_aki_delivery_print_format", () => ({
			filters: {doc_type: "Delivery Note", disabled: 0, raw_printing: 0, print_format_type: "Jinja"},
		}));
		frm.set_query("custom_responsible_sales_person", () => ({
			filters: {
				enabled: 1,
				is_group: 0,
			},
		}));
	},
	refresh(frm) {
		if (frm.fields_dict.payment_terms) {
			frm.set_df_property("payment_terms", "label", __("Default Collection Mode"));
			frm.set_df_property("payment_terms", "description", __("Used as the default on new sales orders and invoices."));
		}
		if (frm.fields_dict.custom_credit_days) {
			frm.set_df_property("custom_credit_days", "label", __("Reference Credit Days"));
		}
		apply_customer_details_layout(frm);
		if (frm.doc.custom_aki_is_temporary) {
			frm.set_df_property("custom_customer_code", "read_only", 1);
			frm.page.set_indicator(__("Temporary Customer"), "orange");
			if (frm.doc.__onload?.aki_can_promote && !frm.is_dirty()) {
				frm.add_custom_button(__("Convert to Formal Customer"), () => {
					if (frm.is_dirty()) return frappe.msgprint(__("Save your changes before converting this customer."));
					client_akivision.temporary_customer.promote(frm);
				});
			}
		}
		if (frappe.boot.aki_customer_auto_numbering && frm.is_new() && frm.fields_dict.custom_customer_code) {
			frm.set_df_property("custom_customer_code", "read_only", 1);
			frm.set_df_property("customer_name", "description", __("The AC customer number is assigned on save."));
		}
		if (frm.doc.__onload?.aki_managed_customer_number && frm.fields_dict.custom_customer_code) {
			frm.set_df_property("custom_customer_code", "read_only", 1);
			frm.set_df_property("custom_customer_code", "description", __("Use Rename to change an AC customer number."));
		}
	},
});

function apply_customer_details_layout(frm) {
	$(frm.wrapper).addClass("customer-details-compact");
	if (!document.getElementById("customer-details-compact-style")) {
		$(`<style id="customer-details-compact-style">
			.customer-details-compact .customer-details-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 0 20px; }
			.customer-details-compact .customer-details-section .form-column { flex: 0 0 100%; max-width: 100%; }
			.customer-details-compact .layout-main .customer-details-grid > .frappe-control { width: 100%; min-width: 0; max-width: 100%; margin-bottom: 14px; }
			.customer-details-compact .customer-details-grid .control-input,
			.customer-details-compact .customer-details-grid .control-value { width: 100%; max-width: none; }
			.customer-details-compact .customer-details-grid > .customer-details-full { grid-column: 1 / -1; }
			.customer-details-compact .customer-details-full textarea { height: 64px; min-height: 64px; }
			.customer-details-compact .customer-description-tip { margin-left: 6px; color: var(--text-muted); cursor: help; font-weight: normal; }
			@media (max-width: 991px) { .customer-details-compact .customer-details-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
			@media (max-width: 575px) { .customer-details-compact .customer-details-grid { grid-template-columns: minmax(0, 1fr); } }
		</style>`).appendTo(document.head);
	}
	const arrange_section = (anchor, order) => {
		const section = frm.fields_dict[anchor]?.$wrapper.closest(".form-section");
		if (!section?.length) return;
		section.addClass("customer-details-section");
		const forms = section.find(".section-body > .form-column > form");
		const target = forms.first().addClass("customer-details-grid");
		const positions = new Map(order.map((name, index) => [name, index]));
		const position = (control) => positions.get(control.dataset.fieldname) ?? order.length;
		const controls = forms.children(".frappe-control").get();
		controls.sort((left, right) => position(left) - position(right));
		target.append(controls);
		forms.slice(1).parent().hide();
	};
	place_customer_payment_terms(frm);
	arrange_section("customer_name", [
		"customer_type", "customer_name", "custom_customer_code", "customer_group", "territory",
		"payment_terms", "custom_credit_days", "custom_responsible_sales_person", "custom_aki_delivery_print_format",
		"custom_excel_contact_name", "custom_excel_contact_phone",
		"customer_name_in_arabic", "custom_excel_address",
	]);
	arrange_section("default_currency", ["default_currency", "default_price_list", "default_bank_account"]);
	frm.fields_dict.custom_excel_address?.$wrapper.addClass("customer-details-full");
	frm.fields_dict.custom_excel_address?.$wrapper.find("textarea").css({ height: "64px", "min-height": "64px" });
	if (frm.fields_dict.customer_name_in_arabic) {
		frm.set_df_property("customer_name_in_arabic", "hidden", 1);
	}
	["custom_excel_contact_name", "custom_excel_contact_phone", "custom_excel_address"].forEach((name) => {
		const field = frm.fields_dict[name];
		if (!field?.df.description) return;
		field.$wrapper.find(".help-box").hide();
		const label = field.$wrapper.find(".control-label").first();
		if (!label.find(".customer-description-tip").length) {
			$("<span class='customer-description-tip' tabindex='0'>ⓘ</span>")
				.attr({ title: field.df.description, "aria-label": field.df.description }).appendTo(label);
		}
	});
}

function place_customer_payment_terms(frm) {
	const customer_name = frm.fields_dict.customer_name;
	const payment_terms = frm.fields_dict.payment_terms;
	const current_section = payment_terms?.section;
	if (!customer_name?.section || !current_section) return;

	let original = payment_terms.aki_original_location;
	const source_section = original?.section ?? current_section;
	const source_tab = original ? original.tab : payment_terms.tab;
	// Conditional sections and tabs need to keep control of their fields on every change.
	const keep_in_source = [source_section.df, source_tab?.df].some(
		(df) => df?.hidden || df?.hidden_due_to_dependency || df?.depends_on
	) || source_section.wrapper.hasClass("hide-control")
		|| (source_tab && !frm.get_perm(source_tab.df.permlevel || 0, "read"));
	const target_section = keep_in_source ? source_section : customer_name.section;
	if (current_section === target_section) return;

	const control = payment_terms.$wrapper[0];
	if (!original) {
		const anchor = document.createComment("Original location of the payment terms field");
		control.before(anchor);
		original = { section: source_section, tab: source_tab, anchor };
		payment_terms.aki_original_location = original;
	}

	current_section.fields_list = current_section.fields_list.filter((field) => field !== payment_terms);
	delete current_section.fields_dict.payment_terms;
	target_section.add_field(payment_terms);
	payment_terms.tab = keep_in_source ? source_tab : customer_name.tab;
	const anchor = keep_in_source ? original.anchor : customer_name.$wrapper[0];
	anchor.after(control);
}
