(() => {
const AKI_PO_PRICING_DELAY = 250;

const entryAllowed = frm => {
	const access = frappe.boot?.aki_amount_protection;
	return !access?.enabled || access.purchase_entry?.[frm.doctype]?.includes(frm.doc.company)
		|| access.grants?.[frm.doc.company]?.includes("purchase");
};
const editable = frm => !frm.doc.docstatus && frm.perm?.[0]?.write && entryAllowed(frm)
	&& frappe.meta.has_field("Purchase Order Item", "custom_aki_manual_price");
const manual = row => Number(row.custom_aki_manual_price) === 1;

function invalidate(frm) {
	clearTimeout(frm.__aki_aggregate_pricing_timer);
	frm.__aki_aggregate_pricing_request_id = (frm.__aki_aggregate_pricing_request_id || 0) + 1;
}

function clear_choice(row) {
	row.custom_aki_manual_price = 0;
	row.custom_aki_agreed_rate = 0;
	delete row.__aki_price_context;
}

// ERPNext can clear pricing_rules before the debounced preview runs while
// leaving the old rate in place. Keep the rule reference only for this edit.
function remember_rules(frm) {
	for (const row of frm.doc.items || []) {
		if (!manual(row) && row.pricing_rules) row.__aki_previous_rules = row.pricing_rules;
	}
}

function reset_context(frm, cdt, cdn) {
	if (frm.doc.docstatus) return;
	for (const row of frm.doc.items || []) {
		if ((cdn && row.name !== cdn) || !manual(row)) continue;
		if (flt(row.rate) === flt(row.custom_aki_agreed_rate)) {
			row.rate = row.price_list_rate = 0;
		}
		clear_choice(row);
	}
	schedule_aggregate_pricing(frm);
}

function keep_price(frm, cdt, cdn) {
	const row = locals[cdt][cdn];
	if (!manual(row) || frm.doc.docstatus || !entryAllowed(frm)) return;
	row.discount_percentage = row.discount_amount = row.margin_rate_or_amount = 0;
	row.pricing_rules = row.margin_type = "";
	row.price_list_rate = row.rate = row.custom_aki_agreed_rate;
	frm.cscript?.calculate_taxes_and_totals?.();
}

function render_manual_lines(frm) {
	const wrapper = frm.fields_dict.items?.$wrapper;
	if (!wrapper) return;
	const rows = (frm.doc.items || []).filter(manual).map(r => r.idx);
	let label = wrapper.find(".aki-po-manual-lines");
	if (!label.length) {
		wrapper.append('<div class="aki-po-manual-lines text-muted small" aria-live="polite"></div>');
		label = wrapper.find(".aki-po-manual-lines");
	}
	label.text(rows.length ? __("Negotiated lines: {0}", [rows.join(", ")]) : "");
}

function bind_price_input(frm) {
	const wrapper = frm.fields_dict.items?.$wrapper?.[0];
	if (!wrapper || wrapper.__akiPriceInput) return;
	wrapper.__akiPriceInput = true;
	// Native set_value also fires 'rate'. Only input in the grid or expanded
	// row editor is a negotiation; automatic callbacks must not mark it as one.
	const handle = event => {
		const input = event.target;
		if (!input.matches("input") || !input.closest('[data-fieldname="rate"]') || !editable(frm)) return;
		const name = input.closest(".grid-row[data-name]")?.dataset.name;
		const row = frm.doc.items.find(item => item.name === name);
		if (!row || row.is_free_item) return;
		invalidate(frm);
		if (event.type === "input") return;
		const gridRow = frm.fields_dict.items.grid.grid_rows_by_docname?.[name];
		const control = gridRow?.grid_form?.fields_dict?.rate || gridRow?.on_grid_fields_dict?.rate;
		const rate = control?.parse ? control.parse(input.value) : flt(input.value);
		if (rate == null || !Number.isFinite(rate)) return;
		delete row.__aki_previous_rules;
		row.custom_aki_manual_price = 1;
		row.custom_aki_agreed_rate = rate;
		row.__aki_price_context = [frm.doc.company, frm.doc.supplier, frm.doc.currency, row.item_code, row.uom];
		render_manual_lines(frm);
		frm.dirty();
		schedule_aggregate_pricing(frm);
	};
	wrapper.addEventListener("input", handle, true);
	wrapper.addEventListener("change", handle, true);
}

frappe.ui.form.on("Purchase Order", {
	refresh(frm) {
		invalidate(frm);
		attach_aggregate_price_note(frm);
		hide_actual_arrival_section(frm);
		bind_price_input(frm);
		remember_rules(frm);
		render_manual_lines(frm);
		if (editable(frm) && !frm.doc.ignore_pricing_rule) {
			frm.add_custom_button(__("Restore Automatic Pricing"), () => {
				const rows = frm.fields_dict.items.grid.get_selected_children().filter(manual);
				if (!rows.length) return frappe.msgprint(__("Select the negotiated lines to reprice."));
				return preview_aggregate_pricing(frm, new Set(rows.map(row => row.name)));
			});
		}
	},
	supplier: frm => reset_context(frm),
	company: frm => reset_context(frm),
	currency: frm => reset_context(frm),
	buying_price_list: schedule_aggregate_pricing,
	transaction_date: schedule_aggregate_pricing,
	before_save: invalidate,
});

frappe.ui.form.on("Purchase Order Item", {
	items_add: schedule_aggregate_pricing,
	items_remove: schedule_aggregate_pricing,
	item_code: reset_context,
	uom: reset_context,
	rate: keep_price,
	qty: schedule_aggregate_pricing,
	conversion_factor: schedule_aggregate_pricing,
	warehouse: schedule_aggregate_pricing,
});

function schedule_aggregate_pricing(frm) {
	if (!frm || frm.__aki_aggregate_pricing_applying) return;
	remember_rules(frm);
	render_manual_lines(frm);
	invalidate(frm);
	if (frm.doc.docstatus || frm.doc.ignore_pricing_rule || !entryAllowed(frm)) return;
	frm.__aki_aggregate_pricing_timer = setTimeout(() => preview_aggregate_pricing(frm), AKI_PO_PRICING_DELAY);
}

async function preview_aggregate_pricing(frm, restore = new Set()) {
	const doc = frm.doc;
	if (doc.docstatus || !doc.company || !doc.supplier || !entryAllowed(frm) || doc.ignore_pricing_rule) return;
	if (!doc.items?.some(row => row.item_code && (!manual(row) || restore.has(row.name)))) return;
	invalidate(frm);
	const requestId = frm.__aki_aggregate_pricing_request_id;
	const order = {...doc, items: doc.items.map(row => restore.has(row.name)
		? {...row, custom_aki_manual_price: 0, custom_aki_agreed_rate: 0} : row)};
	const response = await frappe.call({
		method: "client_akivision.utils.purchase_order_pricing.preview_aggregate_item_pricing",
		args: { purchase_order: order },
	});
	if (doc !== frm.doc || requestId !== frm.__aki_aggregate_pricing_request_id || !response.message) return;
	apply_aggregate_pricing(frm, response.message, restore);
}

function apply_aggregate_pricing(frm, result, restore) {
	const before = new Map(frm.doc.items.map(row => [row.name, flt(row.rate)]));
	const applied = [];
	frm.__aki_aggregate_pricing_applying = true;
	try {
		for (const update of result.row_updates || []) {
			const row = frm.doc.items.find(item => item.name === update.name);
			if (!row || row.item_code !== update.item_code || (manual(row) && !restore.has(row.name))) continue;
			if (restore.size && !restore.has(row.name)) continue;
			if (result.unmatched_rows?.includes(row.name)) {
				if (restore.has(row.name)) continue;
				row.margin_type = "";
				row.margin_rate_or_amount = 0;
			}
			if (restore.has(row.name)) clear_choice(row);
			for (const field of ["price_list_rate", "discount_percentage", "discount_amount", "rate", "pricing_rules"]) {
				row[field] = update[field];
			}
			row.__aki_previous_rules = update.pricing_rules || "";
			applied.push({...update, uom: row.uom, stock_uom: row.stock_uom});
		}
		if (applied.length) {
			frm.dirty();
			frm.cscript?.calculate_taxes_and_totals?.();
			frm.refresh_field("items");
		}
	} finally {
		frm.__aki_aggregate_pricing_applying = false;
	}
	if (frm.doc.items.some(row => restore.has(row.name) && manual(row))) {
		frappe.msgprint(__("No matching automatic price for some lines. Their negotiated prices were kept."));
	}
	render_manual_lines(frm);
	render_aggregate_price_note(frm, {...result, row_updates: applied}, before);
}

function attach_aggregate_price_note(frm) {
	const wrapper = frm.fields_dict.items?.$wrapper;
	if (!wrapper || wrapper.find(".aki-po-aggregate-price-note").length) return;
	wrapper.append('<div class="aki-po-aggregate-price-note" aria-live="polite"></div>');
}

function render_aggregate_price_note(frm, result, before) {
	attach_aggregate_price_note(frm);
	const changes = new Set();
	for (const update of result.row_updates || []) {
		const oldRate = before.get(update.name);
		const newRate = flt(update.rate);
		if (oldRate === undefined || oldRate === newRate) continue;
		// Rows in different warehouses may share a price, but pieces and boxes do not.
		const item = frappe.utils.escape_html(update.item_code);
		const stockUnit = frappe.utils.escape_html(update.stock_uom || "");
		const unit = update.uom ? "/" + frappe.utils.escape_html(update.uom) : "";
		const qty = format_number(update.total_stock_qty);
		changes.add(
			`<li><strong>${item}</strong>：${__("合计数量")} ${qty} ${stockUnit}，` +
			`${__("单价")} ${format_currency(oldRate, frm.doc.currency)}${unit} → ${format_currency(newRate, frm.doc.currency)}${unit}</li>`
		);
	}
	const lines = [...changes];
	const warnings = (result.warnings || []).map((warning) => `<li>${frappe.utils.escape_html(warning)}</li>`);
	const note = frm.fields_dict.items?.$wrapper?.find(".aki-po-aggregate-price-note");
	if (!note) return;
	if (!lines.length && !warnings.length) {
		note.empty().hide();
		return;
	}
	note.html(`<div class="aki-po-note-title">${__("阶梯报价调整")}</div><ul>${lines.concat(warnings).join("")}</ul>`).show();
}

function hide_actual_arrival_section(frm) {
	frm.toggle_display?.("custom_delivery_plans", false);
	frm.fields_dict.custom_delivery_plans?.$wrapper?.hide?.();
	frm.fields_dict.items?.$wrapper?.find(".aki-po-arrivals").remove();
}
})();
