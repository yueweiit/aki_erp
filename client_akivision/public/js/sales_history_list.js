(function () {
	const history = client_akivision.sales_history;

	function setup(listview) {
		if (listview.view_name !== "List" || listview._aki_sales_history_scope) return;
		const {wrapper} = listview.page;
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
			if (source) mount_scope(listview);
		}

		function check_on_show(event) {
			if (event.target === wrapper[0]) check_source();
		}

		wrapper.on("show.akiSalesHistoryLookup", check_on_show);
		check_source();
	}

	function mount_scope(listview) {
		const {page} = listview;
		const page_element = page.wrapper[0];
		const scope = $("<label>", {class: "aki-sales-history-scope d-inline-flex align-items-center m-2"});
		$("<span>", {class: "mr-2 text-nowrap", text: __("Sales data scope")}).appendTo(scope);
		const select = $("<select>", {class: "form-control input-xs"}).appendTo(scope);
		$("<option>", {value: "current", text: __("Current sales records")}).appendTo(select);
		$("<option>", {value: "history", text: __("Archived sales records")}).appendTo(select);
		scope.prependTo(page.page_form);

		const panel = $("<section>", {
			class: "aki-sales-history-panel p-3",
			"aria-label": __("Historical sales records"),
		}).hide().insertAfter(listview.$frappe_list);
		let history_request;

		function resize_current_list() {
			if (listview.$frappe_list.is(":visible")) listview.set_result_height();
		}

		function suppress_list_shortcut(event) {
			if (event.target !== document.body && !page_element.contains(event.target)) return;
			const keys = frappe.ui.keys;
			const handlers = keys.handlers[keys.get_key(event)];
			// Frappe dispatches the list shortcuts on window, even with its toolbar hidden.
			if (handlers?.some((handler) => handler.page === page)) event.stopPropagation();
		}

		function show_current() {
			history_request?.abort();
			history_request = null;
			document.removeEventListener("keydown", suppress_list_shortcut);
			select.val("current");
			page.wrapper.removeClass("aki-sales-history-active");
			panel.empty().hide();
			resize_current_list();
		}

		async function show_history() {
			history_request?.abort();
			history_request = new AbortController();
			const {signal} = history_request;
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
					frappe.show_alert(__("Historical records are unavailable for this import task."));
					return;
				}
				if (source.archived) {
					panel.empty();
					return history.mount(panel, {task: source.data_import, signal});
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

		select.on("change", () => select.val() === "history" ? show_history() : show_current());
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
