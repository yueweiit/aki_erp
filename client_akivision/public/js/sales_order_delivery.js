const salesOrderPersonDefaults = new WeakMap();

frappe.ui.form.on("Sales Order", {
	setup(frm) {
		frm.set_query("custom_sales_person", () => ({
			filters: { enabled: 1, is_group: 0 },
		}));

		const setup_queries = frm.cscript.setup_queries;
		if (typeof setup_queries !== "function") return;

		// Extend the item's query after the selling controller configures the grid.
		frm.cscript.setup_queries = function (...args) {
			const result = setup_queries.apply(this, args);
			const get_item_query = frm.fields_dict.items?.grid?.get_field("item_code")?.get_query;
			if (typeof get_item_query === "function") {
				frm.set_query("item_code", "items", (...query_args) => {
					const query = get_item_query(...query_args);
					if (query?.query === "erpnext.controllers.queries.item_query") {
						return { ...query, query: "client_akivision.utils.sales_order_entry.search_sales_order_items" };
					}
					return query;
				});
			}
			return result;
		};
	},
	async onload(frm) {
		(frm.doc.items || []).forEach(set_new_source_amount_status);
		set_sales_order_period(frm);
		hide_sales_order_import_status(frm);
		if (!frm.doc.custom_sales_person) await set_customer_sales_person(frm);
	},
	transaction_date(frm) {
		set_sales_order_period(frm);
	},

	async customer(frm) {
		await Promise.all([set_customer_code(frm), set_customer_sales_person(frm)]);
	},

	custom_sales_person(frm) {
		const doc = frm.doc;
		const state = sales_order_person_state(doc);
		if (state.writing?.value === (doc.custom_sales_person || "")) return;
		state.request++;
		if (doc.custom_aki_default_sales_person) {
			doc.custom_aki_default_sales_person = "";
			frm.dirty();
		}
		if (!doc.custom_sales_person) return set_customer_sales_person(frm);
	},

	refresh(frm) {
		apply_sales_order_header_layout(frm);
		label_sales_order_item_import(frm);
		balance_sales_order_cost_layout(frm);
		apply_tax_inclusive_sales_pricing(frm);
		hide_sales_order_import_status(frm);
		frm.set_df_property("custom_excel_customer_code", "hidden", 0);
		frm.set_df_property("custom_excel_customer_code", "read_only", 1);
		frm.toggle_display("custom_excel_customer_code", true);

		frm.add_custom_button(
			__("重新生成备货草稿"),
			() => recalculate_fulfilment(frm),
			__("Create"),
		);
		if (!frm.is_new() && can_view_sales_order_finance()) {
			frm.add_custom_button(__("刷新成本与毛利"), () => {
				frappe.call({
					method: "client_akivision.utils.sales_order_production_cost.refresh_sales_order_cost",
					args: { sales_order: frm.doc.name }, freeze: true,
					freeze_message: __("正在按实际库存凭证重算成本..."),
				}).then(() => frm.reload_doc());
			}, __("查看"));
			frm.add_custom_button(__("生产成本与毛利报表"), () => {
				frappe.set_route("query-report", "Sales Order Production Cost and Margin", { sales_order: frm.doc.name });
			}, __("查看"));
		}

		if (!can_use_simple_delivery(frm)) return;

		frm.add_custom_button(
			__("一键创建销售送货单"),
			() => create_simple_delivery_note(frm),
			__("Create"),
		);
	},
	taxes_and_charges(frm) {
		apply_tax_inclusive_sales_pricing(frm);
	},
});

function label_sales_order_item_import(frm) {
	// Keep the native grid handlers. The grid replaces rows from CSV, it never attaches files.
	const wrapper = frm.fields_dict.items?.grid?.wrapper;
	if (!wrapper) return;
	$(wrapper).find(".grid-download").text(__("Download Items Template (CSV)"));
	$(wrapper).find(".grid-upload").text(__("Import Items (CSV)"))
		.attr("title", __("Importing a CSV replaces the item rows. Attach contracts and PDFs to the saved order."));
}

function apply_sales_order_header_layout(frm) {
	const section = frm.fields_dict.company?.$wrapper.closest(".form-section");
	if (!section?.length) return;
	if (!document.getElementById("akv-sales-order-header-style")) {
		$(`<style id="akv-sales-order-header-style">
			.akv-so-header { container: akv-so-header / inline-size; }
			.akv-so-header .section-body > .form-column { flex:0 0 100%; max-width:100%; }
			.akv-so-header .akv-so-header-grid { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); gap:0 24px; width:100%; align-items:start; }
			.akv-so-header .akv-so-header-grid > :is(.frappe-control, .akv-so-settlement) { width:100%; min-width:0; margin-bottom:16px; }
			.akv-so-header .akv-so-header-grid .control-input,
			.akv-so-header .akv-so-header-grid .control-value { width:100%; max-width:none; }
			.akv-so-header .akv-so-header-options { grid-column:1 / -1; display:flex; flex-wrap:wrap; align-items:start; gap:8px 28px; margin-bottom:12px; }
			.akv-so-header :is(.akv-so-header-options, .akv-so-settlement) > .frappe-control { margin-bottom:0; }
			.akv-so-header :is(.akv-so-header-options, .akv-so-settlement):not(:has(> .frappe-control:not(.hide, .hidden, .hide-control, .akv-so-override-inactive, [hidden]))) { display:none; }
			.akv-so-header .akv-so-settlement-override { color:var(--text-muted); margin-top:4px; }
			.akv-so-header .akv-so-settlement-override .checkbox > label > :is(.input-area, .disp-area),
			.akv-so-header .akv-so-settlement-override.akv-so-override-inactive { display:none; }
			@container akv-so-header (max-width:959px) { .akv-so-header .akv-so-header-grid { grid-template-columns:repeat(2,minmax(0,1fr)); } }
			@container akv-so-header (max-width:639px) { .akv-so-header .akv-so-header-grid { grid-template-columns:minmax(0,1fr); } }
		</style>`).appendTo(document.head);
	}
	section.addClass("akv-so-header");
	const forms = section.find(".section-body > .form-column > form");
	const target = forms.first().addClass("akv-so-header-grid");
	if (!target.length) return;
	// Reuse native controls so queries, validation and dependency rules remain active.
	forms.slice(1).each((_, form) => $(form).children(".frappe-control").appendTo(target));
	forms.slice(1).parent().hide();
	const settlement = frm.fields_dict.custom_china_settlement_mode;
	const settlement_section = settlement?.$wrapper.closest(".form-section");
	if (settlement_section?.length && settlement_section[0] !== section[0]) {
		settlement_section.find(".section-body > .form-column > form > .frappe-control").appendTo(target);
		settlement_section.hide();
	}
	const options = header_group(target, "akv-so-header-options");
	for (const name of ["custom_is_high_tech_revenue", "is_subcontracted"]) {
		move_header_control(frm.fields_dict[name], options);
	}
	let settlement_group;
	if (settlement) {
		settlement_group = header_group(target, "akv-so-settlement");
		move_header_control(settlement, settlement_group);
		const override = frm.fields_dict.custom_china_settlement_override;
		move_header_control(override, settlement_group);
		override?.$wrapper.addClass("akv-so-settlement-override")
			.toggleClass("akv-so-override-inactive", !cint(frm.doc.custom_china_settlement_override));
	}
	// Support sites whose saved field order still places the customer PO in More Info.
	move_header_control(frm.fields_dict.po_no, target);
	const order = [
		"company", "order_type", "naming_series", "customer", "po_no", "custom_sales_person",
		"transaction_date", "custom_excel_year", "custom_excel_month", "delivery_date",
	];
	const fields = order.map(name => frm.fields_dict[name]?.wrapper).filter(wrapper => wrapper?.parentNode === target[0]);
	const extras = target.children(".frappe-control").get().filter(wrapper => !fields.includes(wrapper));
	const blocks = [...fields, settlement_group?.[0], ...extras, options[0]].filter(Boolean);
	blocks.forEach((wrapper, index) => {
		const current = target[0].children[index];
		if (current !== wrapper) target[0].insertBefore(wrapper, current || null);
	});
	sync_sales_order_header_navigation(frm, target);
}

function header_group(target, class_name) {
	const group = target.children(`.${class_name}`);
	return group.length ? group : $("<div>").addClass(class_name).appendTo(target);
}

function move_header_control(field, target) {
	if (field?.wrapper && field.wrapper.parentNode !== target[0]) field.$wrapper.appendTo(target);
}

function sync_sales_order_header_navigation(frm, target) {
	const anchor = frm.fields_dict.company;
	if (!anchor?.section) return;
	const controls = target.find(".frappe-control").get()
		.map(wrapper => wrapper.fieldobj).filter(field => field && frm.fields_dict[field.df.fieldname] === field);
	for (const field of controls) {
		field.parent = field.wrapper.parentNode;
		const old_section = field.section;
		if (old_section !== anchor.section) {
			const index = old_section?.fields_list.indexOf(field) ?? -1;
			if (index !== -1) old_section.fields_list.splice(index, 1);
			if (old_section?.fields_dict[field.df.fieldname] === field) delete old_section.fields_dict[field.df.fieldname];
			anchor.section.add_field(field);
		}
		field.tab = anchor.tab;
	}
	// Frappe uses these lists for Tab navigation and locating fields in hidden tabs.
	const ordered = new Set(controls);
	for (const list of [frm.layout?.fields_list, anchor.section.fields_list]) {
		const index = list?.findIndex(field => ordered.has(field)) ?? -1;
		if (index === -1) continue;
		const remaining = list.slice(index).filter(field => !ordered.has(field));
		list.splice(index, list.length - index, ...controls, ...remaining);
	}
}

function balance_sales_order_cost_layout(frm) {
		if (!can_view_sales_order_finance()) {
			frm.toggle_display("custom_production_cost_section", false);
			return;
		}
		const section = frm.fields_dict.custom_order_loss_rate?.$wrapper.closest(".form-section");
		if (!section?.length) return;
		const body = section.find(".section-body").first();
		if (!body.length) return;
		let grid = body.children(".aki-order-cost-grid");
		if (!grid.length) grid = $('<div class="aki-order-cost-grid"></div>').appendTo(body);
		const fields = [
			"custom_order_loss_rate", "custom_enable_production_cost", null,
			"custom_material_cost", "custom_auxiliary_material_cost", "custom_labor_cost",
			"custom_manufacturing_overhead", "custom_normal_loss_cost", "custom_abnormal_loss_cost",
			"custom_scrap_recovery", "custom_production_cost", "custom_delivered_cost",
			"custom_recognized_revenue", "custom_gross_profit", "custom_gross_margin",
			"custom_cost_last_updated",
		];
		grid.children(".aki-order-cost-spacer").remove();
		fields.forEach((fieldname) => {
			if (!fieldname) return $('<div class="aki-order-cost-spacer" aria-hidden="true"></div>').appendTo(grid);
			const control = frm.fields_dict[fieldname];
			// Move existing controls only; retain their permission and read-only state.
			if (control?.$wrapper) control.$wrapper.appendTo(grid);
		});
}

function can_view_sales_order_finance() {
	return frappe.user_roles.some(role => ["Accounts User", "Accounts Manager", "China Finance User", "China Finance Manager", "China Finance Auditor", "Sales Order Finance Reader", "Sales Order Finance Editor", "System Manager"].includes(role));
}

function set_new_source_amount_status(row) {
	if (row.__islocal && !row.custom_excel_order_amount && row.custom_aki_source_amount_status === "Unverified") {
		row.custom_aki_source_amount_status = "Not Provided";
	}
}

frappe.ui.form.on("Sales Order Item", {
	items_add(_frm, cdt, cdn) {
		set_new_source_amount_status(frappe.get_doc(cdt, cdn));
	},
});

frappe.ui.form.on("Sales Taxes and Charges", {
	rate(frm) {
		apply_tax_inclusive_sales_pricing(frm);
	},
	charge_type(frm) {
		apply_tax_inclusive_sales_pricing(frm);
	},
});

function apply_tax_inclusive_sales_pricing(frm) {
	let changed = false;
	(frm.doc.taxes || []).forEach((row) => {
		if (row.charge_type === "On Net Total" && flt(row.rate) === 13
			&& !row.included_in_print_rate) {
			frappe.model.set_value(row.doctype, row.name, "included_in_print_rate", 1);
			changed = true;
		}
	});
	if (changed && frm.cscript?.calculate_taxes_and_totals) {
		frm.cscript.calculate_taxes_and_totals();
	}
}

function hide_sales_order_import_status(frm) {
	// Keep the field and its historical/imported value intact; hide only the
	// form control as requested.  List/report/API visibility is unchanged.
	if (!frm?.fields_dict?.custom_excel_import_status) return;
	frm.set_df_property("custom_excel_import_status", "hidden", 1);
	frm.toggle_display("custom_excel_import_status", false);
}

if (!window.__client_akivision_auto_fulfilment_notice_loaded) {
	window.__client_akivision_auto_fulfilment_notice_loaded = true;
	frappe.realtime.on("sales_order_auto_fulfilment_complete", (data) => {
		const message = data?.message || data || {};
		const lines = [];
		if (message.delivery_note) {
			lines.push(__("已生成草稿销售送货单：{0}").format(
				`<a href="/app/delivery-note/${encodeURIComponent(message.delivery_note)}">${frappe.utils.escape_html(message.delivery_note)}</a>`
			));
		}
		(message.work_orders || []).forEach((name) => {
			lines.push(__("已生成草稿生产工单：{0}").format(
				`<a href="/app/work-order/${encodeURIComponent(name)}">${frappe.utils.escape_html(name)}</a>`
			));
		});
		(message.issues || []).forEach((issue) => lines.push(issue));
		const draftCount = (message.delivery_note ? 1 : 0) + (message.work_orders || []).length;
		if (draftCount) {
			frappe.show_alert({
				message: __("已新增 {0} 个草稿单据，等待人工核对并提交。", [draftCount]),
				indicator: "green",
			}, 8);
		} else if (message.issues?.length) {
			frappe.show_alert({
				message: __("备货计划未生成草稿，请查看处理结果。"),
				indicator: "orange",
			}, 8);
		}
		if (!lines.length) return;
		frappe.msgprint({
			title: draftCount ? __("新增草稿已生成") : __("备货计划处理结果"),
			message: lines.join("<br>"),
			indicator: message.work_orders?.length ? "orange" : "green",
		});
		window.clientAkivisionRefreshAutoFulfilmentBadges?.();
	});
}

function recalculate_fulfilment(frm) {
	frappe.call({
		method: "client_akivision.utils.sales_order_auto_fulfilment.recalculate_sales_order_fulfilment",
		args: { sales_order: frm.doc.name },
		freeze: true,
		freeze_message: __("正在重新生成备货草稿..."),
	}).then(() => {
		frappe.show_alert({
			message: __("已加入备货计划队列，草稿生成后会弹窗提示。"),
			indicator: "blue",
		}, 6);
	});
}

async function set_customer_code(frm) {
	frm.toggle_display("custom_excel_customer_code", true);

	const customer = frm.doc.customer;
	if (!customer) {
		await frm.set_value("custom_excel_customer_code", "");
		return;
	}

	const response = await frappe.db.get_value(
		"Customer",
		customer,
		"custom_customer_code",
	);
	if (frm.doc.customer !== customer) return;

	await frm.set_value(
		"custom_excel_customer_code",
		response.message?.custom_customer_code || "",
	);
}

function set_sales_order_period(frm) {
	if (!frm || !frm.doc || !frm.doc.transaction_date) return;

	const date = frappe.datetime.str_to_obj(frm.doc.transaction_date);
	if (!date) return;

	frm.set_value("custom_excel_year", date.getFullYear());
	frm.set_value("custom_excel_month", date.getMonth() + 1);
}

function sales_order_person_state(doc) {
	if (!salesOrderPersonDefaults.has(doc)) {
		salesOrderPersonDefaults.set(doc, { request: 0 });
	}
	return salesOrderPersonDefaults.get(doc);
}

function has_manual_sales_order_person(doc) {
	return Boolean(doc.custom_sales_person && doc.custom_sales_person !== doc.custom_aki_default_sales_person);
}

async function write_sales_order_person_default(frm, state, value) {
	const doc = frm.doc;
	if ((doc.custom_sales_person || "") === value && (doc.custom_aki_default_sales_person || "") === value) return;
	const write = { value };
	state.writing = write;
	try {
		// Keep the hidden default in sync before the visible field triggers its change handler.
		doc.custom_aki_default_sales_person = value;
		await frm.set_value("custom_sales_person", value);
	} finally {
		if (state.writing === write) delete state.writing;
	}
}

async function set_customer_sales_person(frm) {
	const doc = frm.doc;
	if (doc.docstatus !== 0 || (!frm.is_new() && !frm.has_perm("write"))) return;
	if (has_manual_sales_order_person(doc)) return;
	const state = sales_order_person_state(doc);
	const customer = doc.customer || "";
	const request = ++state.request;
	const current = () => frm.doc === doc && doc.docstatus === 0
		&& (doc.customer || "") === customer && state.request === request && !has_manual_sales_order_person(doc);

	// An immediate save must resolve the current customer on the server, even
	// if the browser has not received the replacement for an earlier default.
	await write_sales_order_person_default(frm, state, "");
	if (!current()) return;
	const response = await frappe.call({
		method: "client_akivision.utils.sales_order_fields.get_customer_default_sales_person",
		args: { customer, fallback_to_current_user: 1 },
	}).catch(() => null);
	if (!response || !current()) return;
	if (response.message) {
		await write_sales_order_person_default(frm, state, response.message);
	} else if (customer) {
		frappe.show_alert({ message: __("Select a Business Person for this Sales Order."), indicator: "orange" });
	}
}

function can_use_simple_delivery(frm) {
	if (frm.is_new() || frm.doc.docstatus !== 1) return false;
	if (["Closed", "On Hold"].includes(frm.doc.status)) return false;
	if (frm.doc.is_subcontracted || frm.doc.skip_delivery_note) return false;
	if (flt(frm.doc.per_delivered) >= 100) return false;
	if (!frappe.model.can_create("Delivery Note")) return false;

	return (frm.doc.items || []).some(
		(item) => item.delivered_by_supplier === 0 && flt(item.qty) > flt(item.delivered_qty),
	);
}

function create_simple_delivery_note(frm) {
	if (frm.doc.__unsaved) {
		frappe.throw(
			__("You have unsaved changes in this form. Please save before you continue."),
		);
	}

	frappe.model.open_mapped_doc({
		method: "client_akivision.utils.sales_order_delivery.make_simple_delivery_note",
		frm,
		freeze: true,
		freeze_message: __("Creating Delivery Note ..."),
	});
}
