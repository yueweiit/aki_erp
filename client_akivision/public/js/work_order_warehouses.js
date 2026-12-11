/* Show the quality state at the point where production chooses a warehouse. */
(() => {
	function schedule(frm) {
		clearTimeout(frm.aki_warehouse_timer);
		frm.aki_warehouse_timer = setTimeout(() => refresh(frm), 80);
	}

	function refresh(frm) {
		const doc = frm.doc;
		const names = [...new Set([doc.source_warehouse, doc.wip_warehouse,
			...(doc.required_items || []).map(row => row.source_warehouse),
			...(doc.operations || []).flatMap(op => [op.source_warehouse, op.wip_warehouse])].filter(Boolean))].sort();
		const key = JSON.stringify([doc.name, doc.company, names]);
		if (frm.aki_warehouse_feedback?.key !== key) {
			const feedback = {key, states: new Map()};
			frm.aki_warehouse_feedback = feedback;
			if (names.length && doc.company && frappe.model.can_read("Warehouse")) {
				load_states(frm, feedback, doc.company, names);
			}
		}
		render(frm);
	}

	async function load_states(frm, feedback, company, names) {
		try {
			await frappe.model.with_doctype("Warehouse");
			if (!frappe.meta.has_field("Warehouse", "custom_aki_stock_state")) return;
			const rows = await frappe.xcall("frappe.client.get_list", {
				doctype: "Warehouse", fields: ["name", "custom_aki_stock_state"],
				filters: {company, name: ["in", names]}, limit_page_length: names.length,
			});
			for (const wh of rows) feedback.states.set(wh.name, wh.custom_aki_stock_state || "Available");
		} catch {
			feedback.unavailable = true;
		}
		if (frm.aki_warehouse_feedback === feedback) render(frm);
	}

	function state_text(state) {
		if (state === "Quarantine") return __("Quarantine stock");
		if (state === "Rejected") return __("Rejected stock");
		if (state === "Available") return __("Available stock");
		return "";
	}

	function is_held(state) {
		return state === "Quarantine" || state === "Rejected";
	}

	function note(container, text, warning = false) {
		if (!container?.length) return;
		let label = container.children(".aki-work-warehouse-note");
		if (!text) {
			label.remove();
			return;
		}
		if (!label.length) label = $('<div class="aki-work-warehouse-note small"></div>').appendTo(container);
		label.text(text).toggleClass("text-warning", warning).toggleClass("text-muted", !warning);
	}

	// Match quality_release.work_order_sources and ERPNext's Job Card material mapping.
	function source_plan(doc) {
		const checks = new Map();
		const materials = new Map();
		function record(warehouse, field, owner, material) {
			if (!warehouse) return;
			checks.set(field + ":" + (owner?.idx || 0), {warehouse, field, owner});
			if (material) {
				if (!materials.has(material.idx)) materials.set(material.idx, new Set());
				materials.get(material.idx).add(warehouse);
			}
		}
		const rows = (doc.required_items || []).filter(row => flt(row.required_qty) > 0);
		const usesWip = !doc.skip_transfer || doc.from_wip_warehouse;
		const wip = usesWip && doc.wip_warehouse;
		if (wip && !doc.track_semi_finished_goods) record(wip, "wip");
		const operations = doc.operations || [];
		const byJobCard = doc.track_semi_finished_goods ||
			(operations.length && !doc.skip_transfer && doc.transfer_material_against === "Job Card");
		if (!byJobCard) {
			for (const row of rows) {
				if (doc.skip_transfer && wip) record(wip, "wip", null, row);
				else if (doc.skip_transfer || row.include_item_in_manufacturing) {
					record(row.source_warehouse || doc.source_warehouse, "material", row, row);
				}
			}
			return {checks, materials};
		}

		const byName = new Map();
		const byIndex = new Map();
		for (const op of operations) {
			if (!byName.has(op.operation)) byName.set(op.operation, []);
			byName.get(op.operation).push(op);
			byIndex.set(op.idx, op);
		}
		for (const row of rows) {
			const matches = new Set(row.operation ? byName.get(row.operation) : []);
			if (byIndex.has(row.operation_row_id)) matches.add(byIndex.get(row.operation_row_id));
			for (const op of matches) {
				const headerSource = [doc.source_warehouse, "header", null];
				const source = op.source_warehouse ? [op.source_warehouse, "op_source", op] : headerSource;
				let jobWip;
				if (usesWip) jobWip = wip ? [wip, "wip", null] : [op.wip_warehouse, "op_wip", op];
				else jobWip = doc.source_warehouse ? headerSource : source;
				const skipIssue = doc.track_semi_finished_goods && op.skip_material_transfer;
				if (!skipIssue) record(...jobWip);
				if (skipIssue && op.backflush_from_wip_warehouse) record(...jobWip, row);
				else if (source[0]) record(...source, row);
				else if (skipIssue && !row.source_warehouse) record(...jobWip, row);
				else record(row.source_warehouse, "material", row, row);
			}
		}
		return {checks, materials};
	}

	function held_message({warehouse, field, owner}) {
		if (field === "material") return __("Row {0} ({1}): {2} is held stock. Select an available source warehouse.", [owner.idx, owner.item_code, warehouse]);
		if (field === "wip") return __("WIP warehouse {0} holds restricted stock. Select an available warehouse.", [warehouse]);
		if (field === "header") return __("Job cards use the work order source warehouse {0}. Select an available source warehouse.", [warehouse]);
		if (field === "op_wip") return __("Operation {0} ({1}) uses WIP warehouse {2}. Select an available WIP warehouse.", [owner.idx, owner.operation, warehouse]);
		return __("Operation {0} ({1}) uses source warehouse {2}. Select an available source warehouse.", [owner.idx, owner.operation, warehouse]);
	}

	function render_row(gridRow, materials, states) {
		const sources = [...(materials.get(gridRow.doc.idx) || [])].filter(warehouse => states.has(warehouse));
		const labels = sources.map(warehouse => warehouse === gridRow.doc.source_warehouse
			? state_text(states.get(warehouse))
			: __("Used warehouse: {0} ({1})", [warehouse, state_text(states.get(warehouse))]));
		const warning = sources.some(warehouse => is_held(states.get(warehouse)));
		note(gridRow.columns?.source_warehouse, labels.join("\n"), warning);
		note(gridRow.grid_form?.fields_dict?.source_warehouse?.$wrapper, labels.join("\n"), warning);
	}

	function render(frm) {
		const {doc, fields_dict: fields} = frm;
		const {states, unavailable} = frm.aki_warehouse_feedback;
		const {checks, materials} = source_plan(doc);
		const wip = checks.has("wip:0") && doc.wip_warehouse;
		const shared = wip && wip === doc.fg_warehouse;
		const wipNotes = [state_text(states.get(wip))];
		if (shared) wipNotes.push(__("WIP and finished goods use the same warehouse. Check that it is shared on site."));
		note(fields.wip_warehouse?.$wrapper, wipNotes.filter(Boolean).join(" · "), Boolean(shared || is_held(states.get(wip))));
		const sources = [...checks.values()];
		const headerUsed = checks.has("header:0") || sources.some(({field, owner}) => field === "material" && !owner.source_warehouse);
		const headerState = states.get(doc.source_warehouse);
		note(fields.source_warehouse?.$wrapper, state_text(headerState), headerUsed && is_held(headerState));

		const grid = fields.required_items?.grid;
		grid?.grid_rows?.forEach(row => render_row(row, materials, states));
		const issues = sources.filter(check => is_held(states.get(check.warehouse))).map(held_message);
		if (unavailable) issues.push(__("Warehouse status could not be loaded. It will be checked on submission."));
		note(grid?.wrapper, issues.join("\n"), issues.length > 0);
	}

	frappe.ui.form.on("Work Order", {
		setup(frm) {
			$(frm.wrapper).on("grid-row-render.aki-work-warehouse", (_event, row) => {
				if (["required_items", "operations"].includes(row.grid.df.fieldname)) schedule(frm);
			});
		},
		refresh(frm) {
			frm.aki_warehouse_feedback = null;
			schedule(frm);
		},
		company: schedule, source_warehouse: schedule, wip_warehouse: schedule,
		fg_warehouse: schedule, bom_no: schedule, skip_transfer: schedule, from_wip_warehouse: schedule,
		transfer_material_against: schedule, track_semi_finished_goods: schedule,
	});
	frappe.ui.form.on("Work Order Item", {
		source_warehouse: schedule, required_qty: schedule, include_item_in_manufacturing: schedule,
		operation: schedule, operation_row_id: schedule, required_items_move: schedule,
		required_items_add: schedule, required_items_remove: schedule, form_render: schedule,
	});
	frappe.ui.form.on("Work Order Operation", {
		operation: schedule, source_warehouse: schedule, wip_warehouse: schedule,
		skip_material_transfer: schedule, backflush_from_wip_warehouse: schedule,
		operations_add: schedule, operations_remove: schedule, operations_move: schedule,
	});
})();
