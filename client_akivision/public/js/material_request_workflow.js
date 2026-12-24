frappe.provide("client_akivision.material_issue");
(() => {
if (client_akivision.material_issue.loaded) return;
client_akivision.material_issue.loaded = true;
const INJECTION_MOLDING_PURPOSE = "Injection Molding Issuance";
const INJECTION_MOLDING_WEIGHT_FIELDS = ["custom_new_material_weight", "custom_recycled_material_weight"];
const CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES = ["Material Issue", "Material Transfer for Manufacture", INJECTION_MOLDING_PURPOSE];
const SUBMIT_AND_ISSUE_MATERIAL_REQUEST_TYPES = ["Material Issue", INJECTION_MOLDING_PURPOSE];
const DETAIL_BUTTON = "custom_material_request_item_detail_button";
const stale_sources = new WeakSet();
const manual_links = new WeakMap();
const detail_indexes = new WeakMap();
frappe.ui.form.on("Material Request", {
 setup(frm) {
	set_item_detail_queries(frm);
	$(frm.wrapper).on("grid-row-render.aki-request-details", (_event, row) => {
		if (row.grid === frm.fields_dict.items?.grid) render_request_detail_button(frm, row);
	});
 },
 refresh(frm) { refresh_local_material_request_ui(frm); },
 onload_post_render(frm) { refresh_local_material_request_ui(frm); },
 company(frm) { refresh_local_material_request_ui(frm); },
 custom_production_shortage_request(frm) { update_request_detail_layout(frm); },
 material_request_type(frm) {
	frm._aki_open_manual_details = null;
	refresh_local_material_request_ui(frm);
 },
 on_submit(frm) { if (!frm._aki_submit_and_issue) show_issue_stock_entry_prompt(frm); }
});
frappe.ui.form.on("Material Request Item", {
 items_add(frm) {
	sync_manual_indexes(frm);
	toggle_injection_molding_weight_fields(frm);
 },
 items_remove: items_reordered,
 items_move: items_reordered,
 item_code: update_request_detail_layout,
 warehouse: update_request_detail_layout,
 sales_order_item: update_request_detail_layout,
 form_render(frm, cdt, cdn) {
	render_request_detail_button(frm, frm.fields_dict.items.grid.grid_rows_by_docname[cdn]);
 },
 custom_material_request_item_detail_button: show_material_request_item_details
});
frappe.ui.form.on("AKI Material Request Item Detail", {
	material_request_item_idx: set_item_detail_from_item_row,
	material_request_item: update_request_detail_layout,
	item_code: update_request_detail_layout,
	custom_item_details_remove: update_request_detail_layout,
});
frappe.ui.form.on("Material Request Source Detail", {
	source_doctype: invalidate_request_source,
	source_name: invalidate_request_source,
	source_row: invalidate_request_source,
	work_order: invalidate_request_source,
	item_code: invalidate_request_source,
	warehouse: update_request_detail_layout,
	custom_shortage_source_allocations_remove: update_request_detail_layout,
});
function refresh_local_material_request_ui(frm) {
 toggle_injection_molding_weight_fields(frm);
 apply_injection_molding_material_issue_warehouse_labels(frm);
 add_custom_issue_stock_entry_button(frm);
}
function set_item_detail_queries(frm) {
	frm.set_query("item_code", "custom_item_details", function(doc) {
		const item_codes = (doc.items || [])
			.map(function(row) {
				return row.item_code;
			})
			.filter(Boolean);

		return {
			filters: {
				name: ["in", item_codes.length ? item_codes : [""]]
			}
		};
	});
}


function set_item_detail_from_item_row(frm, cdt, cdn) {
	const detail = locals[cdt][cdn];
	manual_links.delete(detail);
	const item_row = (frm.doc.items || []).find(function(row) {
		return cint(row.idx) === cint(detail.material_request_item_idx);
	});

	if (!item_row) {
		frappe.model.set_value(cdt, cdn, "material_request_item", "");
		return;
	}

	manual_links.set(detail, item_row.name);
	frappe.model.set_value(cdt, cdn, {
		item_code: item_row.item_code,
		item_name: item_row.item_name,
		uom: item_row.uom || item_row.stock_uom,
		material_request_item: item_row.name
	});
}

function sync_manual_indexes(frm) {
	if (frm.doc.material_request_type !== "Purchase" || !frm.doc.custom_item_details?.length) return;
	const items = new Map(frm.doc.items.map(row => [row.name, row]));
	let changed = false;
	for (const detail of frm.doc.custom_item_details) {
		const id = manual_links.get(detail) || detail.material_request_item;
		if (!id) continue;
		const index = items.get(id)?.idx || null;
		if (index !== detail.material_request_item_idx || detail.material_request_item !== id) {
			detail.material_request_item = id;
			detail.material_request_item_idx = index;
			changed = true;
		}
	}
	if (changed) frm.refresh_field("custom_item_details");
}

function items_reordered(frm) {
	sync_manual_indexes(frm);
	update_request_detail_layout(frm);
}

function source_groups(doc) {
	const groups = Object.entries(doc.__onload?.aki_material_sources || {});
	const unmatched = doc.__onload?.aki_unmatched_material_sources;
	if (unmatched?.length) groups.push([null, unmatched]);
	return groups;
}

function invalidate_request_source(frm, cdt, cdn) {
	// Cached payloads without a source snapshot remain hidden after any edit.
	for (const [, sources] of source_groups(frm.doc)) {
		for (const source of sources) {
			if (source.allocation === cdn && !source.allocation_context) stale_sources.add(source);
		}
	}
	update_request_detail_layout(frm);
}

// Keep the matching order in sync with material_request_sources._match_rows.
function match_allocation(rows, allocation) {
	let matches = rows || [];
	if (matches.length > 1 && allocation.source_doctype === "Sales Order" && allocation.source_row
			&& matches.some(item => item.sales_order_item)) {
		matches = matches.filter(item => item.sales_order_item === allocation.source_row);
	}
	if (matches.length > 1 && allocation.warehouse) {
		matches = matches.filter(item => item.warehouse === allocation.warehouse);
	}
	return matches.length === 1 ? matches[0] : null;
}

function index_request_details(doc) {
	const result = new Map();
	const byName = new Map(), byIndex = new Map(), byCode = new Map();
	for (const row of doc.items || []) {
		byName.set(row.name, row);
		byIndex.set(cint(row.idx), row);
		if (!row.item_code) continue;
		if (!byCode.has(row.item_code)) byCode.set(row.item_code, []);
		byCode.get(row.item_code).push(row);
	}
	function add(item, type, value) {
		if (!result.has(item.name)) result.set(item.name, {sources: [], manual: [], count: 0});
		const group = result.get(item.name);
		group[type].push(value);
		group.count++;
	}
	for (const detail of doc.custom_item_details || []) {
		let name = manual_links.get(detail);
		if (!name) {
			// Resolve old index-only links once, before moving or deleting any row.
			const original = byName.get(detail.material_request_item) || byIndex.get(cint(detail.material_request_item_idx));
			if (original) {
				name = original.name;
				manual_links.set(detail, name);
			}
		}
		let item = byName.get(name);
		if (!name && !detail.material_request_item && !cint(detail.material_request_item_idx)) {
			const rows = byCode.get(detail.item_code);
			if (rows?.length === 1) item = rows[0];
		}
		if (item?.item_code && item.item_code === detail.item_code) add(item, "manual", detail);
	}
	if (cint(doc.custom_production_shortage_request)) {
		const allocations = new Map((doc.custom_shortage_source_allocations || []).map(a => [a.name, a]));
		for (const [origin, sources] of source_groups(doc)) {
			for (const source of sources) {
				if (stale_sources.has(source)) continue;
				if (!source.allocation) {
					const item = byName.get(origin);
					if (item?.item_code === source.item_code) {
						add(item, "sources", {...source, qty: item.qty, uom: item.uom || item.stock_uom});
					}
					continue;
				}
				const allocation = allocations.get(source.allocation);
				if (!allocation || allocation.item_code !== source.item_code) continue;
				if (source.allocation_company && source.allocation_company !== doc.company) continue;
				if (source.allocation_context && Object.entries(source.allocation_context)
					.some(([field, value]) => (allocation[field] || "") !== (value || ""))) continue;
				const item = match_allocation(byCode.get(source.item_code), allocation);
				if (item) add(item, "sources", {
					...source, qty: allocation.qty, warehouse: allocation.warehouse || item.warehouse,
					uom: source.uom || allocation.source_uom,
				});
			}
		}
	}
	detail_indexes.set(doc, result);
	return result;
}

function update_request_detail_layout(frm) {
	const grid = frm.fields_dict.items?.grid;
	const field = grid?.get_docfield(DETAIL_BUTTON);
	if (!field) return;
	const purchase = frm.doc.material_request_type === "Purchase";
	const show = !purchase || index_request_details(frm.doc).size > 0;
	// Keep the counted button on one line within Frappe's ten-column default layout.
	// Explicit user column settings and the dedicated injection grid take precedence.
	const defaults = grid.__aki_default_docfield_properties;
	if (defaults && frm.doc.material_request_type !== INJECTION_MOLDING_PURPOSE
			&& !frappe.get_user_settings(frm.doctype, "GridView")?.[grid.doctype]?.length) {
		for (const key of ["item_code", "warehouse", DETAIL_BUTTON]) {
			const df = grid.get_docfield(key);
			if (df && defaults[key]) df.columns = purchase && show ? 2 : defaults[key].columns;
		}
	}
	if (frm.fields_dict.custom_item_details) {
		frm.toggle_display("custom_item_details", !purchase || frm._aki_open_manual_details === frm.doc);
		// Keep historical manual rows accessible, including rows without an unambiguous item link.
		const label = __("Original Material Details");
		if (purchase && frm.doc.custom_item_details?.length) {
			if (!frm.custom_buttons[label]) frm.add_custom_button(label, () => {
				frm._aki_open_manual_details = frm.doc;
				frm.toggle_display("custom_item_details", true);
				frm.scroll_to_field("custom_item_details");
			});
		} else if (frm.custom_buttons[label]) {
			frm.remove_custom_button(label);
		}
	}
	field.label = purchase ? "Requirement Details" : "Material Details";
	field.hidden = Number(!show);
	if (Boolean(grid.column_disp_overrides?.[DETAIL_BUTTON]) !== Boolean(field.hidden)) {
		grid.set_column_disp_in_list_view(DETAIL_BUTTON, show);
	}
	for (const row of grid.grid_rows || []) render_request_detail_button(frm, row);
}

function render_request_detail_button(frm, row) {
	if (!row?.doc || frm.doc.material_request_type !== "Purchase") return;
	const details = detail_indexes.get(frm.doc) || index_request_details(frm.doc);
	const count = details.get(row.doc.name)?.count || 0;
	const label = __("Requirement Details ({0})", [count]);
	const cell = row.columns?.[DETAIL_BUTTON];
	const expanded = row.grid_form?.fields_dict?.[DETAIL_BUTTON];
	expanded?.$wrapper.toggle(Boolean(count));
	expanded?.$input?.text(label).attr("title", label);
	if (!cell) return;
	let button = cell.field?.$input;
	if (!button) {
		// Submitted and read-only grids do not instantiate Frappe's Button control.
		cell.static_area.empty();
		if (!count) return;
		button = $('<button type="button" class="btn btn-xs btn-default"></button>')
			.appendTo(cell.static_area)
			.on("click", event => {
				event.stopPropagation();
				show_material_request_item_details(frm, row.doc.doctype, row.doc.name);
			});
	}
	button.toggle(Boolean(count)).text(label).attr({
		title: label, "aria-label": label, "data-aki-detail-count": count,
	});
}

function request_source_html(sources) {
	const qty = (value, unit) => value == null ? null : [aki_format_detail_qty(value), unit].filter(Boolean).join(" ");
	const cells = sources.map(s => {
		const usage = qty(s.bom_qty, s.bom_uom);
		const output = qty(s.output_qty, s.output_uom);
		const fields = [
			[__("Required Quantity"), qty(s.qty, s.uom || __("Original UOM unconfirmed"))],
			[__("Source Warehouse"), s.warehouse],
			[__("Stock Entry"), s.stock_entry],
			[__("Work Order"), s.work_order],
			[__("Work Order Quantity"), qty(s.work_qty, s.work_uom)],
			[__("Article Code"), s.product],
			[__("Model"), s.model],
			[__("Customer Order No."), s.customer_order],
			[__("Sales Order"), s.sales_order],
			[__("Order Quantity"), qty(s.order_qty, s.order_uom)],
			[__("BOM No"), s.bom_no],
			[__("BOM Consumption / Output"), usage && output ? usage + " / " + output : usage],
		];
		return '<div class="row mx-0 border rounded mb-3 pt-3">' + fields
			.filter(([, value]) => value != null && value !== "")
			.map(([label, value]) => `<div class="col-12 col-sm-6 col-md-4 mb-3">
				<div class="text-muted small">${aki_escape_html(label)}</div>
				<div class="text-break">${aki_escape_html(value)}</div></div>`).join("") + "</div>";
	});
	return cells.join("");
}

function show_material_request_item_details(frm, cdt, cdn) {
	const item_row = locals[cdt][cdn];

	if (!item_row || !item_row.item_code) {
		frappe.msgprint(__("Select an item code first."));
		return;
	}

	const purchase = frm.doc.material_request_type === "Purchase";
	const {sources, manual} = purchase ? index_request_details(frm.doc).get(item_row.name) || {sources: [], manual: []}
		: {sources: [], manual: get_material_request_item_details(frm, item_row)};
	const dialog = new frappe.ui.Dialog({
		title: purchase ? __("Requirement Details") : __("Material Details"),
		size: "large",
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "details_html"
			}
		]
	});

	const content = dialog.fields_dict.details_html.$wrapper;
	if (sources.length) {
		$('<div class="font-weight-bold mb-3"></div>').text([item_row.item_code, item_row.item_name]
			.filter(Boolean).join(" · ")).appendTo(content);
		content.append(request_source_html(sources));
	}
	if (manual.length || !sources.length) content.append(get_material_request_item_details_html(item_row, manual));
	dialog.show();
	dialog.$wrapper.addClass("aki-item-detail-dialog");
}


function get_material_request_item_details(frm, item_row) {
	return (frm.doc.custom_item_details || []).filter(function(detail) {
		return detail.item_code === item_row.item_code;
	});
}


function get_material_request_item_details_html(item_row, details) {
	const total_order_qty = details.reduce(function(total, detail) {
		return total + flt(detail.order_qty);
	}, 0);
	const total_issue_qty = details.reduce(function(total, detail) {
		return total + flt(detail.issue_qty);
	}, 0);

	if (!details.length) {
		return `
			<div class="text-muted">
				${__("No material details for this item.")}
			</div>
		`;
	}

	const rows = details.map(function(detail) {
		return `
			<tr>
				<td class="text-muted">${aki_escape_html(detail.material_request_item_idx || "")}</td>
				<td>
					<div class="aki-detail-primary">${aki_escape_html(detail.item_code || "")}</div>
					<div class="aki-detail-secondary">${aki_escape_html(detail.item_name || item_row.item_name || "")}</div>
				</td>
				<td>
					<div class="aki-detail-primary">${aki_escape_html(detail.model || "")}</div>
					<div class="aki-detail-secondary">${aki_escape_html(detail.model_code || "")}</div>
				</td>
				<td>
					<div class="aki-detail-primary">${aki_escape_html(detail.color || "")}</div>
					<div class="aki-detail-secondary">${aki_escape_html(detail.color_code || "")}</div>
				</td>
				<td>${aki_escape_html(detail.article_code || "")}</td>
				<td>${aki_escape_html(detail.batch_no || "")}</td>
				<td class="text-right aki-detail-number">${aki_format_detail_qty(detail.order_qty)}</td>
				<td class="text-right aki-detail-number">${aki_format_detail_qty(detail.issue_qty)}</td>
				<td>${aki_escape_html(detail.uom || item_row.uom || item_row.stock_uom || "")}</td>
				<td>${aki_escape_html(detail.remarks || "")}</td>
			</tr>
		`;
	}).join("");

	return `
		<style>
			.aki-item-detail-dialog .modal-dialog {
				max-width: min(1320px, calc(100vw - 48px));
				width: min(1320px, calc(100vw - 48px));
			}
			.aki-item-detail-dialog .modal-body {
				padding: 20px 24px 24px;
			}
			.aki-item-detail-summary {
				margin-bottom: 16px;
			}
			.aki-item-detail-summary .item-code {
				font-size: 16px;
				font-weight: 600;
			}
			.aki-item-detail-table-wrap {
				max-height: 62vh;
				overflow: auto;
				border: 1px solid var(--border-color);
				border-radius: 6px;
			}
			.aki-item-detail-table {
				min-width: 970px;
				margin-bottom: 0;
				font-size: 13px;
			}
			.aki-item-detail-table th {
				position: sticky;
				top: 0;
				z-index: 1;
				background: var(--fg-color);
				white-space: nowrap;
				vertical-align: middle;
			}
			.aki-item-detail-table td {
				vertical-align: top;
				word-break: normal;
			}
			.aki-detail-primary {
				font-weight: 500;
				line-height: 1.35;
			}
			.aki-detail-secondary {
				margin-top: 2px;
				color: var(--text-muted);
				font-size: 12px;
				line-height: 1.3;
			}
			.aki-detail-number {
				white-space: nowrap;
				font-variant-numeric: tabular-nums;
			}
		</style>
		<div class="aki-item-detail-summary">
			<div class="item-code">${aki_escape_html(item_row.item_code || "")}</div>
			<div class="text-muted">${aki_escape_html(item_row.item_name || "")}</div>
		</div>
		<div class="aki-item-detail-table-wrap">
			<table class="table table-bordered table-hover aki-item-detail-table">
				<thead>
					<tr>
						<th style="width: 64px;">${__("Request Line No.")}</th>
						<th style="width: 160px;">${__("Item Code")}</th>
						<th style="width: 190px;">${__("Model")}</th>
						<th style="width: 140px;">${__("Color")}</th>
						<th style="width: 150px;">${__("Article Code")}</th>
						<th style="width: 170px;">${__("Production Batch No")}</th>
						<th class="text-right" style="width: 110px;">${__("Order Quantity")}</th>
						<th class="text-right" style="width: 110px;">${__("Required Quantity")}</th>
						<th style="width: 80px;">${__("UOM")}</th>
						<th style="width: 180px;">${__("Remarks")}</th>
					</tr>
				</thead>
				<tbody>
					${rows}
				</tbody>
				<tfoot>
					<tr>
						<th colspan="6" class="text-right">${__("Total")}</th>
						<th class="text-right aki-detail-number">${aki_format_detail_qty(total_order_qty)}</th>
						<th class="text-right aki-detail-number">${aki_format_detail_qty(total_issue_qty)}</th>
						<th></th>
						<th></th>
					</tr>
				</tfoot>
			</table>
		</div>
	`;
}


function aki_escape_html(value) {
	return frappe.utils.escape_html(cstr(value));
}


function aki_format_detail_qty(value) {
	return format_number(flt(value), null, frappe.defaults.get_default("float_precision"));
}


function add_custom_issue_stock_entry_button(frm) {

	if (!true) {
		return;
	}
	frm.remove_custom_button(__("提交并发料"));
	frm.remove_custom_button(__("Issue Materials"));

	if (can_submit_and_issue_material_request(frm)) {
		frm.add_custom_button(__("提交并发料"), function() {
			submit_and_issue_material_request(frm);
		});
	}

	if (can_open_local_issue_dialog(frm)) {
		frm.add_custom_button(__("Issue Materials"), function() {
			open_local_issue_dialog(frm);
		});
	}

	if (can_submit_and_issue_material_request(frm) || can_open_local_issue_dialog(frm)) {
		style_submit_and_issue_button(frm);
		return;
	}

	if (!can_create_issue_stock_entry(frm)) {
		return;
	}

	frm.add_custom_button(__("发料"), function() {
		open_issue_stock_entry(frm);
	}, __("Create"));
	frm.page.set_inner_btn_group_as_primary(__("Create"));
}


function can_submit_and_issue_material_request(frm) {

	if (!true) {
		return false;
	}
	return (
		frm &&
		frm.doc &&
		frm.doc.docstatus === 0 &&
		!frm.is_new() &&
		SUBMIT_AND_ISSUE_MATERIAL_REQUEST_TYPES.includes(frm.doc.material_request_type)
	);
}


function submit_and_issue_material_request(frm) {
	frappe.confirm(
		__("确认提交此物料需求并立即发料？"),
		function() {
			frm._aki_submit_and_issue = true;
			frm.save("Submit")
				.then(function() {
					frm._aki_submit_and_issue = false;
					setTimeout(function() {
						open_issue_stock_entry(frm);
					}, 300);
				})
				.catch(function() {
					frm._aki_submit_and_issue = false;
				});
		}
	);
}


function can_open_local_issue_dialog(frm) {
	return can_create_issue_stock_entry(frm);
}


function open_local_issue_dialog(frm) {
 const rows = get_local_issue_dialog_rows(frm);
 if (!rows.length) { frappe.msgprint(__("No material remains to issue.")); return; }
 show_local_issue_dialog(frm, rows);
}

function show_local_issue_dialog(frm, rows) {
	const is_transfer = frm.doc.material_request_type === "Material Transfer for Manufacture";
	const dialog = new frappe.ui.Dialog({
		title: __("Issue Materials"),
		size: "extra-large",
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "message",
				options: `<p class="text-muted">${__("Confirm the quantities and warehouses. A local Stock Entry will be created and submitted.")}</p>`
			},
			{
				fieldtype: "Table",
				fieldname: "items",
				label: __("物料"),
				cannot_add_rows: true,
				in_place_edit: true,
				data: rows,
				fields: get_local_issue_dialog_fields(frm, is_transfer)
			}
		],
		primary_action_label: __("确定"),
		primary_action: function(values) {
			const issue_rows = get_validated_local_issue_rows(values.items || [], is_transfer);
			if (!issue_rows) {
				return;
			}

			dialog.hide();
			check_issue_dialog_stock_shortages(frm, issue_rows)
				.then(function(result) {
					if (result && result.has_shortage) {
						show_issue_dialog_stock_shortage_dialog(frm, dialog, result.items || [], result.can_create_purchase_request);
						return;
					}

					call_local_issue(frm, issue_rows);
				})
				.catch(function() {
					// The existing server-side validation remains authoritative.
					call_local_issue(frm, issue_rows);
				});
		}
	});

	dialog.show();
	setup_local_issue_dialog_warehouse_queries(frm, dialog);
	setup_issue_dialog_actual_qty_refresh(dialog);
	refresh_issue_dialog_actual_qty(dialog);
	dialog.$wrapper.addClass("aki-issue-push-dialog");
	dialog.$wrapper.find(".modal-dialog").css({
		"width": "min(1200px, 92vw)",
		"max-width": "92vw"
	});
}


function get_local_issue_dialog_rows(frm) {
	return (frm.doc.items || [])
		.map(function(row) {
			const original_conversion_factor = flt(row.conversion_factor) || 1;
			const remaining_qty = get_material_request_item_remaining_qty(row);
			const remaining_stock_qty = remaining_qty * original_conversion_factor;
			const max_issue_stock_qty = get_issue_dialog_max_issue_stock_qty(remaining_stock_qty, original_conversion_factor);
			return {
				material_request_item: row.name,
				item_code: row.item_code,
				item_name: row.item_name,
				uom: row.uom || row.stock_uom,
				request_uom: row.uom || row.stock_uom,
				stock_uom: row.stock_uom || row.uom,
				original_conversion_factor: original_conversion_factor,
				conversion_factor: original_conversion_factor,
				remaining_stock_qty: remaining_stock_qty,
				max_issue_stock_qty: max_issue_stock_qty,
				actual_stock_qty: 0,
				max_issue_qty: max_issue_stock_qty / original_conversion_factor,
				requested_qty: flt(row.qty),
				issued_qty: get_material_request_item_issued_qty(row),
				remaining_qty: remaining_qty,
				qty: remaining_qty,
				s_warehouse: get_default_issue_source_warehouse(frm, row),
				actual_qty: 0,
				projected_remaining_qty: 0,
				projected_remaining_stock_qty: 0,
				t_warehouse: get_default_issue_target_warehouse(frm, row)
			};
		})
		.filter(function(row) {
			return row.item_code && flt(row.remaining_qty) > 0;
		});
}


function get_local_issue_dialog_fields(frm, is_transfer) {
	const warehouse_query = function() {
		return get_material_request_issue_warehouse_query(frm, this && this.doc);
	};
	const update_actual_qty = function() {
		update_issue_dialog_row_actual_qty(this && this.doc);
	};
	const update_uom = function() {
		update_issue_dialog_row_uom(this && this.doc);
	};
	const update_projected_remaining_qty = function() {
		update_issue_dialog_row_projected_remaining_qty(this && this.doc);
	};

	return [
		{ fieldtype: "Data", fieldname: "material_request_item", label: __("Material Request Item"), hidden: 1, read_only: 1 },
		{ fieldtype: "Link", fieldname: "item_code", label: __("物料编码"), options: "Item", in_list_view: 1, read_only: 1, columns: 1 },
		{ fieldtype: "Data", fieldname: "item_name", label: __("物料名称"), hidden: 1, read_only: 1 },
		{ fieldtype: "Link", fieldname: "uom", label: __("单位"), options: "UOM", in_list_view: 1, reqd: 1, columns: 1, onchange: update_uom },
		{ fieldtype: "Float", fieldname: "qty", label: __("本次发料数量"), in_list_view: 1, reqd: 1, columns: 1, onchange: update_projected_remaining_qty },
		{ fieldtype: "Float", fieldname: "original_conversion_factor", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "conversion_factor", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "remaining_stock_qty", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "max_issue_stock_qty", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "max_issue_qty", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "actual_qty", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "projected_remaining_qty", hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "requested_qty", label: __("需求数量"), in_list_view: 1, read_only: 1, columns: 1 },
		{ fieldtype: "Float", fieldname: "issued_qty", label: __("已发料数量"), hidden: 1, read_only: 1 },
		{ fieldtype: "Float", fieldname: "remaining_qty", label: __("剩余数量"), in_list_view: 1, read_only: 1, columns: 1 },
		{ fieldtype: "Data", fieldname: "request_uom", label: __("需求单位"), in_list_view: 1, read_only: 1, columns: 1 },
		{ fieldtype: "Link", fieldname: "s_warehouse", label: __("发料仓"), options: "Warehouse", in_list_view: 1, reqd: 1, columns: 2, get_query: warehouse_query, onchange: update_actual_qty },
		{ fieldtype: "Float", fieldname: "actual_stock_qty", label: __("实际库存"), in_list_view: 1, read_only: 1, columns: 1 },
		{ fieldtype: "Float", fieldname: "projected_remaining_stock_qty", label: __("预计剩余"), in_list_view: 1, read_only: 1, columns: 1 },
		{ fieldtype: "Link", fieldname: "t_warehouse", label: __("目标仓库"), options: "Warehouse", in_list_view: is_transfer ? 1 : 0, hidden: is_transfer ? 0 : 1, reqd: is_transfer ? 1 : 0, columns: 2, get_query: warehouse_query }
	];
}


function setup_local_issue_dialog_warehouse_queries(frm, dialog, fieldname = "items") {
	const grid = dialog.fields_dict[fieldname] && dialog.fields_dict[fieldname].grid;
	if (!grid) {
		return;
	}

	["s_warehouse", "t_warehouse"].forEach(function(fieldname) {
		const field = grid.get_field(fieldname);
		if (!field) {
			return;
		}

		field.get_query = function(doc, cdt, cdn) {
			const row = get_issue_dialog_grid_row_doc(grid, cdt, cdn) || (this && this.doc);
			return get_material_request_issue_warehouse_query(frm, row);
		};
	});
}


function setup_issue_dialog_actual_qty_refresh(dialog, fieldname = "items") {
	const grid = dialog.fields_dict[fieldname] && dialog.fields_dict[fieldname].grid;
	if (!grid) {
		return;
	}

	grid.wrapper.on("change", '[data-fieldname="s_warehouse"] input', function() {
		setTimeout(function() {
			refresh_issue_dialog_actual_qty(dialog);
		}, 100);
	});

	grid.wrapper.on("change", '[data-fieldname="uom"] input', function() {
		setTimeout(function() {
			const rows = dialog.get_value(fieldname) || [];
			Promise.all(rows.map(update_issue_dialog_row_uom)).then(function() {
				grid.refresh();
			});
		}, 100);
	});

	grid.wrapper.on("change", '[data-fieldname="qty"] input', function() {
		setTimeout(function() {
			const rows = dialog.get_value(fieldname) || [];
			rows.forEach(update_issue_dialog_row_projected_remaining_qty);
			grid.refresh();
		}, 100);
	});
}


function refresh_issue_dialog_actual_qty(dialog, fieldname = "items") {
	const grid = dialog.fields_dict[fieldname] && dialog.fields_dict[fieldname].grid;
	const rows = dialog.get_value(fieldname) || [];
	const promises = rows.map(function(row) {
		return update_issue_dialog_row_actual_qty(row);
	});

	Promise.all(promises).then(function() {
		if (grid) {
			grid.refresh();
		}
	});
}


function update_issue_dialog_row_actual_qty(row) {
	if (!row || !row.item_code || !row.s_warehouse) {
		set_issue_dialog_row_actual_qty(row, 0);
		return Promise.resolve();
	}

	return frappe.call({
		method: "client_akivision.utils.material_request_workflow.get_item_warehouse_actual_qty",
		args: {
			item_code: row.item_code,
			warehouse: row.s_warehouse
		},
		callback: function(r) {
			set_issue_dialog_row_actual_qty(row, flt(r.message));
		}
	});
}


function update_issue_dialog_row_uom(row) {
	if (!row || !row.item_code || !row.uom) {
		return Promise.resolve();
	}

	return frappe.call({
		method: "erpnext.stock.get_item_details.get_conversion_factor",
		args: {
			item_code: row.item_code,
			uom: row.uom
		},
		callback: function(r) {
			const conversion_factor = flt(r.message && r.message.conversion_factor) || 1;
			set_issue_dialog_row_conversion_factor(row, conversion_factor);
		}
	});
}


function set_issue_dialog_row_conversion_factor(row, conversion_factor) {
	if (!row) {
		return;
	}

	row.conversion_factor = flt(conversion_factor) || 1;
	row.max_issue_stock_qty = get_issue_dialog_max_issue_stock_qty(row.remaining_stock_qty, row.conversion_factor);
	row.max_issue_qty = flt(row.max_issue_stock_qty) / row.conversion_factor;
	row.actual_qty = flt(row.actual_stock_qty) / row.conversion_factor;
	row.qty = row.max_issue_qty;
	update_issue_dialog_row_projected_remaining_qty(row);
	if (row.doctype && row.name && locals[row.doctype] && locals[row.doctype][row.name]) {
		Object.assign(locals[row.doctype][row.name], {
			conversion_factor: row.conversion_factor,
			max_issue_stock_qty: row.max_issue_stock_qty,
			max_issue_qty: row.max_issue_qty,
			actual_qty: row.actual_qty,
			qty: row.qty,
			projected_remaining_qty: row.projected_remaining_qty,
			projected_remaining_stock_qty: row.projected_remaining_stock_qty
		});
	}
}


function set_issue_dialog_row_actual_qty(row, actual_qty) {
	if (!row) {
		return;
	}

	row.actual_stock_qty = flt(actual_qty);
	row.actual_qty = row.actual_stock_qty / (flt(row.conversion_factor) || 1);
	update_issue_dialog_row_projected_remaining_qty(row);
	if (row.doctype && row.name && locals[row.doctype] && locals[row.doctype][row.name]) {
		locals[row.doctype][row.name].actual_stock_qty = row.actual_stock_qty;
		locals[row.doctype][row.name].actual_qty = row.actual_qty;
		locals[row.doctype][row.name].projected_remaining_qty = row.projected_remaining_qty;
		locals[row.doctype][row.name].projected_remaining_stock_qty = row.projected_remaining_stock_qty;
	}
}


function update_issue_dialog_row_projected_remaining_qty(row) {
	if (!row) {
		return;
	}

	row.projected_remaining_stock_qty = flt(row.actual_stock_qty) - flt(row.qty) * (flt(row.conversion_factor) || 1);
	row.projected_remaining_qty = row.projected_remaining_stock_qty / (flt(row.conversion_factor) || 1);
	if (row.doctype && row.name && locals[row.doctype] && locals[row.doctype][row.name]) {
		locals[row.doctype][row.name].projected_remaining_qty = row.projected_remaining_qty;
		locals[row.doctype][row.name].projected_remaining_stock_qty = row.projected_remaining_stock_qty;
	}
}



function get_issue_dialog_max_issue_stock_qty(remaining_stock_qty, conversion_factor) {
	remaining_stock_qty = flt(remaining_stock_qty);
	conversion_factor = flt(conversion_factor) || 1;
	if (remaining_stock_qty <= 0) {
		return 0;
	}

	return Math.ceil(remaining_stock_qty / conversion_factor) * conversion_factor;
}


function get_issue_dialog_grid_row_doc(grid, cdt, cdn) {
	if (cdn && grid.grid_rows_by_docname && grid.grid_rows_by_docname[cdn]) {
		return grid.grid_rows_by_docname[cdn].doc;
	}

	if (cdt && cdn && locals[cdt] && locals[cdt][cdn]) {
		return locals[cdt][cdn];
	}

	return null;
}


function get_material_request_issue_warehouse_query(frm, row) {
	return {
		query: "client_akivision.utils.material_request_workflow.issue_warehouse_query",
		filters: {
			company: frm.doc.company,
			item_code: row && row.item_code ? row.item_code : ""
		}
	};
}


function get_validated_local_issue_rows(rows, is_transfer) {
	const issue_rows = [];
	for (const [index, row] of rows.entries()) {
		const qty = flt(row.qty);
		if (qty <= 0) {
			continue;
		}

		if (qty > flt(row.max_issue_qty || row.remaining_qty)) {
			frappe.msgprint({
				title: __("操作失败"),
				indicator: "red",
				message: __("第 {0} 行本次发料数量不能超过剩余数量", [index + 1])
			});
			return null;
		}

		if (!row.uom) {
			frappe.msgprint({
				title: __("操作失败"),
				indicator: "red",
				message: __("第 {0} 行缺少单位", [index + 1])
			});
			return null;
		}

		if (!row.s_warehouse) {
			frappe.msgprint({
				title: __("操作失败"),
				indicator: "red",
				message: __("第 {0} 行缺少发料仓", [index + 1])
			});
			return null;
		}

		if (is_transfer && !row.t_warehouse) {
			frappe.msgprint({
				title: __("操作失败"),
				indicator: "red",
				message: __("第 {0} 行缺少目标仓库", [index + 1])
			});
			return null;
		}

		issue_rows.push({
			material_request_item: row.material_request_item,
			item_code: row.item_code,
			item_name: row.item_name,
			qty: qty,
			uom: row.uom,
			stock_uom: row.stock_uom,
			conversion_factor: flt(row.conversion_factor) || 1,
			actual_stock_qty: flt(row.actual_stock_qty),
			s_warehouse: row.s_warehouse,
			t_warehouse: row.t_warehouse
		});
	}

	if (!issue_rows.length) {
		frappe.msgprint({
			title: __("提示"),
			indicator: "orange",
			message: __("没有可发料的明细")
		});
		return null;
	}

	return issue_rows;
}


function check_issue_dialog_stock_shortages(frm, issue_rows) {
	return frappe.call({
		method: "client_akivision.utils.material_request_workflow.get_issue_dialog_stock_shortages",
		args: {
			material_request_name: frm.doc.name,
			items: issue_rows
		}
	}).then(function(response) {
		return response && response.message ? response.message : {};
	});
}


function show_issue_dialog_stock_shortage_dialog(frm, source_dialog, shortages, can_create_purchase_request = true) {
	const dialog = new frappe.ui.Dialog({
		title: __("库存不足"),
		size: "large",
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "message",
				options: get_issue_dialog_stock_shortage_html(shortages, can_create_purchase_request)
			}
		],
		primary_action_label: can_create_purchase_request ? __("发起采购申请") : __("关闭"),
		primary_action: function() {
			dialog.hide();
			if (can_create_purchase_request) {
				open_purchase_request_from_issue_shortages(frm, shortages);
			}
		}
	});

	dialog.show();
	dialog.set_secondary_action_label(__("返回修改"));
	dialog.set_secondary_action(function() {
		dialog.hide();
		source_dialog.show();
	});
	dialog.$wrapper.addClass("aki-stock-shortage-dialog");
	dialog.$wrapper.find(".modal-dialog").css({
		"width": "min(980px, 92vw)",
		"max-width": "92vw"
	});
}


function get_issue_dialog_stock_shortage_html(shortages, can_create_purchase_request = true) {
	const rows = (shortages || []).map(function(row) {
		return `
			<tr>
				<td>${aki_escape_html(row.item_code || "")}</td>
				<td>${aki_escape_html(row.item_name || "")}</td>
				<td>${aki_escape_html(row.warehouse || "")}</td>
				<td class="text-right">${aki_format_detail_qty(row.requested_qty)}</td>
				<td class="text-right">${aki_format_detail_qty(row.available_qty)}</td>
				<td class="text-right text-danger"><strong>${aki_format_detail_qty(row.shortage_qty)}</strong></td>
				<td>${aki_escape_html(row.uom || row.stock_uom || "")}</td>
			</tr>
		`;
	}).join("");

	return `
		<style>
			.aki-stock-shortage-dialog .modal-body { padding: 20px 24px 24px; }
			.aki-stock-shortage-summary { margin-bottom: 16px; }
			.aki-stock-shortage-summary strong { color: var(--text-color); }
			.aki-stock-shortage-table-wrap { overflow: auto; border: 1px solid var(--border-color); border-radius: 6px; }
			.aki-stock-shortage-table { min-width: 760px; margin-bottom: 0; }
			.aki-stock-shortage-table th { white-space: nowrap; background: var(--fg-color); }
			.aki-stock-shortage-table td { vertical-align: middle; }
		</style>
		<div class="aki-stock-shortage-summary">
			<strong>${__("当前发料数量超过实时库存")}</strong>
			<div class="text-muted">${can_create_purchase_request ? __("可发数量已变化。你可以返回调整发料数量，或直接发起采购申请补足缺口。") : __("可发数量已变化。请返回调整发料数量；当前账号没有创建采购申请的权限。")}</div>
		</div>
		<div class="aki-stock-shortage-table-wrap">
			<table class="table table-bordered table-hover aki-stock-shortage-table">
				<thead>
					<tr>
						<th>${__("物料编码")}</th>
						<th>${__("物料名称")}</th>
						<th>${__("仓库")}</th>
						<th class="text-right">${__("本次需求")}</th>
						<th class="text-right">${__("可用库存")}</th>
						<th class="text-right">${__("缺口")}</th>
						<th>${__("单位")}</th>
					</tr>
				</thead>
				<tbody>${rows}</tbody>
			</table>
		</div>
	`;
}


function open_purchase_request_from_issue_shortages(frm, shortages) {
	frappe.model.with_doctype("Material Request", function() {
		const purchase_request = frappe.model.get_new_doc("Material Request");
		purchase_request.company = frm.doc.company;
		purchase_request.material_request_type = "Purchase";
		purchase_request.transaction_date = frappe.datetime.get_today();
		purchase_request.schedule_date = frappe.datetime.get_today();

		(shortages || []).forEach(function(row) {
			const item = frappe.model.add_child(purchase_request, "items");
			item.item_code = row.item_code;
			item.item_name = row.item_name;
			item.qty = flt(row.shortage_qty);
			item.uom = row.uom || row.stock_uom;
			item.stock_uom = row.stock_uom || row.uom;
			item.conversion_factor = flt(row.conversion_factor) || 1;
			item.warehouse = row.warehouse;
			item.schedule_date = row.schedule_date || frm.doc.schedule_date || frappe.datetime.get_today();
			item.description = __("库存不足补采，来源物料需求 {0}", [frm.doc.name]);
		});

		frappe.set_route("Form", "Material Request", purchase_request.name);
	});
}


function call_local_issue(frm, issue_rows) {
	frappe.call({
		method: "client_akivision.utils.material_request_workflow.issue_from_dialog",
		args: {
			material_request_name: frm.doc.name,
			items: issue_rows
		},
		freeze: true,
		freeze_message: __("Creating and submitting Stock Entry..."),
		callback: function(r) {
			if (r.exc) {
				return;
			}

			const result = r.message || {};
			if (result.status === "success") {
				frappe.msgprint({
					title: __("成功"),
					indicator: "green",
					message: result.message
				});
			} else if (result.status === "partial") {
				frappe.msgprint({
					title: __("部分完成"),
					indicator: "orange",
					message: result.message
				});
			}

			frm.reload_doc();
		},
		error: function() {
			frappe.msgprint({
				title: __("操作失败"),
				indicator: "red",
				message: __("Material issue failed. Review the error details.")
			});
		}
	});
}


function get_material_request_item_remaining_qty(row) {
	const conversion_factor = flt(row.conversion_factor) || 1;
	const requested_stock_qty = flt(row.stock_qty) || flt(row.qty) * conversion_factor;
	const issued_stock_qty = flt(row.custom_transferred_qty || row.ordered_qty);
	return flt(Math.max(requested_stock_qty - issued_stock_qty, 0) / conversion_factor);
}


function get_material_request_item_issued_qty(row) {
	const conversion_factor = flt(row.conversion_factor) || 1;
	return flt(row.custom_transferred_qty || row.ordered_qty) / conversion_factor;
}


function get_default_issue_source_warehouse(frm, row) {
	if (frm.doc.material_request_type === "Material Transfer for Manufacture") {
		return row.from_warehouse || frm.doc.set_from_warehouse || "";
	}

	return row.warehouse || row.from_warehouse || frm.doc.set_warehouse || frm.doc.set_from_warehouse || "";
}


function get_default_issue_target_warehouse(frm, row) {
	if (frm.doc.material_request_type !== "Material Transfer for Manufacture") {
		return "";
	}

	return row.warehouse || frm.doc.set_warehouse || "";
}


function style_submit_and_issue_button(frm) {
	requestAnimationFrame(function() {
		const labels = [...new Set([
			"提交并发料", __("提交并发料"),
			"Issue Materials", __("Issue Materials")
		])];
		const selector = labels
			.map(function(label) {
				return `.page-actions button[data-label="${encodeURIComponent(label)}"]`;
			})
			.join(", ");

		$(frm.page.wrapper)
			.find(selector)
			.removeClass("btn-default btn-secondary btn-xs")
			.addClass("btn-primary btn-sm aki-submit-issue-button");
	});
}


function show_issue_stock_entry_prompt(frm) {

	if (!true) {
		return;
	}
	if (!can_create_issue_stock_entry(frm)) {
		return;
	}

	const dialog = new frappe.ui.Dialog({
		title: __("是否立即发料？"),
		fields: [
			{
				fieldtype: "HTML",
				fieldname: "message",
				options: `<p class="text-muted">${__("物料需求已提交。是否立即创建物料移动并发料？")}</p>`
			}
		],
		primary_action_label: __("发料"),
		primary_action: function() {
			dialog.hide();
			open_issue_stock_entry(frm);
		}
	});

	dialog.show();
}


function can_create_issue_stock_entry(frm) {

	if (!true) {
		return false;
	}
	if (
		frm.doc.docstatus !== 1 ||
		frm.doc.status === "Stopped" ||
		!CUSTOM_ISSUE_MATERIAL_REQUEST_TYPES.includes(frm.doc.material_request_type)
	) {
		return false;
	}

	const precision = frappe.defaults.get_default("float_precision");
	return flt(frm.doc.per_ordered, precision) < 100;
}


function open_issue_stock_entry(frm) {
	frappe.model.open_mapped_doc({
		method: "client_akivision.utils.material_request_workflow.make_issue_stock_entry",
		frm: frm
	});
}


function toggle_injection_molding_weight_fields(frm) {
	const grid = frm.fields_dict.items && frm.fields_dict.items.grid;

	if (!grid) {
		return;
	}

	ensure_material_request_item_grid_defaults(grid);

	if (frm.doc.material_request_type === INJECTION_MOLDING_PURPOSE) {
		apply_injection_molding_item_grid(grid);
	} else {
		restore_material_request_item_grid(grid);
		hide_injection_molding_weight_fields(grid);
	}

	update_request_detail_layout(frm);
	rebuild_material_request_item_grid(grid);
	globalThis.aki?.purchaseDestination?.(frm);
}


function apply_injection_molding_material_issue_warehouse_labels(frm) {
	if (frm.doc.material_request_type !== INJECTION_MOLDING_PURPOSE) {
		return;
	}

	const grid = frm.fields_dict.items && frm.fields_dict.items.grid;

	if (grid) {
		grid.update_docfield_property("warehouse", "label", __("From Warehouse"));
	}

	frm.set_df_property("set_warehouse", "label", __("Set From Warehouse"));
}


function apply_injection_molding_item_grid(grid) {
	const injection_columns = [
		["item_code", 2],
		["schedule_date", 2],
		["qty", 1],
		["uom", 1],
		["custom_transferred_qty", 1],
		["warehouse", 3],
		["actual_qty", 2],
		["custom_new_material_weight", 2],
		["custom_recycled_material_weight", 2],
		["custom_material_request_item_detail_button", 1]
	];
	const injection_fieldnames = injection_columns.map(function(column) {
		return column[0];
	});

	grid.docfields.forEach(function(df) {
		if (!df.fieldname || !injection_fieldnames.includes(df.fieldname)) {
			return;
		}

		set_material_request_item_docfield_property(grid, df.fieldname, "hidden", 0);
		set_material_request_item_docfield_property(grid, df.fieldname, "in_list_view", 1);
	});

	grid.visible_columns = injection_columns
		.map(function(column) {
			const df = grid.docfields.find(function(docfield) {
				return docfield.fieldname === column[0] && !docfield.hidden;
			});

			if (!df) {
				return null;
			}

			set_material_request_item_docfield_property(grid, df.fieldname, "columns", column[1]);
			set_material_request_item_docfield_property(grid, df.fieldname, "colsize", column[1]);

			return [df, column[1]];
		})
		.filter(Boolean);
	grid.user_defined_columns = [];
}


function restore_material_request_item_grid(grid) {
	grid.docfields.forEach(function(df) {
		const defaults = grid.__aki_default_docfield_properties[df.fieldname];

		if (!defaults) {
			return;
		}

		set_material_request_item_docfield_property(grid, df.fieldname, "hidden", defaults.hidden);
		set_material_request_item_docfield_property(grid, df.fieldname, "in_list_view", defaults.in_list_view);
		set_material_request_item_docfield_property(grid, df.fieldname, "columns", defaults.columns);
		set_material_request_item_docfield_property(grid, df.fieldname, "colsize", defaults.colsize);
	});

	grid.visible_columns = [];
	grid.user_defined_columns = [];
}


function hide_injection_molding_weight_fields(grid) {
	INJECTION_MOLDING_WEIGHT_FIELDS.forEach(function(fieldname) {
		set_material_request_item_docfield_property(grid, fieldname, "hidden", 1);
		set_material_request_item_docfield_property(grid, fieldname, "in_list_view", 0);
		set_material_request_item_docfield_property(grid, fieldname, "columns", undefined);
		set_material_request_item_docfield_property(grid, fieldname, "colsize", undefined);
	});
}


function ensure_material_request_item_grid_defaults(grid) {
	if (grid.__aki_default_docfield_properties) {
		return;
	}

	grid.__aki_default_docfield_properties = {};

	grid.docfields.forEach(function(df) {
		if (!df.fieldname) {
			return;
		}

		grid.__aki_default_docfield_properties[df.fieldname] = {
			hidden: df.hidden,
			in_list_view: df.in_list_view,
			columns: df.columns,
			colsize: df.colsize
		};
	});
}


function set_material_request_item_docfield_property(grid, fieldname, property, value) {
	const grid_docfield = grid.docfields.find(function(df) {
		return df.fieldname === fieldname;
	});

	if (grid_docfield) {
		grid_docfield[property] = value;
	}

	const meta_docfield = frappe.meta.get_docfield("Material Request Item", fieldname);

	if (meta_docfield) {
		meta_docfield[property] = value;
	}

	(grid.grid_rows || []).forEach(function(row) {
		const row_docfield = row.docfields && row.docfields.find(function(df) {
			return df.fieldname === fieldname;
		});

		if (row_docfield) {
			row_docfield[property] = value;
		}
	});
}


function rebuild_material_request_item_grid(grid) {
	if (grid.grid_rows) {
		grid.grid_rows.forEach(function(row) {
			if (row && row.get_open_form && row.get_open_form()) {
				row.hide_form();
			}
		});
	}

	grid.grid_rows = [];
	grid.grid_rows_by_docname = {};
	grid.wrapper.find(".grid-body .rows .grid-row").remove();
	grid.refresh();
}

Object.assign(client_akivision.material_issue, {get_local_issue_dialog_fields, setup_local_issue_dialog_warehouse_queries, setup_issue_dialog_actual_qty_refresh, refresh_issue_dialog_actual_qty, get_validated_local_issue_rows, get_local_issue_dialog_rows});
})();
