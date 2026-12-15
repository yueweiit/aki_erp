(function () {
	const history = client_akivision.sales_history;

	function setup(listview) {
		if (listview.view_name !== "List" || listview._aki_sales_history_scope) return;
		const {wrapper} = listview.page;
		const linked_filters = Boolean(window.location.search || Object.keys(frappe.route_options || {}).length);
		const eligibility = {retry: check_source};
		listview._aki_sales_history_scope = eligibility;
		let checking = false;

		async function check_source() {
			if (checking) return;
			checking = true;
			let source;
			try {
				source = await history.get_list_source(listview.doctype);
			} catch {
				// Keep the regular list usable and retry on its next refresh or show.
				return;
			} finally {
				checking = false;
			}
			eligibility.retry = null;
			wrapper.off("show.akiSalesHistoryLookup", check_on_show);
			if (source?.archived && listview.doctype === "Sales Order" && client_akivision.unified_sales_orders) {
				client_akivision.unified_sales_orders.mount(listview, linked_filters, list_shortcut_guard(listview.page));
			} else if (source) {
				mount_scope(listview);
			}
		}

		function check_on_show(event) {
			if (event.target === wrapper[0]) check_source();
		}

		wrapper.on("show.akiSalesHistoryLookup", check_on_show);
		check_source();
	}

	function list_shortcut_guard(page) {
		return (event) => {
			if (event.target !== document.body && !page.wrapper[0].contains(event.target)) return;
			const keys = frappe.ui.keys;
			const handlers = keys.handlers[keys.get_key(event)];
			// Frappe dispatches list shortcuts on window even with the toolbar hidden.
			if (handlers?.some(handler => handler.page === page)) event.stopPropagation();
		};
	}

	function mount_scope(listview) {
		const {page} = listview;
		const page_element = page.wrapper[0];
		const id = "aki-sales-history-" + frappe.dom.get_unique_id();
		const current_id = listview.$frappe_list.attr("id") || id + "-list";
		const scope = $("<div>", {
			class: "aki-sales-history-scope", role: "tablist", "aria-label": __("Sales data scope"),
		}).insertBefore(page.page_form);
		const make_tab = (name, label, controls) => $("<button>", {
			type: "button", role: "tab", id: id + "-" + name, "aria-controls": controls, text: label,
		}).appendTo(scope);
		const current_tab = make_tab("current", __("Current sales records"), current_id);
		const history_tab = make_tab("history", __("Archived sales records"), id + "-panel");
		listview.$frappe_list.attr({id: current_id, role: "tabpanel", "aria-labelledby": current_tab.attr("id")});
		const panel = $("<section>", {
			class: "aki-sales-history-panel", id: id + "-panel",
			role: "tabpanel", "aria-labelledby": history_tab.attr("id"),
		}).hide().insertAfter(listview.$frappe_list);
		let history_request;
		const suppress_list_shortcut = list_shortcut_guard(page);

		function select_tab(active) {
			for (const tab of [current_tab, history_tab]) {
				tab.attr({"aria-selected": String(tab === active), tabindex: tab === active ? 0 : -1});
			}
		}

		function resize_current_list() {
			if (listview.$frappe_list.is(":visible")) listview.set_result_height();
		}

		function show_current() {
			history_request?.abort();
			history_request = null;
			document.removeEventListener("keydown", suppress_list_shortcut);
			select_tab(current_tab);
			page.wrapper.removeClass("aki-sales-history-active");
			panel.empty().hide();
			resize_current_list();
		}

		async function show_history() {
			history_request?.abort();
			history_request = new AbortController();
			const {signal} = history_request;
			select_tab(history_tab);
			page.wrapper.addClass("aki-sales-history-active");
			document.addEventListener("keydown", suppress_list_shortcut);
			panel.empty().show();
			const status = $("<p>", {role: "status", text: __("Loading historical records...")}).appendTo(panel);

			try {
				const source = await history.get_list_source(listview.doctype, signal);
				if (signal.aborted) return;
				if (!source) {
					show_current();
					scope.remove();
					panel.remove();
					page.wrapper.off(".akiSalesHistory");
					listview.$frappe_list.removeAttr("role aria-labelledby");
					frappe.show_alert(__("Historical records are unavailable for this import task."));
					return;
				}
				if (source.archived) {
					panel.empty();
					return history.mount(panel, {task: source.data_import, doctype: listview.doctype, signal});
				}

				status.text(__("Historical workbook not archived yet"));
				if (source.can_archive) {
					$("<button>", {
						type: "button", class: "btn btn-default btn-sm", text: __("Open import task"),
					}).on("click", () => frappe.set_route("Form", "Data Import", source.data_import)).appendTo(panel);
				}
			} catch {
				if (signal.aborted) return;
				status.text(__("The historical records could not be loaded. Try again."));
				$("<button>", {
					type: "button", class: "btn btn-default btn-sm", text: __("Retry"),
				}).on("click", show_history).appendTo(panel);
			}
		}

		select_tab(current_tab);
		current_tab.on("click", () => { if (history_request) show_current(); });
		history_tab.on("click", () => { if (!history_request) show_history(); });
		scope.on("keydown", '[role="tab"]', (event) => {
			let tab;
			if (event.key === "Home") tab = current_tab;
			else if (event.key === "End") tab = history_tab;
			else if (["ArrowLeft", "ArrowRight"].includes(event.key)) {
				tab = event.currentTarget === current_tab[0] ? history_tab : current_tab;
			} else return;
			event.preventDefault();
			event.stopPropagation();
			tab.trigger("focus").trigger("click");
		});
		page.wrapper.on("hide.akiSalesHistory", (event) => {
			if (event.target === page_element) show_current();
		});
		page.wrapper.on("show.akiSalesHistory", (event) => {
			if (event.target === page_element) resize_current_list();
		});
		resize_current_list();
	}

	for (const doctype of ["Sales Order", "Delivery Note"]) {
		const settings = frappe.listview_settings[doctype];
		if (!settings || settings._aki_sales_history_onload) continue;
		settings._aki_sales_history_onload = true;
		const onload = settings.onload;
		const refresh = settings.refresh;
		settings.onload = function (listview) {
			onload?.call(this, listview);
			setup(listview);
		};
		settings.refresh = function (listview) {
			refresh?.call(this, listview);
			listview._aki_sales_history_scope?.retry?.();
		};
	}
})();
