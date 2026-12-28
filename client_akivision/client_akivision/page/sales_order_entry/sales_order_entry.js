frappe.pages["sales-order-entry"].on_page_load = function (wrapper) {
	wrapper.order_entry = new SalesOrderEntry(wrapper);
};

class SalesOrderEntry {
	constructor(wrapper) {
		this.wrapper = wrapper;
		wrapper.tabIndex = -1;
		this.page = frappe.ui.make_app_page({parent: wrapper, title: __("Sales Order Entry"), single_column: true});
		const $help = $('<button type="button" class="btn btn-default btn-sm icon-btn aki-entry-help"></button>')
			.attr("aria-label", __("Help"))
			.html(frappe.utils.icon("info", "sm"))
			.insertAfter(this.page.get_title_area())
			.tooltip({
				title: __("Save creates a draft and prepares the next order. Open the saved order to review and submit it.") +
					(frappe.boot?.aki_amount_protection?.enabled ? "" : " " + __("Use Save and Upload Contract / Attachment for PDFs. Item import only accepts CSV.")),
				trigger: "manual",
				placement: "bottom",
				container: "body",
				animation: false,
			});
		const show_help = () => $help.tooltip("show");
		const hide_help = () => $help.tooltip("hide");
		$help.on("mouseenter", show_help).on("mouseleave blur", hide_help).on("focus", () => {
			if ($help[0].matches(":focus-visible")) show_help();
		});
		$(wrapper).on("hide", hide_help);
		this.dismiss_help_on_escape = event => {
			if (event.key === "Escape" && $help.attr("aria-describedby")) hide_help();
		};
		document.addEventListener("keydown", this.dismiss_help_on_escape, true);
		this.$body = $('<section class="aki-order-entry"></section>').appendTo(this.page.main);
		this.$status = $('<div class="aki-entry-status text-muted" role="status"></div>').appendTo(this.$body);
		this.page.set_primary_action(__("Save and New"), () => { this.save(); }, "save");
		this.page.set_secondary_action(__("Clear and Start New"), () => this.clear());
		this.$attach = $('<button type="button" class="btn btn-default btn-sm"></button>')
			.text(__("Save and Upload Contract / Attachment"))
			.attr("title", __("Save the order first, then upload private attachments such as PDF contracts."))
			.on("click", () => this.save(true))
			.insertAfter(this.page.btn_secondary);
		this.$return = $('<button type="button" class="btn btn-default btn-sm"></button>')
			.text(__("Return to Order Entry")).hide().on("click", () => this.return_to_order());
		this.page.btn_secondary.after(this.$return);
		this.edited_controls = new Map();
		this.ready = false;
		this.set_ready(false);
		this.start().catch(() => this.fail());
	}

	set_ready(ready) {
		this.ready = ready;
		this.update_actions();
	}

	async start() {
		this.$status.text(__("Loading order entry..."));
		await frappe.call("client_akivision.client_akivision.page.sales_order_entry.sales_order_entry.get_context");
		// An isolated same-origin Desk context keeps native form controllers,
		// globals and scripts from being registered twice in the parent Desk.
		// It uses the original Sales Order form and native savedocs endpoint.
		this.$frame = $('<iframe data-frappe-embedded-desk></iframe>')
			.attr({ title: __("Sales Order Entry"), src: "/desk/sales-order/new-sales-order-entry" })
			.css("visibility", "hidden")
			.on("load", () => this.connect().catch(() => this.fail()))
			.appendTo(this.$body);
	}

	async wait_for(condition, timeout = 60000) {
		const started = Date.now();
		while (!condition()) {
			if (Date.now() - started > timeout) throw new Error("Order entry timed out");
			await new Promise(resolve => setTimeout(resolve, 50));
		}
	}

	async connect() {
		const win = this.$frame[0].contentWindow;
		if (win.location.origin !== window.location.origin) throw new Error("Unexpected frame origin");
		await this.wait_for(() => win.frappe?.new_doc && win.frappe?.boot?.user);
		await this.wait_for(() => win.cur_frm?.doctype === "Sales Order" && win.cur_frm.is_new() && win.cur_frm.setup_done);
		if (win.__aki_order_entry_connected) return;
		win.__aki_order_entry_connected = true;
		this.win = win;
		win.document.addEventListener("keydown", this.dismiss_help_on_escape, true);
		const style = win.document.createElement("style");
		style.textContent = `
			.body-sidebar-container,.desktop-navbar,#custom-filters-desk-tabs-bar,
			.custom-filters-right-sidebar-container,.custom-filters-right-sidebar-flyout {display:none!important}
			body,.main-section {padding-top:0!important;margin-left:0!important;--body-sidebar-width:0px}
			.main-section {width:100%!important;min-width:0!important}
			.page-head {top:0!important;position:relative!important}
			.aki-entry-draft .page-head .page-title,.aki-entry-draft .page-head .standard-actions {display:none!important}
			.page-head .container {padding-top:0!important}
			.page-container {padding-top:0!important}
			/* The embedded Desk has no fixed navigation above the form. */
			.form-tabs-list {top:0!important}
			.form-tab-content {--navbar-height:0px}
		`;
		win.document.head.appendChild(style);
		win.document.addEventListener("input", event => this.remember_input(event), true);
		win.document.addEventListener("focusin", event => this.reveal_focused_field(event.target));
		this.guard_native_save(win.frappe.ui.form);
		win.frappe.router.on("change", () => this.update_actions());
		win.$(win.document).on("page-change shown.bs.modal hidden.bs.modal", () => {
			queueMicrotask(() => this.update_actions());
		});
		await this.attach_draft();
	}

	reveal_focused_field(field) {
		const win = this.win;
		const content = win.cur_frm?.layout?.tabs_content?.[0];
		if (!content?.contains(field) || field.closest(".form-in-grid, .modal")) return;
		const tabs = content.previousElementSibling;
		const scroll_area = content.closest(".main-section");
		if (!tabs?.matches(".form-tabs-list") || !scroll_area) return;

		// Measure after the browser has finished scrolling the newly focused field into view.
		win.requestAnimationFrame(() => {
			if (win.document.activeElement !== field) return;
			const tab_bounds = tabs.getBoundingClientRect();
			const overlap = tab_bounds.bottom - field.getBoundingClientRect().top;
			if (tab_bounds.height > 0 && overlap > 0) scroll_area.scrollTop -= Math.ceil(overlap);
		});
	}

	async new_draft(company) {
		this.set_ready(false);
		const previous = this.frm?.doc.name;
		const desk = this.win.frappe;
		// Each saved draft replaces the embedded route rather than adding a
		// second entry to the browser's history.
		desk.route_flags.replace_route = true;
		try {
			await desk.new_doc("Sales Order", company ? {company} : {});
		} finally {
			delete desk.route_flags.replace_route;
		}
		await this.attach_draft(previous);
	}

	async attach_draft(previous) {
		await this.wait_for(() => {
			const frm = this.win.cur_frm;
			return frm?.doctype === "Sales Order" && frm.is_new() && frm.doc.name !== previous && frm.fields_dict.items?.grid && frm.setup_done;
		});
		await new Promise(resolve => this.win.frappe.after_ajax(resolve));
		const frm = this.win.cur_frm;
		this.win.frappe.container.change_to(frm.wrapper);
		frm.fields_dict.customer?.tab?.set_active();
		this.draft_name = frm.doc.name;
		if (frm !== this.frm) this.bind_order_form(frm);
		this.frm = frm;
		this.edited_controls.clear();
		this.$status.hide();
		this.$frame.css("visibility", "visible");
		this.win.frappe.utils.scroll_page_to_top();
		this.set_ready(true);
	}

	bind_order_form(frm) {
		const save = frm.save.bind(frm);
		this.native_order_save = save;
		frm.save = (action, ...args) => {
			if (frm.doc.name !== this.draft_name && this.save_attempt?.frm !== frm) {
				return save(action, ...args);
			}
			if (action && action !== "Save") {
				frappe.msgprint(__("This entry page only creates drafts. Open the saved order to submit or edit it."));
				return Promise.resolve();
			}
			return this.save();
		};
		frm.wrapper.save_action = () => this.save();
	}

	guard_native_save(form_api) {
		const save = form_api.save;
		form_api.save = (frm, action, callback, btn) => {
			const attempt = this.save_attempt;
			if (attempt?.frm !== frm) return save(frm, action, callback, btn);
			// Native validation is asynchronous and the same Form instance is
			// reused across orders. Recheck the draft at the request boundary.
			if (action !== "Save" || !this.is_current_draft(attempt)) {
				attempt.finish();
				return;
			}
			const result = save(frm, action, callback, btn);
			// The native mandatory check can show an error without settling
			// Form.save's promise or sending a request.
			if (!form_api.is_saving) {
				attempt.finish();
			} else {
				// Some native error handlers only show a message. The Ajax
				// cleanup still clears is_saving for those responses.
				this.win.frappe.after_ajax(() => {
					if (!form_api.is_saving) attempt.finish();
				});
			}
			return result;
		};
	}

	is_order_route(name = this.draft_name) {
		const route = this.win?.frappe.get_route() || [];
		return route[0] === "Form" && route[1] === "Sales Order" && route[2] === name;
	}

	is_current_draft({ frm = this.frm, name = this.draft_name } = {}) {
		return this.is_order_route(name) && this.win.cur_frm === frm && frm?.doc.name === name && frm.is_new();
	}

	desk_busy() {
		return Boolean(this.win?.frappe.ui.form.is_saving || this.win?.document.querySelector(".modal.show"));
	}

	can_edit_draft(draft) {
		return this.ready && !this.save_attempt && this.is_current_draft(draft) && !this.desk_busy();
	}

	update_actions() {
		const related = this.ready && !this.save_attempt && !this.is_order_route();
		const can_edit = this.can_edit_draft();
		const is_order = this.win?.frappe.get_route()?.[1] === "Sales Order";
		this.win?.document.body.classList.toggle(
			"aki-entry-draft", this.is_order_route() || (is_order && (!this.ready || Boolean(this.save_attempt)))
		);
		this.page.btn_primary.toggle(!related).prop("disabled", !can_edit);
		this.page.btn_secondary.toggle(!related).prop("disabled", !can_edit);
		this.$attach?.toggle(!related && !frappe.boot?.aki_amount_protection?.enabled).prop("disabled", !can_edit);
		this.$return.toggle(related).prop("disabled", this.desk_busy());
	}

	remember_input(event) {
		if (!this.is_current_draft()) return;
		const input = event.target;
		const control = input.closest(".frappe-control")?.fieldobj;
		if (control?.frm === this.frm && control.input === input &&
			control.constructor.trigger_change_on_input_event && !control.change) {
			this.edited_controls.set(control, { input, docname: control.docname });
		}
	}

	async flush_inputs(attempt) {
		// Data controls debounce their input handlers. Clicking a button in
		// the outer Desk can leave those handlers pending even after a blur.
		for (const [control, edit] of this.edited_controls) {
			if (!this.is_current_draft(attempt)) return;
			const { input, docname } = edit;
			if (control.input === input && input.isConnected && control.docname === docname &&
				control.get_status() === "Write") {
				await control.parse_validate_and_set_in_model(control.get_input_value());
			}
			if (this.edited_controls.get(control) === edit) this.edited_controls.delete(control);
		}
		this.win.document.activeElement?.blur();
		await this.win.frappe.after_ajax();
	}

	async save(attach = false) {
		if (!this.can_edit_draft() || (attach && frappe.boot?.aki_amount_protection?.enabled)) return;
		const attempt = { frm: this.frm, name: this.draft_name };
		this.save_attempt = attempt;
		this.update_actions();
		try {
			const desk = this.win.frappe;
			await this.flush_inputs(attempt);
			if (!this.is_current_draft(attempt) || this.desk_busy()) return;
			await new Promise((resolve, reject) => {
				attempt.finish = resolve;
				this.native_order_save("Save", null, null, resolve).then(resolve, reject);
			});
			await this.wait_for(() => !desk.ui.form.is_saving);

			const name = desk.model.new_names[attempt.name];
			const saved = name && desk.get_doc("Sales Order", name);
			if (!saved || saved.docstatus !== 0 || saved.__islocal) return;
			globalThis.client_akivision?.unreadDraftsChanged?.();
			const check_permission = async perm_type => {
				try {
					const result = await desk.xcall("frappe.client.has_permission", {
						doctype: "Sales Order", docname: name, perm_type,
					});
					return result?.has_permission == null ? null : Boolean(result.has_permission);
				} catch {
					return null;
				}
			};
			const [read, write] = await Promise.all([check_permission("read"), check_permission("write")]);
			this.show_saved_order(name, { can_open: read === true, handed_off: read === false || write === false });
			this.$attachment_retry?.remove();
			this.attachment_order = attach && read && write ? name : null;
			if (this.attachment_order) this.upload_contract(name);
			await this.new_draft(saved.company);
		} catch (error) {
			if (!this.ready) this.fail();
			else frappe.show_alert({ message: __("Unable to finish saving the order. Please try again."), indicator: "red" });
		} finally {
			this.save_attempt = null;
			this.update_actions();
		}
	}

	upload_contract(name) {
		// Bind to the persisted order, never the new form displayed behind the uploader.
		if (!name || name !== this.attachment_order || frappe.boot?.aki_amount_protection?.enabled) return;
		this.$attachment_retry?.remove();
		const order = frappe.utils.escape_html(name);
		try {
			const uploader = new frappe.ui.FileUploader({
				dialog_title: __("Upload attachments for order {0}", [order]),
				doctype: "Sales Order", docname: name, allow_multiple: true,
				make_attachments_public: false, allow_toggle_private: false,
				disable_file_browser: true, allow_web_link: false, allow_google_drive: false,
				on_success: file => {
					if (file?.name) frappe.show_alert({
						message: __("Attachment saved to order {0}.", [order]), indicator: "green",
					});
				},
			});
			this.track_attachment_upload(uploader, name);
		} catch {
			this.offer_attachment_retry(name);
		}
	}

	track_attachment_upload(uploader, name) {
		uploader.dialog.$wrapper.one("hidden.bs.modal", async () => {
			// Frappe disables Upload when it starts sending the queue. Its upload
			// promise tracks bytes sent, not the File response, and can stall on a 413.
			const files = uploader.uploader.files;
			const submitted = uploader.dialog.get_primary_btn?.().prop("disabled");
			const pending = () => {
				// After an interrupted transfer, later files may never start.
				const interrupted = files.some(file => file.failed && (file.uploading || !file.total));
				return files.some(file => !file.doc?.name && !file.failed && !file.request_succeeded &&
					(file.uploading || file.total || (submitted && !interrupted)));
			};
			if (pending()) {
				await new Promise(resolve => {
					const stop = uploader.uploader.$watch(pending, waiting => {
						if (waiting) return;
						stop();
						resolve();
					});
				});
			}
			if (!files.length || files.some(file => !file.doc?.name)) this.offer_attachment_retry(name);
		});
	}

	offer_attachment_retry(name) {
		if (name !== this.attachment_order || frappe.boot?.aki_amount_protection?.enabled) return;
		const $notice = $('<div class="aki-entry-retry" role="status"></div>').prependTo(this.$body);
		this.$attachment_retry = $notice;
		$("<span>").text(__("Order {0} is saved. Retry only the missing attachments.", [name])).appendTo($notice);
		$('<button type="button" class="btn btn-default btn-sm"></button>')
			.text(__("Retry Attachment Upload")).on("click", () => this.upload_contract(name)).appendTo($notice);
		$('<button type="button" class="btn btn-link btn-sm"></button>')
			.text(__("Dismiss")).on("click", () => $notice.remove()).appendTo($notice);
	}

	show_saved_order(name, { can_open = true, handed_off = false } = {}) {
		const message = frappe.utils.escape_html(handed_off
			? __("Order {0} saved and handed off to the selected Business Person.", [name])
			: __("Order {0} saved as a draft.", [name]));
		const label = frappe.utils.escape_html(__("Open Saved Order"));
		let opening_order = false;
		const $alert = frappe.show_alert({
			message,
			indicator: "green",
			body: can_open ? `<div class="next-action-container">
				<button type="button" class="next-action" data-action="open_order">${label}</button>
			</div>` : "",
		}, 3, can_open ? { open_order: () => {
			opening_order = true;
			frappe.set_route("Form", "Sales Order", name);
		} } : {});
		const alert = $alert?.[0];
		if (!alert?.parentNode) return;

		let had_focus = false;
		$alert.on("focusin", () => { had_focus = true; }).on("focusout", () => {
			queueMicrotask(() => {
				if (alert.isConnected) had_focus = alert.contains(document.activeElement);
			});
		});
		// Wait for Desk to remove the alert, including its exit animation.
		const observer = new MutationObserver(() => {
			if (alert.isConnected) return;
			observer.disconnect();
			if (!had_focus || opening_order || frappe.get_route()[0] !== "sales-order-entry" ||
				document.activeElement !== document.body || !this.wrapper.getClientRects().length) return;
			const save_button = this.page.btn_primary[0];
			const target = save_button && !save_button.disabled && save_button.getClientRects().length
				? save_button : this.wrapper;
			target.focus({ preventScroll: true });
		});
		observer.observe(alert.parentNode, { childList: true });
	}

	clear() {
		if (!this.can_edit_draft()) return;
		const draft = { frm: this.frm, name: this.draft_name };
		const action = () => {
			if (this.can_edit_draft(draft)) this.new_draft(draft.frm.doc.company).catch(() => this.fail());
		};
		if (draft.frm.is_dirty() || this.edited_controls.size) {
			frappe.confirm(__("Discard the current order input and start a new order?"), action);
		} else {
			action();
		}
	}

	return_to_order() {
		if (!this.ready || this.is_order_route() || this.save_attempt || this.desk_busy()) return;
		const { frappe: desk, cur_frm: frm } = this.win;
		const name = this.draft_name;
		const back = () => {
			if (!this.ready || this.draft_name !== name || this.is_order_route() || this.save_attempt || this.desk_busy()) return;
			if (desk._from_link?.set_route_args?.[2] === name) delete desk._from_link;
			desk.route_flags.replace_route = true;
			desk.set_route("Form", "Sales Order", name)
				.catch(() => this.fail())
				.finally(() => { delete desk.route_flags.replace_route; });
		};
		if (frm?.doc.name !== name && frm?.is_dirty?.()) {
			frappe.confirm(__("Return to the order without saving this document?"), back);
		} else {
			back();
		}
	}

	fail() {
		this.set_ready(false);
		this.$status.show().text(__("Unable to open order entry. Reload this page and try again."));
	}
}
