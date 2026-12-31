(function () {
	const PAGE_SIZES = [20, 100, 500];
	const COUNT_LIMIT = 1001;

	// Keep row reads and Report Builder exports in the same order.
	function page_order(view, args) {
		const sort = view.sort_selector;
		if (!sort || view.meta?.is_virtual) return;
		const column = frappe.model.get_full_column_name;
		if (args.aggregate_function && args.group_by) {
			args.order_by += ", " + args.group_by + " asc";
			return;
		}
		if (
			view.view_name === "File" &&
			(sort.sort_by === "file_name" || frappe.views.FileView?.grid_view)
		) {
			args.order_by = column("is_folder", "File") + " desc, " + sort.get_sql_string();
		}
		if (["creation", "modified"].includes(sort.sort_by)) {
			args.order_by += ", " + column("name", view.doctype) + " " + sort.sort_order;
		}
		if (view.view_name === "Report") {
			for (const child of view.get_unique_cdt_in_view()) {
				args.order_by += ", " + column("name", child) + " asc";
			}
		}
	}

	function list_call(view) {
		const call = view.get_call_args();
		page_order(view, call.args);
		return call;
	}

	function page_response(response, size) {
		const data = response.message;
		if (Array.isArray(data)) return { ...response, message: data.slice(0, size) };
		if (!data?.values) return response;
		return { ...response, message: { ...data, values: data.values.slice(0, size) } };
	}

	function visible_pages(page, last, has_next) {
		const pages = new Set([1, page]);
		if (last !== null) pages.add(last);
		const end = last === null ? page + Number(has_next) : last;
		const start = Math.max(1, Math.min(page - 1, end - 3));
		for (let i = start; i <= Math.min(end, Math.max(4, page + 1)); i++) pages.add(i);
		return [...pages].sort((a, b) => a - b);
	}

	function rows_in(response) {
		const data = response.message;
		return (Array.isArray(data) ? data : data?.values)?.length || 0;
	}

	function is_active(view) {
		// FileView removes the last segment from the router's array while building
		// breadcrumbs. Its active Desk page still identifies the exact folder.
		const route = frappe.get_route_str();
		if (view.view_name === "File") {
			const parent_folder = view.page_name.slice(0, view.page_name.lastIndexOf("/"));
			return (
				frappe.container?.page === view.parent &&
				(route === view.page_name || route === parent_folder)
			);
		}
		return route === view.page_name;
	}

	// Frappe's save builds a whole DocType settings snapshot from the last response.
	// In particular, ListView.before_render writes last_view and List separately.
	function order_settings_writes(settings) {
		const save = settings.save;
		const pending = new Map();
		settings.save = function (doctype, key, value) {
			const previous = pending.get(doctype);
			// A caller may continue editing its filters or columns while the save waits.
			if (previous && value && typeof value === "object") {
				value = JSON.parse(JSON.stringify(value));
			}
			const write = () => save.call(this, doctype, key, value);
			const result = previous ? previous.then(write, write) : write();
			const tail = Promise.resolve(result);
			pending.set(doctype, tail);
			const finished = () => {
				if (pending.get(doctype) === tail) pending.delete(doctype);
			};
			tail.then(finished, finished);
			return result;
		};
	}

	class PagerControls {
		get last_page() {
			return this.total === null ? null : Math.max(1, Math.ceil(this.total / this.size));
		}

		feedback(message = "") {
			this.$feedback.text(message).prop("hidden", !message);
		}

		go(value) {
			if (this.end === undefined || (this.request && this.request.size !== this.size)) {
				return this.request?.promise;
			}
			const page = Number(value);
			if (
				!/^\d+$/.test(String(value).trim()) ||
				page < 1 ||
				!Number.isSafeInteger(page * this.size) ||
				(this.last_page !== null && page > this.last_page)
			) {
				this.feedback(
					this.last_page === null
						? __("Enter a positive page number.")
						: __("Enter a page number from 1 to {0}.", [this.last_page])
				);
				return;
			}
			return this.load({ page });
		}

		mount_controls(container) {
			this.footer = $(`<nav class="list-paging-area aki-list-pager">
				<div class="aki-page-info">
					<span class="aki-page-range" aria-live="polite"></span>
					<button type="button" class="aki-page-total btn btn-link btn-sm"></button>
				</div>
				<label class="aki-page-size"><span></span><select class="input-xs"></select></label>
				<div class="aki-page-nav">
					<button type="button" class="btn btn-default btn-sm aki-page-prev">&#8249;</button>
					<span class="aki-page-numbers"></span>
					<button type="button" class="btn btn-default btn-sm aki-page-current" aria-expanded="false"></button>
					<button type="button" class="btn btn-default btn-sm aki-page-next">&#8250;</button>
				</div>
				<form class="aki-page-jump">
					<label><span></span><input type="text" inputmode="numeric" autocomplete="off"></label>
					<button type="submit" class="btn btn-default btn-sm"></button>
				</form>
				<span class="aki-page-feedback" role="status" hidden></span>
			</nav>`).attr("aria-label", __("List pagination"));
			container.addClass("aki-paged-list").append(this.footer);
			const find = (selector) => this.footer.find(selector);
			this.$feedback = find(".aki-page-feedback");
			this.$range = find(".aki-page-range");
			this.$total = find(".aki-page-total")
				.text(__("View total"))
				.on("click", () => this.count?.(true));
			find(".aki-page-size span").text(__("Per page", null, "List pagination"));
			this.$size = find("select");
			for (const size of PAGE_SIZES) this.$size.append($("<option>").val(size).text(size));
			this.$size.on("change", () => this.load({ size: Number(this.$size.val()) }));

			this.$nav = find(".aki-page-nav");
			this.$numbers = find(".aki-page-numbers").on("click", "[data-page]", (event) =>
				this.go(event.currentTarget.dataset.page)
			);
			this.$prev = find(".aki-page-prev")
				.attr("aria-label", __("Previous page", null, "List pagination"))
				.on("click", () => this.go((this.request?.page ?? this.page) - 1));
			this.$next = find(".aki-page-next")
				.attr("aria-label", __("Next page", null, "List pagination"))
				.on("click", () => this.go((this.request?.page ?? this.page) + 1));
			this.$current = find(".aki-page-current")
				.attr("title", __("Jump to page"))
				.on("click", () => {
					this.footer.addClass("aki-jump-open");
					this.$current.attr("aria-expanded", "true");
					this.$jump.trigger("focus").trigger("select");
				});
			this.$form = find(".aki-page-jump").on("submit", (event) => {
				event.preventDefault();
				this.go(this.$jump.val());
			});
			find(".aki-page-jump label span").text(__("Jump to page"));
			find("[type=submit]").text(__("Go", null, "List pagination"));
			this.$jump = find("input").on("keydown", (event) => {
				if (event.key === "Escape") {
					this.footer.removeClass("aki-jump-open");
					this.$current.attr("aria-expanded", "false").trigger("focus");
				}
			});
		}

		draw() {
			const number = (n) => format_number(n, null, 0);
			const show_nav =
				(this.page > 1 || this.has_next) &&
				(!this.request || this.request.size === this.size);
			const disabled = this.count_disabled;
			const last = disabled ? null : this.last_page;
			let range = this.request ? __("Loading") : "";
			if (this.end !== undefined) {
				const bounds = [number((this.page - 1) * this.size + 1), number(this.end)];
				if (!this.end) range = __("0 records");
				else if (this.total !== null && !disabled)
					range = __("Rows {0}–{1} of {2}", [...bounds, number(this.total)]);
				else if (this.capped && !disabled)
					range = __("Rows {0}–{1} of {2}+", [...bounds, number(COUNT_LIMIT - 1)]);
				else range = __("Rows {0}–{1}", bounds);
			}
			this.$range.text(range);
			this.$total
				.prop(
					"hidden",
					!this.has_next || disabled || this.total !== null || !this.count_attempted
				)
				.prop("disabled", Boolean(this.count_job));
			this.$size.val(this.request?.size ?? this.size);
			this.$nav.prop("hidden", !show_nav);
			this.$form.prop("hidden", !show_nav);
			this.footer.attr("aria-busy", String(Boolean(this.request)));
			if (!show_nav) return;
			const requested = this.request?.page ?? this.page;
			this.$prev.prop("disabled", requested <= 1);
			this.$next.prop("disabled", !this.has_next || (last !== null && requested >= last));
			this.$current
				.text(
					last === null
						? __("Page {0}", [number(this.page)], "List pagination")
						: __(
								"Page {0} of {1}",
								[number(this.page), number(last)],
								"List pagination"
						  )
				)
				.attr("aria-expanded", String(this.footer.hasClass("aki-jump-open")));
			const pages = visible_pages(this.page, last, this.has_next);
			const key = [this.page, ...pages].join(",");
			if (this.number_key === key) return;
			this.number_key = key;
			const focused = this.$numbers[0].contains(document.activeElement);
			this.$numbers.empty();
			let previous = 0;
			for (const page of pages) {
				if (page - previous > 1)
					this.$numbers.append('<span class="aki-page-gap" aria-hidden="true">…</span>');
				const button = $('<button type="button" class="btn btn-default btn-sm">')
					.attr("data-page", page)
					.attr("aria-label", __("Page {0}", [number(page)], "List pagination"))
					.text(number(page))
					.appendTo(this.$numbers);
				if (page === this.page) button.attr("aria-current", "page");
				previous = page;
			}
			if (focused)
				this.$numbers.find('[aria-current="page"]')[0]?.focus({ preventScroll: true });
		}
	}

	class ListPager extends PagerControls {
		constructor(view) {
			super();
			this.view = view;
			const saved = view.view_user_settings.aki_page_size;
			this.preference = PAGE_SIZES.includes(saved) ? saved : null;
			this.size =
				this.preference ||
				(PAGE_SIZES.includes(view.page_length) ? view.page_length : PAGE_SIZES[0]);
			this.page = 1;
			this.total = null;
			this.has_next = false;

			this.get_additional_filters = view.aki_get_additional_filters;
			// File, image and report renderers also call the native count themselves.
			view.render_count = () => this.$report_matches?.empty();
			const save = view.save_view_user_settings.bind(view);
			view.save_view_user_settings = (settings) =>
				save(this.preference ? { ...settings, aki_page_size: this.preference } : settings);
			// Native ListView binds a throttled refresh before building the footer.
			// Coalesce identical requests below and let a new query supersede an old one.
			view.refresh = (header) => this.load({ header });
			const area = view.filter_area;
			const schedule = area.debounced_refresh_list_view.bind(area);
			area.debounced_refresh_list_view = (...args) => {
				// An applied filter must retire old rows before the native debounce fires.
				if (area.trigger_refresh && this.key && this.set_query(list_call(view).args)) {
					this.draw();
				}
				return schedule(...args);
			};
			// Desk reuses list instances across tabs. Release the native listener's
			// subscription when leaving this page so the visible list can bind again.
			const setup_realtime = view.setup_realtime_updates.bind(view);
			view.setup_realtime_updates = () => {
				if (is_active(view) && !view.realtime_events_setup) setup_realtime();
			};
			const avoid_realtime = view.avoid_realtime_update.bind(view);
			view.avoid_realtime_update = () => !is_active(view) || avoid_realtime();
			$(view.parent).on("hide.akiListPager", (event) => {
				if (event.target !== view.parent) return;
				view.pending_document_refreshes = [];
				if (view.realtime_events_setup) view.disable_realtime_updates();
			});
			const set_height = view.set_result_height.bind(view);
			view.set_result_height = () => {
				set_height();
				if (view.view_name === "Report" || !this.footer[0].offsetHeight) return;
				if (this.end === 0) {
					const bottom = view.$frappe_list
						.closest(".main-section")[0]
						.getBoundingClientRect().bottom;
					const top = view.$no_result[0].getBoundingClientRect().top;
					view.$no_result.height(Math.max(0, bottom - top - this.footer[0].offsetHeight));
				} else if (this.end > 0) {
					// Let Desk scroll when the filters and pager leave less than one row.
					const result = view.$result[0];
					const first_row = result
						.querySelector(".list-row")
						?.closest(".list-row-container");
					if (!first_row) return;
					const header = result
						.querySelector(".list-row-head")
						?.closest(".list-row-container");
					const header_height = header?.getBoundingClientRect().height ?? 0;
					const min_height = Math.ceil(
						header_height + first_row.getBoundingClientRect().height
					);
					result.parentElement.style.minHeight = `${min_height}px`;
				}
			};
			this.mount();
		}

		get count_disabled() {
			return this.view.list_view_settings?.disable_count;
		}

		has_selection() {
			return (
				this.view.datatable?.rowmanager?.getCheckedRows().length ||
				this.view.$checks?.length
			);
		}

		clear_selection() {
			this.view.$checkbox_cursor = null;
			if (this.has_selection()) this.view.clear_checked_items();
		}

		set_query(args, current_request) {
			const key = JSON.stringify([
				args.filters,
				args.or_filters,
				args.order_by,
				args.group_by,
				args.aggregate_function,
				args.aggregate_on_doctype,
				args.aggregate_on_field,
				args.fields,
			]);
			if (key === this.key) return false;
			this.key = key;
			if (this.request && this.request !== current_request) this.request.obsolete = true;
			if (this.end === undefined) return true;
			this.clear_selection();
			this.view.data = [];
			this.view.$result.find(".list-row-container").remove();
			this.view.$result.hide();
			this.view.$no_result.hide();
			this.end = undefined;
			this.page = 1;
			this.has_next = false;
			this.reset_count();
			this.view.total_count = null;
			return true;
		}

		load({ page, size, header = false, filter_change } = {}) {
			if (size !== undefined && !PAGE_SIZES.includes(size)) return;
			this.feedback();
			const call = list_call(this.view);
			const args = call.args;
			if (filter_change) args.filters = filter_change.filters;
			const pending = this.request;
			const first_query = !this.key;
			// A view switch replaces the displayed query only after its new rows load.
			const query_changed = Boolean(filter_change) || this.set_query(args);
			const target_size = size || pending?.size || this.size;
			const pending_page = pending?.obsolete ? undefined : pending?.page;
			let target_page = 1;
			if (!query_changed && !size) {
				const requested_page = this.end === undefined ? undefined : page;
				target_page = requested_page ?? pending_page ?? this.page;
			} else if (!filter_change && first_query && !pending && !size && page === undefined) {
				// The history entry already contains the native filter URL. Keep only
				// the coordinates needed to restore that same list after a browser reload.
				const saved = window.history.state?.aki_list_page;
				if (
					saved?.user === frappe.session.user &&
					saved.doctype === this.view.doctype &&
					(saved.route === this.view.page_name ||
						(!saved.route &&
							this.view.page_name === `List/${this.view.doctype}/List`)) &&
					saved.order === args.order_by &&
					saved.size === target_size &&
					Number.isSafeInteger(saved.page) &&
					saved.page > 1 &&
					Number.isSafeInteger(saved.page * target_size) &&
					this.view.get_url_with_filters() === window.location.href
				) {
					target_page = saved.page;
				}
			}
			const id = JSON.stringify([args, target_page, target_size, Boolean(filter_change)]);
			if (pending?.id === id && !pending.obsolete) {
				pending.header ||= header;
				return pending.promise;
			}
			const job = {
				id,
				call,
				page: target_page,
				size: target_size,
				header,
				filter_change,
				jump: page !== undefined && !query_changed,
				refresh: page === undefined && size === undefined,
			};
			this.request = job;
			this.draw();
			job.promise = this.run(job).finally(() => {
				if (this.request === job) {
					this.request = null;
					this.draw();
					if (this.view.pending_document_refreshes?.length) {
						return this.view.process_document_refreshes();
					}
				}
			});
			return job.promise;
		}

		is_current(job) {
			return !job.obsolete && this.request === job && is_active(this.view);
		}

		fetch_page(job, page, length = job.size + 1) {
			return frappe.call({
				...job.call,
				args: { ...job.call.args, start: (page - 1) * job.size, page_length: length },
			});
		}

		export_report() {
			const view = this.view;
			if (!view.data.length) return frappe.msgprint(__("No Data"));
			// Snapshot the displayed query, including the BOM representative filter,
			// when the dialog opens. Refreshes can finish while it is open.
			const args = {
				...this.count_args,
				start: (this.page - 1) * this.size,
				page_length: view.data.length,
			};
			const group = view.group_by_control;
			const keys = args.aggregate_function
				? [
						group.group_by_doctype === view.doctype
							? group.group_by_field
							: group.group_by_doctype + ":" + group.group_by_field,
				  ]
				: ["name", ...view.get_unique_cdt_in_view().map((dt) => dt + ":name")];
			const selection = view
				.get_checked_items()
				.map((row) => Object.fromEntries(keys.map((key) => [key, row[key]])));
			const extra = [];
			if (!selection.length && (this.page > 1 || this.has_next)) {
				extra.push({
					fieldtype: "Check",
					fieldname: "export_all_rows",
					label: __("Export all matching rows?"),
				});
			}
			if (frappe.boot.lang !== "en") {
				extra.push({
					fieldtype: "Check",
					fieldname: "translate_values",
					label: __("Translate values"),
					default: 1,
				});
			}
			args.title = view.report_name || view.doctype;
			if (view.add_totals_row) args.add_totals_row = 1;
			const dialog = frappe.report_utils.get_export_dialog(
				__(view.doctype),
				extra,
				(options) => {
					const { file_format, export_all_rows, export_in_background, translate_values } =
						options;
					const query = {
						...args,
						file_format_type: file_format,
						export_in_background,
						translate_values,
					};
					if (file_format === "CSV") {
						query.csv_delimiter = options.csv_delimiter;
						query.csv_quoting = options.csv_quoting;
						query.csv_decimal_sep = options.csv_decimal_sep;
					}
					query.cmd = "frappe.desk.reportview.export_query";
					if (selection.length || export_all_rows) {
						delete query.start;
						delete query.page_length;
					}
					if (selection.length) {
						if (view.meta.is_virtual) {
							// Virtual controllers implement their own report filters and export.
							query.selected_items = selection.map((row) => row.name);
						} else if (keys.length === 1 && !args.aggregate_function) {
							query.filters = [
								...args.filters,
								[view.doctype, "name", "in", selection.map((row) => row.name)],
							];
						} else {
							query.cmd =
								"client_akivision.api.list_pagination.export_selected_report_rows";
							query.selected_rows = selection;
						}
					}
					if (export_in_background) frappe.call({ method: query.cmd, args: query });
					else open_url_post(frappe.request.url, query);
					dialog.hide();
				}
			);
			dialog.show();
		}

		async run(job) {
			let page = job.page;
			let response;
			let scope;
			let images;
			try {
				if (this.get_additional_filters) {
					const additional = await this.get_additional_filters();
					if (!this.is_current(job)) return;
					job.call.args.filters = [...job.call.args.filters, ...additional];
					scope = JSON.stringify(additional);
				}
				response = await this.fetch_page(job, page);
				if (!this.is_current(job)) return;
				while (page > 1 && !rows_in(response)) {
					if (job.jump && scope === this.scope) {
						this.feedback(
							__("This page has no records. The current page is still selected.")
						);
						return;
					}
					// A deletion can empty several pages. Locate the last surviving page
					// using one-row probes, including when the DocType disallows counts.
					let low = 1;
					let high = page - 1;
					while (low < high) {
						const mid = Math.ceil((low + high) / 2);
						const probe = await this.fetch_page(job, mid, 1);
						if (!this.is_current(job)) return;
						if (rows_in(probe)) low = mid;
						else high = mid - 1;
					}
					page = low;
					response = await this.fetch_page(job, page);
					if (!this.is_current(job)) return;
				}
				if (this.view.view_name === "Image") {
					const data = page_response(response, job.size).message;
					const names = Array.isArray(data)
						? data.map((row) => row.name)
						: (data?.values || []).map((row) => row[data.keys.indexOf("name")]);
					const [, attachments] = await Promise.all([
						this.view.load_lib,
						names.length &&
							frappe.call({
								method: "frappe.core.api.file.get_attached_images",
								args: { doctype: this.view.doctype, names },
							}),
					]);
					if (!this.is_current(job)) return;
					images = attachments?.message || {};
				}
			} catch (error) {
				if (this.is_current(job))
					this.feedback(__("Could not load the list page. Please try again."));
				return;
			}

			const view = this.view;
			if (job.filter_change) {
				this.set_query(job.call.args, job);
				job.filter_change.apply();
			}
			const new_results = this.end === undefined || scope !== this.scope;
			const changed = new_results || page !== this.page || job.size !== this.size;
			// DataTable stores checks by row index. A same-page reload can sort or
			// delete a row too, changing which document a checked index represents.
			if (changed || ["Report", "Image"].includes(view.view_name)) this.clear_selection();
			if (job.size !== this.size) this.preference = job.size;
			const recount = new_results || job.refresh;
			this.scope = scope;
			this.count_args = job.call.args;
			this.size = job.size;
			this.page = page;
			this.has_next = rows_in(response) > this.size;

			// The native decoder appends when start > 0. It must only see the current page.
			view.start = 0;
			view.page_length = view.selected_page_count = this.size;
			view.prepare_data(page_response(response, this.size));
			this.end = (page - 1) * this.size + view.data.length;
			if (recount || !this.has_next || (this.total !== null && this.total <= this.end))
				this.reset_count();
			if (!this.has_next && !view.list_view_settings?.disable_count) this.total = this.end;
			view.total_count = this.total ?? (this.capped ? COUNT_LIMIT : null);

			view.toggle_result_area();
			view.$paging_area.show();
			view.before_render();
			if (view.view_name === "Image") {
				view.images_map = images;
				view.render_image_view();
				if (!view.gallery) view.setup_gallery();
				else {
					view.gallery.items = view.items;
					view.gallery.images_map = images;
					view.gallery.pswp_items = [];
				}
				// Gallery.show prepares the zoom items from the current card elements.
				view.on_row_checked();
			} else if (view.view_name !== "Gantt" || view.data.length) view.render();
			if (view.view_name === "Report") view.update_count_for_inline_filter?.();
			view.after_render();
			view.render_header(job.header);
			view.update_checkbox();
			view.update_url_with_filters();
			if (page > 1) {
				window.history.replaceState(
					{
						...window.history.state,
						aki_list_page: {
							user: frappe.session.user,
							doctype: view.doctype,
							route: view.page_name,
							order: job.call.args.order_by,
							page,
							size: this.size,
						},
					},
					""
				);
			} else if (window.history.state?.aki_list_page) {
				const state = { ...window.history.state };
				delete state.aki_list_page;
				window.history.replaceState(state, "");
			}
			view.setup_realtime_updates();
			view.apply_styles_basedon_dropdown();
			if (changed) {
				view.$result.parent().scrollTop(0);
				view.$result.scrollTop(0);
				if (view.view_name === "Report") view.$result.find(".dt-scrollable").scrollTop(0);
				this.$jump.val("");
				this.footer.removeClass("aki-jump-open");
			}
			this.draw();
			view.set_result_height();
			view.settings.refresh?.(view);
			if (this.has_next && !this.count_attempted && !view.list_view_settings?.disable_count) {
				this.count(false);
			}
		}

		reset_count() {
			this.count_job = null;
			this.count_attempted = false;
			this.capped = false;
			this.total = null;
		}

		async count(exact) {
			const view = this.view;
			if (
				this.end === undefined ||
				view.list_view_settings?.disable_count ||
				this.count_job ||
				this.total !== null
			)
				return;
			if (exact) this.feedback();
			const job = {};
			this.count_job = job;
			this.count_attempted = true;
			this.draw();
			try {
				const args = this.count_args;
				const limit = exact ? 0 : COUNT_LIMIT;
				const report_rows =
					view.view_name === "Report" &&
					!view.meta?.is_virtual &&
					(args.group_by ||
						view.get_unique_cdt_in_view().length ||
						args.filters.some((f) => f.length >= 4 && f[0] !== view.doctype));
				let value;
				if (view.aki_get_record_count) {
					value = await view.aki_get_record_count(args, limit);
				} else if (report_rows) {
					const response = await frappe.call({
						method: "client_akivision.api.list_pagination.count_report_rows",
						args: { ...args, limit },
					});
					value = response.message;
				} else {
					value = await frappe.db.count(view.doctype, { filters: args.filters, limit });
				}
				if (this.count_job !== job) return;
				if (!exact && value === COUNT_LIMIT) {
					this.capped = true;
				} else if (
					Number.isSafeInteger(value) &&
					value >= this.end + Number(this.has_next)
				) {
					this.total = value;
				} else if (exact) {
					this.feedback(__("The total is unavailable. You can still change pages."));
				}
			} catch (error) {
				if (this.count_job === job && exact)
					this.feedback(__("The total is unavailable. You can still change pages."));
			} finally {
				if (this.count_job === job) {
					view.total_count = this.total ?? (this.capped ? COUNT_LIMIT : null);
					this.count_job = null;
					this.draw();
				}
			}
		}

		mount() {
			const view = this.view;
			this.mount_controls(view.$frappe_list);
			view.$paging_area = this.footer;
			if (view.view_name === "Gantt") this.footer.prepend('<div class="level-left"></div>');
			if (view.view_name === "Report") {
				this.$report_matches = $('<span class="aki-report-matches"></span>').appendTo(
					this.footer.find(".aki-page-info")
				);
				view.get_count_element = () => this.$report_matches;
			}
			// Desk sizes the row scroller from its top to the bottom of the viewport.
			// Filters and toolbar actions can wrap or collapse without a window resize.
			const resize = new ResizeObserver(() => {
				if (!this.footer[0].isConnected) {
					resize.disconnect();
					return;
				}
				if (this.footer[0].offsetHeight && is_active(view)) {
					view.set_result_height();
				}
			});
			for (const area of [
				this.footer,
				view.page.page_form,
				view.page.page_head,
				view.$frappe_list.closest(".main-section"),
			]) {
				if (area[0]) resize.observe(area[0], { box: "border-box" });
			}
			this.draw();
		}
	}

	// Custom Desk tables return their permission-filtered rows and exact total together.
	class PagePager extends PagerControls {
		constructor(container, { fetch, render, clear }) {
			super();
			this.fetch = fetch;
			this.render = render;
			this.clear = clear;
			this.size_key = `aki-page-size:${frappe.session.user}:${frappe.get_route_str()}`;
			let saved;
			try {
				saved = Number(window.localStorage?.getItem(this.size_key));
			} catch {
				// A Desk page can still paginate when browser storage is disabled.
			}
			this.size = PAGE_SIZES.includes(saved) ? saved : PAGE_SIZES[0];
			this.page = 1;
			this.total = null;
			this.mount_controls(container);
			this.$results = container.find(".aki-page-results");
			this.draw();
		}

		reset() {
			const size = this.request?.size ?? this.size;
			this.page = 1;
			this.total = null;
			this.end = undefined;
			this.has_next = false;
			this.clear();
			return this.load({ size });
		}

		load({ page = this.request?.page ?? this.page, size } = {}) {
			if (size !== undefined) page = 1;
			size ??= this.request?.size ?? this.size;
			if (!PAGE_SIZES.includes(size)) return;
			const job = { page, size };
			this.request = job;
			this.feedback();
			this.draw();
			job.promise = this.run(job);
			return job.promise;
		}

		async run(job) {
			const { size } = job;
			try {
				let data;
				while (true) {
					data = await this.fetch(job.page, size);
					if (this.request !== job) return;
					if (
						!Array.isArray(data.rows) ||
						!Number.isSafeInteger(data.total) ||
						data.total < 0
					)
						throw new Error("Invalid page response");
					const last = Math.max(1, Math.ceil(data.total / size));
					if (job.page <= last) break;
					job.page = last;
				}
				const changed =
					job.page !== this.page || size !== this.size || this.end === undefined;
				this.render(data);
				if (size !== this.size) {
					try {
						window.localStorage?.setItem(this.size_key, String(size));
					} catch {
						// Keep the in-memory preference for the open Desk page.
					}
				}
				this.size = size;
				this.page = job.page;
				this.total = data.total;
				this.end = (this.page - 1) * size + data.rows.length;
				this.has_next = this.page < this.last_page;
				if (changed) {
					this.$results.scrollTop(0);
					this.$jump.val("");
					this.footer.removeClass("aki-jump-open");
				}
			} catch (error) {
				if (this.request === job)
					this.feedback(__("Could not load the list page. Please try again."));
			} finally {
				if (this.request === job) {
					this.request = null;
					this.draw();
				}
			}
		}
	}

	(window.client_akivision ||= {}).PagePager = PagePager;

	function install() {
		const ListView = window.frappe?.views?.ListView;
		if (!ListView || !frappe.model?.user_settings?.save) return false;
		if (ListView.prototype.aki_list_pagination) return true;
		order_settings_writes(frappe.model.user_settings);
		const setup_page = ListView.prototype.setup_page;
		ListView.prototype.setup_page = function () {
			if (this.view_name === "Report") {
				const item = this.menu_items.find((entry) => entry.label === __("Export"));
				if (item) {
					const native_export = item.action;
					item.action = () =>
						this.aki_pager ? this.aki_pager.export_report() : native_export();
				}
			}
			return setup_page.call(this);
		};
		const setup = ListView.prototype.setup_paging_area;
		ListView.prototype.setup_paging_area = function () {
			// A named Desk page can own a full ListView (for example, Sales Products).
			const is_desk_page =
				this.page_name &&
				!this.page_name.includes("/") &&
				this.parent?.dataset?.pageRoute === this.page_name;
			if (
				["Calendar", "Kanban", "Dashboard"].includes(this.view_name) ||
				!this.filter_area ||
				!(this.page_name?.startsWith("List/") || is_desk_page)
			) {
				return setup.call(this);
			}
			if (!this.aki_pager) this.aki_pager = new ListPager(this);
		};

		// Native realtime updates insert individual documents into the loaded array.
		// With offset pages a changed document can move across either boundary.
		const process = ListView.prototype.process_document_refreshes;
		ListView.prototype.process_document_refreshes = function () {
			if (!this.aki_pager) return process.call(this);
			if (!this.pending_document_refreshes?.length) return;
			if (this.list_view_settings?.disable_auto_refresh || !is_active(this)) {
				this.pending_document_refreshes = [];
				if (this.realtime_events_setup) this.disable_realtime_updates();
			} else if (this.aki_pager.has_selection() || this.avoid_realtime_update()) {
				// Recheck queued changes after selection, filter editing or a bulk action ends.
				this.debounced_refresh();
			} else {
				if (this.aki_pager.request) return this.aki_pager.request.promise;
				this.pending_document_refreshes = [];
				return this.refresh();
			}
		};
		ListView.prototype.aki_list_pagination = true;
		return true;
	}

	if (!install()) {
		const timer = setInterval(() => {
			if (install()) clearInterval(timer);
		}, 100);
		setTimeout(() => clearInterval(timer), 15000);
	}
})();
