frappe.ui.form.on("Stock Entry", {
	setup(frm) {
		setup_stock_movement_queries(frm);
		$(frm.wrapper).on("grid-row-render.aki-manufacture", (_event, row) => {
			if (row.grid.df.fieldname === "items") render_manufacture_row(frm, row);
		});
	},
	onload(frm) {
		set_stock_movement_defaults(frm);
	},
	refresh(frm) {
		setup_stock_movement_queries(frm);
		set_stock_movement_defaults(frm);
		apply_stock_movement_layout(frm);
		refresh_manufacture_items(frm);
		set_stock_entry_number(frm);
		prefill_work_order_labor(frm);
	},
	purpose: refresh_manufacture_items,
	from_warehouse: refresh_manufacture_items,
	to_warehouse: refresh_manufacture_items,
	custom_stock_direction(frm) {
		if (is_work_order_return(frm.doc)) return;
		const reason = frm.doc.custom_stock_reason;
		if (reason && STOCK_ENTRY_REASONS[reason]?.direction !== frm.doc.custom_stock_direction) {
			frappe.model.set_value(frm.doctype, frm.docname, "custom_stock_reason", "");
		}
		set_stock_reason_options(frm);
	},
	async custom_stock_reason(frm) {
		if (is_work_order_return(frm.doc)) return;
		const reason = frm.doc.custom_stock_reason;
		if (reason === PURCHASE_RECEIPT_REASON) {
			open_purchase_receipt(frm);
			return;
		}
		const mapping = STOCK_ENTRY_REASONS[reason];
		if (mapping) {
			await frm.set_value({
				custom_stock_direction: mapping.direction,
				purpose: mapping.purpose,
				stock_entry_type: mapping.stock_entry_type,
			});
		}
		apply_stock_movement_layout(frm);
	},
	stock_entry_type(frm) {
		if (frm.is_new()) {
			frappe.after_ajax(() => apply_stock_movement_layout(frm));
		}
	},
});

const PURCHASE_RECEIPT_REASON = "采购入库";
const OTHER_RECEIPT_REASON = "Other Receipt";
const STOCK_ENTRY_REASONS = {
	"生产领料": { direction: "出库", stock_entry_type: "组装领料", purpose: "Material Transfer for Manufacture" },
	"生产补料": { direction: "出库", stock_entry_type: "生产补料", purpose: "Material Transfer for Manufacture" },
	"外发领料": { direction: "出库", stock_entry_type: "外发领料", purpose: "Send to Subcontractor" },
	"产线借用": { direction: "出库", stock_entry_type: "产线借用", purpose: "Material Issue" },
	"其它领用": { direction: "出库", stock_entry_type: "其它领用", purpose: "Material Issue" },
	"生产退料": { direction: "入库", stock_entry_type: "组装退料", purpose: "Material Receipt" },
	"生产入库": { direction: "入库", stock_entry_type: "生产制造", purpose: "Manufacture" },
	[OTHER_RECEIPT_REASON]: { direction: "入库", stock_entry_type: OTHER_RECEIPT_REASON, purpose: "Material Receipt" },
};

const STOCK_HISTORY_FIELDS = [
	"custom_excel_receipt_type",
	"custom_excel_delivery_note",
	"custom_excel_supplier_name",
	"custom_excel_lens_receipt_no",
	"custom_excel_reconciliation_date",
	"custom_excel_operator",
	"custom_excel_source_row",
	"custom_excel_outbound_no",
	"custom_excel_issue_category",
	"custom_excel_model",
	"custom_excel_explanation",
	"custom_excel_expected_qty",
];

function setup_stock_movement_queries(frm) {
	set_stock_reason_options(frm);
}

function set_stock_reason_options(frm) {
	const direction = frm.doc.custom_stock_direction;
	const options = Object.entries(STOCK_ENTRY_REASONS)
		.filter(([, details]) => !direction || details.direction === direction)
		.map(([reason]) => reason);
	if (!direction || direction === "入库") options.push(PURCHASE_RECEIPT_REASON);
	frm.set_df_property("custom_stock_reason", "options", `\n${options.join("\n")}`);
	frm.refresh_field("custom_stock_reason");
}

function set_stock_movement_defaults(frm) {
	if (is_work_order_return(frm.doc)) {
		if (frm.is_new()) {
			frm.doc.custom_aki_movement_direction = "Stock Inbound";
			frm.doc.custom_aki_movement_reason = "Production Material Return";
		}
		return;
	}
	if (!frm.is_new() || frm.doc.custom_stock_direction || frm.doc.custom_stock_reason) return;
	const reason = Object.entries(STOCK_ENTRY_REASONS).find(
		([, details]) => details.stock_entry_type === frm.doc.stock_entry_type,
	);
	if (!reason) return;
	frappe.model.set_value(frm.doctype, frm.docname, "custom_stock_direction", reason[1].direction);
	frappe.model.set_value(frm.doctype, frm.docname, "custom_stock_reason", reason[0]);
}

function is_work_order_return(doc) {
	if (Number(doc.is_return) !== 1) return false;
	const nativeTransfer = "Material Transfer for Manufacture";
	const purpose = doc.purpose || Object.values(STOCK_ENTRY_REASONS).find(
		(rule) => rule.stock_entry_type === doc.stock_entry_type,
	)?.purpose || doc.stock_entry_type;
	return purpose === nativeTransfer || Boolean(doc.work_order && doc.stock_entry_type === "组装退料");
}

function apply_stock_movement_layout(frm) {
	const isQualityRelease = frm.doc.purpose === "Material Transfer" && frm.doc.custom_quality_inspection
		&& frm.doc.items?.some((row) => row.custom_aki_release_kind);
	const workOrderReturn = is_work_order_return(frm.doc);
	const automatic = isQualityRelease || workOrderReturn;
	const isNewManualEntry = frm.is_new() && !frm.doc.custom_excel_source_row && !automatic;
	const requiresWorkOrder = workOrderReturn || ["生产领料", "生产补料", "生产退料", "生产入库"].includes(
		frm.doc.custom_stock_reason,
	);
	frm.set_df_property("custom_stock_direction", "reqd", isNewManualEntry ? 1 : 0);
	frm.set_df_property("custom_stock_reason", "reqd", isNewManualEntry ? 1 : 0);
	const savedAutomatic = frm.doc.docstatus > 0 && !frm.doc.custom_stock_direction && !frm.doc.custom_stock_reason;
	frm.toggle_display(["custom_stock_direction", "custom_stock_reason"], !automatic && !savedAutomatic);
	frm.set_df_property("work_order", "reqd", requiresWorkOrder ? 1 : 0);
	frm.toggle_display("work_order", requiresWorkOrder || Boolean(frm.doc.work_order));
	const remarks = frm.fields_dict.remarks;
	if (remarks) {
		remarks.stock_entry_defaults ??= { label: remarks.df.label, reqd: remarks.df.reqd };
		const otherReceipt = frm.doc.custom_stock_reason === OTHER_RECEIPT_REASON;
		frm.set_df_property("remarks", "label", otherReceipt ? "Receipt Source" : remarks.stock_entry_defaults.label);
		frm.set_df_property("remarks", "reqd", otherReceipt ? 1 : remarks.stock_entry_defaults.reqd);
	}
	STOCK_HISTORY_FIELDS.forEach((fieldname) => {
		frm.toggle_display(fieldname, !isNewManualEntry && Boolean(frm.doc[fieldname]));
	});
	frm.toggle_display("custom_stock_history_section", !isNewManualEntry && STOCK_HISTORY_FIELDS.some((fieldname) => Boolean(frm.doc[fieldname])));
	frm.toggle_display("stock_entry_type", !isNewManualEntry);
	frm.toggle_display("naming_series", !isNewManualEntry);
	frm.set_df_property("stock_entry_type", "read_only", isNewManualEntry || automatic ? 1 : 0);
	arrange_stock_entry_header(frm);
	arrange_stock_entry_sales_source(frm);
}

function arrange_stock_entry_sales_source(frm) {
	const order = frm.fields_dict.custom_sales_order;
	const row = frm.fields_dict.custom_sales_order_item;
	if (!order?.section?.body || !row?.$wrapper) return;
	const section = order.section;
	section.wrapper.addClass("akv-stock-entry-source-section");
	let grid = section.body.children(".akv-stock-entry-source-grid");
	if (!grid.length) grid = $('<div class="akv-stock-entry-source-grid"></div>').prependTo(section.body);
	order.$wrapper.appendTo(grid);
	row.$wrapper.appendTo(grid);
	section.body.children(".form-column, .row").each(function () {
		$(this).toggleClass("akv-stock-entry-empty-layout", !$(this).find(".frappe-control:visible").length);
	});
}

function arrange_stock_entry_header(frm) {
	frm.$wrapper?.addClass("akv-stock-entry-form");
	$(frm.page?.wrapper).addClass("akv-stock-entry-page");
	const section = frm.layout.sections?.find(item => item.df?.fieldname === "custom_stock_movement_section");
	if (!section?.body?.length) return;
	section.wrapper.addClass("akv-stock-entry-header-section");

	let layout = section.body.children(".akv-stock-entry-header-layout");
	if (!layout.length) {
		layout = $('<div class="akv-stock-entry-header-layout"></div>').prependTo(section.body);
		$('<div class="akv-stock-entry-header-grid"></div>').appendTo(layout);
		$('<div class="akv-stock-entry-option-title"></div>').text(__("业务选项")).appendTo(layout);
		$('<div class="akv-stock-entry-check-grid"></div>').appendTo(layout);
	}

	const grid = layout.children(".akv-stock-entry-header-grid");
	const checks = layout.children(".akv-stock-entry-check-grid");
	for (const fieldname of [
		"company", "work_order", "stock_entry_type",
		"custom_stock_direction", "custom_stock_reason", "custom_aki_movement_direction",
		"custom_aki_movement_reason", "custom_stock_entry_number",
		"posting_date", "posting_time",
	]) {
		const wrapper = frm.fields_dict[fieldname]?.$wrapper;
		if (wrapper?.length) wrapper.detach().addClass("akv-stock-entry-header-field").appendTo(grid);
	}
	place_other_receipt_source(frm, grid, section);
	let timezone = grid.children(".akv-stock-entry-timezone");
	if (!timezone.length) {
		timezone = $('<div class="akv-stock-entry-header-field akv-stock-entry-timezone"><label class="control-label"></label><div class="control-value like-disabled-input"></div></div>').appendTo(grid);
	}
	timezone.find(".control-label").text(__("时区"));
	timezone.find(".control-value").text(frappe.sys_defaults?.time_zone || frappe.boot?.sysdefaults?.time_zone || "Asia/Kolkata");
	for (const fieldname of ["inspection_required"]) {
		const wrapper = frm.fields_dict[fieldname]?.$wrapper;
		if (wrapper?.length) wrapper.detach().addClass("akv-stock-entry-header-check").appendTo(checks);
	}
	layout.find(".akv-stock-entry-option-title").toggle(checks.find(".frappe-control:visible").length > 0);
	checks.toggle(checks.find(".frappe-control:visible").length > 0);

	for (const candidate of [
		frm.fields_dict.company?.$wrapper?.closest(".form-section"),
		section.wrapper,
		frm.fields_dict.work_order?.$wrapper?.closest(".form-section"),
	]) {
		candidate?.find(".section-body > .row, .section-body > .form-column").each(function () {
			$(this).toggleClass("akv-stock-entry-empty-layout", !$(this).find(".frappe-control:visible").length);
		});
	}
}

function place_other_receipt_source(frm, grid, section) {
	const remarks = frm.fields_dict.remarks;
	if (!remarks?.$wrapper?.length) return;
	const fields = frm.layout.fields_list;
	const position = remarks.stock_entry_position;
	if (frm.doc.custom_stock_reason === OTHER_RECEIPT_REASON && !position) {
		const anchor = document.createComment("Stock Entry remarks");
		const index = fields.indexOf(remarks);
		remarks.stock_entry_position = { anchor, index, section: remarks.section, tab: remarks.tab };
		remarks.$wrapper.before(anchor).insertAfter(grid);
		remarks.section = section;
		remarks.tab = frm.fields_dict.custom_stock_reason.tab;
		fields.splice(index, 1);
		const after = Math.max(fields.indexOf(frm.fields_dict.posting_time), fields.indexOf(frm.fields_dict.custom_stock_reason));
		fields.splice(after + 1, 0, remarks);
	} else if (frm.doc.custom_stock_reason !== OTHER_RECEIPT_REASON && position) {
		position.anchor.replaceWith(remarks.$wrapper[0]);
		remarks.section = position.section;
		remarks.tab = position.tab;
		fields.splice(fields.indexOf(remarks), 1);
		fields.splice(position.index, 0, remarks);
		delete remarks.stock_entry_position;
	}
}

function refresh_manufacture_items(frm) {
	const grid = frm.fields_dict.items?.grid;
	if (!grid?.wrapper) return;
	const manufacture = frm.doc.purpose === "Manufacture";
	if (manufacture && frm.is_new()) {
		const items = frm.doc.items || [];
		const sorted = items.filter(row => row.is_finished_item).concat(items.filter(row => !row.is_finished_item));
		if (sorted.some((row, index) => row !== items[index])) {
			frm.doc.items = sorted;
			sorted.forEach((row, index) => { row.idx = index + 1; });
			frm.refresh_field("items");
		}
	}
	let caption = grid.wrapper.children(".aki-stock-caption");
	if (manufacture) {
		if (!caption.length) caption = $('<span class="aki-stock-caption"></span>').insertAfter(grid.wrapper.children(".control-label"));
		const labels = [__("Expected stock movement"), __("Posted stock movement"), __("Cancelled movement (net stock change is zero)")];
		caption.text(labels[frm.doc.docstatus || 0]);
	} else {
		caption.remove();
	}
	grid.grid_rows?.forEach(row => render_manufacture_row(frm, row));
}

function manufacture_movement(row, doc) {
	const output = row.is_finished_item || row.type || row.is_legacy_scrap_item;
	// StockEntry.validate_warehouse inherits the headers only when both row warehouses are empty.
	const useDefaults = !row.s_warehouse && !row.t_warehouse;
	const source = useDefaults ? doc.from_warehouse : row.s_warehouse;
	const target = useDefaults ? doc.to_warehouse : row.t_warehouse;
	if (output && !target) return __("Select a target warehouse");
	if (!output && !source) return __("Select a source warehouse");
	const factor = flt(row.conversion_factor) || (row.uom === row.stock_uom ? 1 : 0);
	if (!row.stock_uom || (!doc.docstatus && !factor)) return __("Waiting for stock unit");
	const qty = doc.docstatus ? flt(row.transfer_qty) : flt(row.qty) * factor;
	const digits = precision("transfer_qty", row);
	const number = format_number(Math.abs(qty), null, Number.isInteger(qty) ? 0 : digits);
	const unit = __(row.stock_uom);
	const incoming = (qty < 0 ? "−" : "+") + number;
	const outgoing = (qty < 0 ? "+" : "−") + number;
	if (!output) return __("Material consumption {0} {1}", [outgoing, unit]);
	if (row.is_finished_item) return __("Finished goods receipt {0} {1}", [incoming, unit]);
	if (row.is_legacy_scrap_item || row.type === "Scrap") return __("Scrap receipt {0} {1}", [incoming, unit]);
	if (row.type === "By-Product") return __("By-product receipt {0} {1}", [incoming, unit]);
	if (row.type === "Co-Product") return __("Co-product receipt {0} {1}", [incoming, unit]);
	if (row.type === "Additional Finished Good") return __("Additional finished goods receipt {0} {1}", [incoming, unit]);
	return __("Stock receipt {0} {1}", [incoming, unit]);
}

function render_manufacture_row(frm, row) {
	const cell = row.columns.item_code || row.columns.item_name || row.columns.qty || row.columns_list[0];
	if (!cell) return;
	let note = cell.children(".aki-stock-movement");
	if (frm.doc.purpose !== "Manufacture" || !row.doc.item_code) {
		note.remove();
		return;
	}
	if (!note.length) note = $('<span class="aki-stock-movement"></span>').appendTo(cell);
	note.text(manufacture_movement(row.doc, frm.doc));
}

function update_manufacture_row(frm, cdt, cdn) {
	const row = frm.fields_dict.items?.grid?.grid_rows_by_docname?.[cdn];
	if (row && frm.doc.purpose === "Manufacture") render_manufacture_row(frm, row);
}

frappe.ui.form.on("Stock Entry Detail", {
	item_code: update_manufacture_row,
	qty: update_manufacture_row,
	uom: update_manufacture_row,
	stock_uom: update_manufacture_row,
	conversion_factor: update_manufacture_row,
	transfer_qty: update_manufacture_row,
	s_warehouse: update_manufacture_row,
	t_warehouse: update_manufacture_row,
	is_finished_item: update_manufacture_row,
	is_legacy_scrap_item: update_manufacture_row,
	type: update_manufacture_row,
});

function set_stock_entry_number(frm) {
	const field = frm.get_field("custom_stock_entry_number");
	if (!field) return;
	const value = frm.is_new() ? __("保存后系统自动生成") : frappe.utils.escape_html(frm.doc.name);
	field.$wrapper.html(`
		<div class="form-group">
			<label class="control-label">${__("单号")}</label>
			<div class="form-control" style="background: var(--control-bg); color: var(--text-muted);">${value}</div>
		</div>
	`);
}

function open_purchase_receipt(frm) {
	frappe.model.set_value(frm.doctype, frm.docname, "custom_stock_reason", "");
	frappe.confirm(
		__("采购入库需使用采购收货单，以保留供应商、采购订单与应付关联。现在新建采购收货单？"),
		() => frappe.new_doc("Purchase Receipt", { company: frm.doc.company }),
		() => {},
	);
}

function prefill_work_order_labor(frm) {
	if (frm.doc.purpose !== "Manufacture" || !frm.doc.work_order) return;
	if ((frm.doc.additional_costs || []).some((row) => (row.description || "").includes("[人工成本]"))) return;
	frappe.call({
		method: "client_akivision.utils.stock_entry_labor.get_work_order_labor_cost",
		args: { work_order: frm.doc.work_order, company: frm.doc.company },
	}).then((r) => {
		if (!r.message || (frm.doc.additional_costs || []).some((row) => (row.description || "").includes("[人工成本]"))) return;
		frm.add_child("additional_costs", r.message);
		frm.refresh_field("additional_costs");
		frm.dirty();
	});
}
