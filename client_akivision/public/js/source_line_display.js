// Keep the stored references in the original controls. Format only these form fields.
(() => {
	const requestAllocations = "custom_shortage_source_allocations";
	const requestSource = `${requestAllocations}.source_row`;
	const pickerMethod = "client_akivision.utils.source_line_display.get_source_rows";
	const materialRequestSource = row => ({source_doctype: "Material Request", source_name: row.material_request, item_code: row.item_code});
	const shortageSource = row => ({source_doctype: row.source_doctype, source_name: row.source_name, item_code: row.item_code});
	const headerFields = {
		"Stock Entry": ["custom_sales_order_item", "Source Sales Order Line"],
		"Quality Inspection": ["custom_aki_source_row", "Source Line"],
		"Material Request": ["custom_shortage_source_item_row", "Source Stock Entry Line"],
		"Work Order": ["production_plan_item", "Production Plan Line"],
	};
	const orderLine = {field: "purchase_order_item", group: "items.purchase_order_item", label: "Purchase Order Line"};
	const requestLine = {field: "material_request_item", group: "items.material_request_item", label: "Material Request Line",
		picker: materialRequestSource};
	const gridFields = {
		"Sales Order": {items: [orderLine, requestLine]},
		"Sales Invoice": {items: [orderLine]},
		"Delivery Note": {items: [orderLine, requestLine]},
		"Purchase Receipt": {items: [
			{field: "delivery_note_item", group: "items.delivery_note_item", label: "Delivery Note Line"},
		]},
		"Stock Entry": {items: [
			{field: "custom_aki_source_row", showDocument: true},
			{field: "ste_detail", group: "items.ste_detail", label: "Source Stock Entry Line"},
		]},
		"Purchase Order": {custom_source_allocations: [
			{field: "material_request_item", group: "custom_source_allocations.material_request_item", label: "Material Request Line"},
			{field: "purchase_order_item", group: "custom_source_allocations.purchase_order_item", label: "Purchase Order Line"},
		]},
		"Purchase Comparison": {rows: [{field: "material_request_item"}]},
		"Material Request": {
			custom_supplier_comparison_results: [{field: "material_request_item"}],
			[requestAllocations]: [{field: "source_row", group: requestSource, picker: shortageSource}],
		},
		"Project": {custom_purchase_links: [{field: "purchase_order_item"}]},
	};
	const installed = new WeakSet();
	const gridFormats = new WeakMap();
	const pickedLines = new WeakMap();
	const sourceUndo = Symbol("source line undo");
	const replayedSources = new WeakMap();
	const escape = frappe.utils.escape_html;

	function lineText(line) {
		return [line.idx ? __("Row {0}", [line.idx]) : "", line.item_code, line.item_name].filter(Boolean).join(" · ");
	}

	function lookup(frm, group, row, field) {
		const { doc } = frm;
		const payload = doc.__onload?.aki_source_lines;
		if (frm.is_new() || !payload || payload.name !== doc.name || payload.company !== doc.company) return;
		const entries = payload.groups[group];
		if (!entries || !sameContext(doc, entries.context)) return;
		const line = entries.rows[row.name];
		if (!line || (line.line || "") !== (row[field] || "") || !sameContext(row, line.context)) return;
		if ((line.item_code && row.item_code && row.item_code !== line.item_code) ||
			(group === "custom_purchase_links" && line.document && row.purchase_order !== line.document)) return;
		return line;
	}

	function sameContext(doc, context) {
		return Object.entries(context || {}).every(([key, value]) => (doc[key] || null) === (value || null));
	}

	function documentText(line) {
		const text = escape(line.label);
		const href = escape(frappe.utils.get_form_link(line.doctype, line.document));
		return `<a href="${href}" class="aki-source-document">${text}</a>`;
	}

	function lineFormatter(frm, group, field, showDocument, picker) {
		return (_value, _df, _options, doc) => {
			const row = group === field ? frm.doc : doc;
			if (!row) return "";
			const selected = picker && pickedLines.get(row);
			const line = selected?.parent === frm.doc && sameContext(frm.doc, selected.form) && selected.name === row[field]
				&& sameContext(picker.getSource(row), selected.source)
				? selected : lookup(frm, group, row, field);
			let text = "—";
			if (row[field]) {
				if (line?.status === "resolved") text = lineText(line);
				else if (line?.status === "unverified") text = __("Source line needs verification");
				else if (frm.is_new()) text = __("Source details are available after saving");
				else text = __("Source line unavailable");
			}
			if (picker?.canPick()) {
				const button = escape(row[field] ? text : __("Select Source Line"));
				return `<button type="button" class="btn btn-xs btn-default aki-source-row-picker" data-table="${picker.table}" data-field="${field}" data-row="${escape(row.name)}" title="${button}">${button}</button>`;
			}
			const detail = escape(text);
			const source = showDocument && line?.document ? documentText(line) + " · " : "";
			return `${source}<span class="text-break" title="${detail}">${detail}</span>`;
		};
	}

	function header(frm) {
		const [field, label] = headerFields[frm.doctype];
		const df = frm.get_docfield(field);
		if (!df) return;
		df.label = label;
		df.formatter = lineFormatter(frm, field, field, frm.doctype === "Quality Inspection");
		if (frm.doctype === "Stock Entry") {
			const order = frm.get_docfield("custom_sales_order");
			if (order) {
				order.formatter = () => {
					const line = lookup(frm, field, frm.doc, field);
					return line?.document ? documentText(line) : escape(frm.doc.custom_sales_order || "");
				};
			}
		}
	}

	function formatGrid(frm, table, bindings) {
		const grid = frm.fields_dict[table]?.grid;
		if (!grid) return;
		let formats = gridFormats.get(grid);
		if (!formats) {
			formats = new Map();
			for (const { field, group = table, showDocument, label = "Source Line", picker: getSource } of bindings) {
				const df = grid.get_docfield(field);
				if (!df) continue;
				const writable = getSource && !df.read_only && !df.mask;
				const picker = getSource && {table, field, getSource, canPick: () => writable
					&& frm.doc.docstatus === 0 && grid.is_editable?.() && frm.get_perm(df.permlevel || 0, "write")};
				const formatter = lineFormatter(frm, group, field, showDocument, picker);
				formats.set(field, {formatter, label, picker});
			}
			gridFormats.set(grid, formats);
			$(frm.wrapper).on("grid-row-render.akiSourceLines", (_event, row) => {
				if (row.grid !== grid) return;
				for (const [field, format] of formats) {
					const rowField = row.docfields?.find(df => df?.fieldname === field);
					const column = grid.user_defined_columns?.find(df => df?.fieldname === field);
					const changedRow = setFormat(rowField, format);
					const changedColumn = setFormat(column, format);
					if (changedRow || changedColumn) row.refresh_field(field);
				}
			});
		}
		for (const [field, format] of formats) {
			setFormat(grid.get_docfield(field), format);
			for (const row of frm.doc[table] || []) {
				// Expanded rows have their own field copies, including after pagination.
				setFormat(frappe.meta.docfield_copy[grid.doctype]?.[row.name]?.[field], format);
			}
			for (const column of grid.user_defined_columns || []) {
				if (column?.fieldname === field) setFormat(column, format);
			}
		}
	}

	function setFormat(df, { formatter, label, picker }) {
		if (!df || df.formatter === formatter) return false;
		df.label = label;
		df.formatter = formatter;
		if (picker) {
			df.read_only = 1;
			// Keep the selection button available on empty fields in the expanded editor.
			df.get_status ??= control => {
				const row = frappe.model.get_doc(control.doctype, control.docname);
				const status = frappe.perm.get_field_display_status(control.df, row, control.perm);
				const hideEmpty = Number(frappe.boot?.sysdefaults?.hide_empty_read_only_fields) && !control.only_input
					&& !row?.[df.fieldname] && !picker.canPick();
				return status === "Read" && hideEmpty ? "None" : status;
			};
		}
		return true;
	}

	function selectSource(frm, row, {table, field, getSource, canPick}) {
		const source = getSource(row);
		if (!source.item_code) {
			frappe.msgprint(__("Select an item code first."));
			return;
		}
		if (!source.source_doctype || !source.source_name || !frm.doc.company) {
			frappe.msgprint(__("Select the source document first."));
			return;
		}
		const parent = frm.doc;
		const form = {company: parent.company};
		const isCurrent = () => canPick() && frm.doc === parent && sameContext(parent, form)
			&& sameContext(getSource(row), source) && parent[table]?.includes(row);
		const dialog = new frappe.ui.Dialog({title: __("Select Source Line"), keep_grid_form_open: true, fields: [
			{fieldname: "text", fieldtype: "Data", label: __("Search by row, item code or name")},
			{fieldname: "options", fieldtype: "HTML"},
		]});
		const options = dialog.fields_dict.options.$wrapper;
		let request = 0;
		let start = 0;
		let choices = [];
		function button(label, action, extra = "") {
			return `<button type="button" class="btn btn-default btn-sm ${extra}" ${action}>${escape(label)}</button>`;
		}
		function actions(hasMore) {
			return `<div class="aki-source-picker-actions">${start > 0 ? button(__("Previous"), 'data-page="previous"') : ""}
				${hasMore ? button(__("Next"), 'data-page="next"') : ""}
				${row[field] ? button(__("Clear Source Line"), "data-clear-line") : ""}</div>`;
		}
		async function load() {
			if (!isCurrent()) return dialog.hide();
			const revision = ++request;
			choices = [];
			options.text(__("Loading..."));
			try {
				const result = await frappe.xcall(pickerMethod, {
					doctype: frm.doctype, ...form, ...source, docname: frm.is_new() ? null : parent.name,
					text: dialog.get_value("text") || "", start,
				});
				if (revision !== request) return;
				if (!isCurrent()) return dialog.hide();
				choices = result.rows;
				const results = choices.map((line, index) => `<div class="mb-1">${button(lineText(line), `data-option="${index}"`, "text-wrap text-left")}</div>`);
				options.html((results.join("") || escape(__("No matching source lines."))) + actions(result.has_more));
			} catch {
				if (revision === request && isCurrent()) {
					options.html(escape(__("Source line unavailable")) + actions(false));
				}
			}
		}
		function select(line) {
			if (!isCurrent()) return dialog.hide();
			if (line && line.item_code !== source.item_code) return;
			if (line) {
				pickedLines.set(row, { ...line, parent, form, source, status: "resolved" });
			} else pickedLines.delete(row);
			dialog.hide();
			return frappe.model.set_value(row.doctype, row.name, field, line?.name || "")
				.then(() => frm.fields_dict[table].grid.grid_rows_by_docname[row.name]?.refresh_field(field));
		}
		options.on("click", "[data-option]", event => {
			const line = choices[Number(event.currentTarget.dataset.option)];
			if (line) select(line);
		});
		options.on("click", "[data-clear-line]", () => select(null));
		options.on("click", "[data-page]", event => {
			start = Math.max(0, start + (event.currentTarget.dataset.page === "next" ? 20 : -20));
			load();
		});
		const search = frappe.utils.debounce(() => { start = 0; load(); }, 200);
		dialog.fields_dict.text.$input.on("input", () => { request++; choices = []; search(); });
		dialog.$wrapper.one("hide.bs.modal", () => { request++; search.cancel?.(); });
		dialog.show();
		load();
	}

	$(document).on("form-refresh.akiSourceLines", (_event, frm) => {
		if (headerFields[frm.doctype]) header(frm);
		for (const [table, bindings] of Object.entries(gridFields[frm.doctype] || {})) {
			formatGrid(frm, table, bindings);
		}
		if (!headerFields[frm.doctype] && !gridFields[frm.doctype]) return;
		if (installed.has(frm)) return;
		installed.add(frm);
		if (Object.values(gridFields[frm.doctype] || {}).some(bindings => bindings.some(binding => binding.picker))) {
			setupSourceUndo(frm);
		}
		frm.wrapper.addEventListener("click", event => {
			// A click on a source link should follow the link, even inside a read-only grid.
			if (event.target.closest?.(".aki-source-document")) event.stopPropagation();
			const button = event.target.closest?.(".aki-source-row-picker");
			if (!button) return;
			event.stopPropagation();
			const {table, field, row: name} = button.dataset;
			const grid = frm.fields_dict[table]?.grid;
			const picker = gridFormats.get(grid)?.get(field)?.picker;
			const row = frm.doc[table]?.find(candidate => candidate.name === name);
			if (row && picker?.canPick()) selectSource(frm, row, picker);
		}, true);
	});

	function setupSourceUndo(frm) {
		const history = frm.undo_manager;
		const applyChange = history?._apply_change;
		if (!applyChange) return;
		history._apply_change = function (change) {
			const source = change[sourceUndo];
			if (!source || source.doc !== frm.doc) return applyChange.call(this, change);
			const row = frappe.get_doc(change.doctype, change.docname);
			if (!row || !frm.doc[row.parentfield]?.includes(row)) return applyChange.call(this, change);
			const originalScope = source.getSource({...row, [change.fieldname]: change.old_value});
			const restoring = source.company === frm.doc.company && sameContext(originalScope, source.previous);
			const value = restoring ? source.value : "";
			if (restoring && source.picked) pickedLines.set(row, source.picked);
			else pickedLines.delete(row);
			const replay = {field: change.fieldname, value: change.old_value, line: value};
			replayedSources.set(row, replay);
			return frappe.model.set_value(row.doctype, row.name, {[change.fieldname]: change.old_value, [source.field]: value})
				.finally(() => {
					if (replayedSources.get(row) === replay) replayedSources.delete(row);
				});
		};
	}

	function clearSource(frm, cdt, cdn, changedField, field, getSource) {
		const row = frappe.get_doc(cdt, cdn);
		if (!row?.[field]) return;
		const replay = replayedSources.get(row);
		if (replay?.field === changedField && replay.value === row[changedField] && replay.line === row[field]) return;
		const change = frm.undo_manager?.undo_stack.at(-1);
		if (change?.is_child && change.doctype === cdt && change.docname === cdn && change.fieldname === changedField
			&& change.new_value === row[changedField] && !change[sourceUndo]) {
			// Frappe copies this entry to the opposite stack on Undo and Redo.
			change[sourceUndo] = {doc: frm.doc, company: frm.doc.company, field, value: row[field], getSource,
				previous: getSource({...row, [changedField]: change.old_value}), picked: pickedLines.get(row)};
		} else if (changedField === "item_code") {
			// Native document mapping can set the item and its source in one operation.
			return;
		}
		pickedLines.delete(row);
		return frappe.model.set_value(cdt, cdn, field, "");
	}
	frappe.ui.form.on("Material Request Source Detail", {
		source_doctype: (frm, cdt, cdn) => clearSource(frm, cdt, cdn, "source_doctype", "source_row", shortageSource),
		source_name: (frm, cdt, cdn) => clearSource(frm, cdt, cdn, "source_name", "source_row", shortageSource),
		item_code: (frm, cdt, cdn) => clearSource(frm, cdt, cdn, "item_code", "source_row", shortageSource),
	});
	for (const doctype of ["Sales Order Item", "Delivery Note Item"]) {
		frappe.ui.form.on(doctype, {
			material_request: (frm, cdt, cdn) => clearSource(frm, cdt, cdn, "material_request", "material_request_item", materialRequestSource),
			item_code: (frm, cdt, cdn) => clearSource(frm, cdt, cdn, "item_code", "material_request_item", materialRequestSource),
		});
	}

	for (const doctype of new Set([...Object.keys(headerFields), ...Object.keys(gridFields)])) {
		frappe.ui.form.on(doctype, {
			after_cancel(frm) {
				const { doc } = frm;
				// The Desk cancel response skips form onload.
				if (doc.docstatus !== 2 || doc.__onload?.aki_source_lines) return;
				const [header] = headerFields[doctype] || [];
				const hasRows = Object.entries(gridFields[doctype] || {}).some(([table, bindings]) =>
					doc[table]?.some(row => bindings.some(({field}) => row[field])));
				if (doc[header] || doc.custom_sales_order || hasRows) {
					return frm.reload_doc();
				}
			},
		});
	}

	frappe.aki_source_lines = { lineText };
})();
