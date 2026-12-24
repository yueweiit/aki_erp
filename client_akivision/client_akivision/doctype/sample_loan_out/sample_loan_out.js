registerSampleWarehouses("Sample Loan Out");

frappe.ui.form.on("Sample Loan Out", {
    refresh(frm) {
        if (!frm.perm[0]?.write) return;
        if (frm.doc.docstatus === 1 && ["Loaned", "Partially Returned"].includes(frm.doc.status) &&
            frappe.model.can_create("Sample Loan Out Return")) {
            frm.add_custom_button(__("Receive Lent Samples"), () => frappe.new_doc("Sample Loan Out Return", {sample_loan_out: frm.doc.name, company: frm.doc.company}));
        }

        if (frm.doc.docstatus === 1 && ["Loaned", "Partially Returned"].includes(frm.doc.status) &&
            !frappe.boot?.aki_amount_protection?.enabled && frappe.model.can_create("Sales Order") &&
            (frm.doc.items || []).some(row => row.serial_no && !row.loan_in_item && !row.returned && !row.disposition && !row.supplier)) {
            frm.add_custom_button(__("Convert to Sales"), () => {
                convert_to_sales(frm);
            }, __("Actions"));
        }
    },

});

frappe.ui.form.on("Sample Loan Out Item", {
    party_type(frm, cdt, cdn) {
        const row = locals[cdt][cdn];
        frappe.model.set_value(cdt, cdn, row.party_type === "Supplier" ? "customer" : "supplier", "");
    },
    customer(frm, cdt, cdn) {
        const row = locals[cdt][cdn];
        if (!row.customer) {
            return;
        }
        frappe.db.get_value("Customer", row.customer, ["customer_primary_contact", "mobile_no"]).then((r) => {
            if (!r.message) {
                return;
            }

            frappe.model.set_value(cdt, cdn, "phone", r.message.mobile_no || "");
            if (!r.message.customer_primary_contact) {
                frappe.model.set_value(cdt, cdn, "contact_person", "");
                return;
            }

            frappe.db
                .get_value("Contact", r.message.customer_primary_contact, ["full_name", "mobile_no", "phone"])
                .then((contact) => {
                    if (!contact.message) {
                        return;
                    }
                    frappe.model.set_value(
                        cdt,
                        cdn,
                        "contact_person",
                        contact.message.full_name || r.message.customer_primary_contact
                    );
                    if (!r.message.mobile_no) {
                        frappe.model.set_value(
                            cdt,
                            cdn,
                            "phone",
                            contact.message.mobile_no || contact.message.phone || ""
                        );
                    }
                });
        });
    },

    loan_in_item(frm, cdt, cdn) {
        return fillSampleRow(frm, cdt, cdn, "Sample Loan In Item", "loan_in_item");
    },
    async serial_no(frm, cdt, cdn) {
        const row = locals[cdt][cdn];
        const serial = row.serial_no;
        if (!serial) return;
        const {message: details} = await frappe.db.get_value("Serial No", serial, ["item_code", "batch_no"]);
        if (row.serial_no === serial && details) {
            await frappe.model.set_value(cdt, cdn, {item_code: details.item_code, batch_no: details.batch_no, qty: 1});
        }
    },
});

async function convert_to_sales(frm) {
    const unreturned = frm.doc.items.filter((row) => row.serial_no && !row.loan_in_item && !row.returned && !row.disposition && !row.supplier);
    if (!unreturned.length) {
        frappe.msgprint(__("All serial numbers are already returned or sold."));
        return;
    }

    const customers = [...new Set(unreturned.map(row => row.customer))];
    const automatic = await frappe.db.get_value("Company", frm.doc.company, "custom_aki_auto_delivery");
    const requiresOrder = Number(automatic.message?.custom_aki_auto_delivery) === 1;
    const orderFields = customers.map((customer, index) => ({
        fieldname: "po_no_" + index,
        label: __("Customer Purchase Order for {0}", [frappe.utils.escape_html(customer)]),
        fieldtype: "Data",
        depends_on: values => unreturned.some(row => row.customer === customer && values.serial_nos?.includes(row.serial_no)),
        mandatory_depends_on: values => requiresOrder && unreturned.some(row => row.customer === customer && values.serial_nos?.includes(row.serial_no)),
    }));
    const dialog = new frappe.ui.Dialog({
        title: __("Convert to Sales"),
        fields: [
            {
                fieldname: "serial_nos",
                label: __("Serial Numbers"),
                fieldtype: "MultiSelectList",
                reqd: 1,
                onchange: () => dialog.refresh_dependency(),
                get_data: () => {
                    return unreturned.map((row) => ({
                        value: row.serial_no,
                        label: frappe.utils.escape_html(row.serial_no),
                        description: [row.item_code, row.internal_model, row.external_model].filter(Boolean).map(frappe.utils.escape_html).join(" | "),
                    }));
                },
            },
            ...orderFields,
        ],
        primary_action_label: __("Create Sales Order"),
        primary_action(values) {
            if (!values.serial_nos || !values.serial_nos.length) {
                frappe.msgprint(__("Please select at least one Serial No."));
                return;
            }

            frappe.call({
                method: "convert_to_sales",
                doc: frm.doc,
                args: {
                    serial_nos: values.serial_nos,
                    customer_orders: Object.fromEntries(customers.map((customer, index) => [customer, (values["po_no_" + index] || "").trim()])),
                },
                freeze: true,
                callback(r) {
                    dialog.hide();
                    if (r.message) {
                        const sales_orders = Array.isArray(r.message) ? r.message : [r.message];
                        frappe.show_alert(__("Sales Orders created: {0}", [sales_orders.join(", ")]));
                    }
                    frm.reload_doc();
                },
            });
        },
    });

    dialog.show();
}
