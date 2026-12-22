// Desk loads these widgets before app_ready. Restrict only the protected session.
(() => {
	if (!frappe.boot?.aki_amount_protection?.enabled) return;

	// The existing draft_notifications poller also refreshes on realtime events.
	// Reuse its count without a second timer or fetching any notification text.
	let unread;
	function displayCount() {
		if (unread === undefined) return;
		const label = __("Unread notifications: {0}", [unread]);
		$(".aki-protected-unread").text(unread > 99 ? "99+" : unread).toggle(unread > 0);
		$(".aki-protected-notification-count").text(label);
		$(".sidebar-notification .item-anchor").attr("aria-label", label);
	}
	$(document).on("ajaxSuccess.akiProtectedDesk", (_event, _xhr, options, response) => {
		if (options.url?.split("?")[0] !== "/api/method/draft_notifications.notification_log.get_badge_state") return;
		const count = response?.message?.unread_count;
		if (!Number.isSafeInteger(count) || count < 0) return;
		unread = count;
		displayCount();
	});

	frappe.ui.Notifications = class extends frappe.ui.Notifications {
		setup_dropdown_events() {
			// Bootstrap manages the desktop bell. The sidebar alone uses .hidden.
			if (this.full_height) super.setup_dropdown_events();
		}

		setup_headers() {
			// The native tab constructors eagerly fetch messages and calendar events
			// and install a mark-as-seen listener. Keep only the dropdown shell.
			this.header_items.empty().append($("<strong class='d-block py-3'>").text(__("Notifications")));
			this.header_actions.empty();
			$("<button type='button' class='btn-reset'>").attr("aria-label", __("Close"))
				.html(frappe.utils.icon("x", "sm"))
				.on("click", () => {
					if (this.full_height) {
						this.dropdown.addClass("hidden");
					} else {
						this.dropdown.children('[data-toggle="dropdown"]').dropdown("hide")
							.attr("aria-expanded", "false").trigger("focus");
					}
				})
				.appendTo(this.header_actions);
			if (this.full_height) {
				const anchor = this.wrapper.find(".sidebar-notification .item-anchor");
				anchor.find(".aki-protected-unread").remove();
				$("<span class='aki-protected-unread badge badge-danger ml-2'>").hide().appendTo(anchor);
			}
			this.body.empty().append(
				$("<div class='aki-protected-notification-count px-3 pt-3' role='status'>"),
				$("<p class='text-muted p-3'>").text(__("Notification details and calendar events are hidden during temporary amount protection."))
			);
			displayCount();
		}
	};

	// ShortcutWidget normally starts a count query even for a plain list link.
	const widgets = frappe.widget.widget_factory;
	widgets.shortcut = class extends widgets.shortcut {
		set_actions() {
			if (this.doctype !== "Workspace Shortcut" || this.type !== "DocType" || this.doc_view === "New") {
				return super.set_actions();
			}
			this.widget.addClass("shortcut-widget-box").attr({role: "link", tabindex: 0, "aria-label": this.label});
		}
	};

	frappe.views.Workspace = class extends frappe.views.Workspace {
		setup() {
			super.setup();
			for (const page of this.workspaces) page.is_editable = false;
		}

		add_custom_cards_in_content() {
			// Frappe splices custom link groups into this list on every visit.
			this.content = this.content.slice();
			super.add_custom_cards_in_content();
		}

		async get_data(page) {
			// Native get_data assigns even a late response to the active page, then
			// may fetch dashboard settings. Only publish the current visit's links.
			const visit = this.activeVisit;
			const {name, title, public: isPublic} = page;
			const {message} = await frappe.call({
				method: "frappe.desk.desktop.get_desktop_page",
				args: {page: {name, title, public: isPublic}},
				type: "GET",
			});
			if (visit !== this.activeVisit || this._page !== page) throw new Error("Workspace changed");
			if (!message?.cards || !message?.shortcuts) throw new Error("Missing workspace links");
			this.pages[name] = message;
			this.page_data = message;
		}

		prepare_editorjs() {
			// Match the translated label just as Frappe's workspace Block.make does.
			// Drop empty slots after job permissions have removed links.
			const label = frappe.utils.unescape_html;
			this.content = (this.content || []).filter(({type, data}) => {
				if (type !== "card" && type !== "shortcut") return false;
				const name = data?.[type + "_name"];
				return name && this.page_data?.[type + "s"]?.items?.some(row => label(row.label) === label(__(name)));
			});
			if (!this.content.length) {
				this.content = [{type: "paragraph", data: {text: __("No business links are available in this workspace.")}}];
			}
			super.prepare_editorjs();
		}

		async show_page(page) {
			const visit = Symbol();
			this.activeVisit = visit;
			this.body.find(".aki-workspace-failed").remove();
			try {
				await super.show_page(page);
			} catch (error) {
				if (visit !== this.activeVisit) return;
				// A failed layout request must not leave the sidebar disabled or
				// expose the previous module's links under the new title.
				console.error("Unable to load protected workspace", error?.status || error?.name);
				delete this.pages[page.name];
				this._page = null;
				this.remove_page_skeleton();
				this.body.find(".codex-editor").addClass("hidden");
				$(".item-anchor").removeClass("disable-click");
				$("<div class='aki-workspace-failed p-3' role='alert'>")
					.text(__("Workspace could not load."))
					.append($("<button type='button' class='btn btn-default btn-sm ml-2'>")
						.text(__("Retry")).on("click", () => this.show()))
					.prependTo(this.body);
			}
		}
	};
})();
