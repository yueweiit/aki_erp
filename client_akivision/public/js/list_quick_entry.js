frappe.provide("client_akivision.list_quick_entry");

(() => {
	const layout = client_akivision.list_quick_entry;
	if (layout.expand_dialog) return;

	layout.expand_dialog = function (dialog) {
		const $wrapper = dialog.$wrapper;
		const expanded_class = "aki-expanded-list-entry";
		if (!frappe.boot?.aki_expand_list_quick_entry || $wrapper.hasClass(expanded_class)) return;
		$wrapper.addClass(expanded_class);

		const viewport = window.visualViewport;
		if (!viewport) return;

		const style = $wrapper[0].style;
		const update_viewport = () => {
			style.setProperty("--aki-list-entry-viewport-height", `${viewport.height}px`);
			style.setProperty("--aki-list-entry-viewport-top", `${viewport.offsetTop}px`);
		};
		const track_viewport = () => {
			update_viewport();
			viewport.addEventListener("resize", update_viewport);
			viewport.addEventListener("scroll", update_viewport);
		};

		$wrapper.on("show.bs.modal", track_viewport).on("hidden.bs.modal", () => {
			viewport.removeEventListener("resize", update_viewport);
			viewport.removeEventListener("scroll", update_viewport);
			style.removeProperty("--aki-list-entry-viewport-height");
			style.removeProperty("--aki-list-entry-viewport-top");
		});
		if (dialog.is_visible) track_viewport();
	};

	const list = frappe.views.ListView.prototype;
	const setup_new_doc_event = list.setup_new_doc_event;
	list.setup_new_doc_event = function (...args) {
		if (this.doctype === "Item" && this.view_name === "List" && frappe.boot?.read_only) {
			this.$no_result.find(".btn-new-doc").remove();
			return;
		}
		return setup_new_doc_event.apply(this, args);
	};

	const make_new_doc = list.make_new_doc;
	list.make_new_doc = function (...args) {
		const list_doctype = this.doctype;
		const open_item_form = list_doctype === "Item" && !this._sales_product_view;
		if (this.view_name !== "List" || (!open_item_form && !frappe.boot?.aki_expand_list_quick_entry)) {
			return make_new_doc.apply(this, args);
		}
		if (open_item_form && (!this.can_create || frappe.boot?.read_only)) return;

		const new_doc = frappe.new_doc;
		// Reuse the defaults derived by the list from its current filters.
		const new_doc_from_list = function (doctype, options, init_callback) {
			if (doctype !== list_doctype) return new_doc.apply(this, arguments);
			frappe.new_doc = new_doc;
			if (open_item_form) {
				return frappe.model.with_doctype(doctype).then(() => {
					const defaults = { ...options };
					frappe.route_options = defaults;
					try {
						const doc = frappe.model.get_new_doc(doctype, null, null, true);
						const route = frappe.set_route("Form", doctype, doc.name);
						init_callback?.call(this, doc);
						return route.then(() => doc);
					} finally {
						if (frappe.route_options === defaults) frappe.route_options = null;
					}
				});
			}
			return new_doc.call(this, doctype, options, function (entry) {
				if (entry instanceof frappe.ui.form.QuickEntryForm) {
					layout.expand_dialog(entry);
				}
				return init_callback?.call(this, entry);
			});
		};

		frappe.new_doc = new_doc_from_list;
		try {
			return make_new_doc.apply(this, args);
		} finally {
			if (frappe.new_doc === new_doc_from_list) frappe.new_doc = new_doc;
		}
	};
})();
