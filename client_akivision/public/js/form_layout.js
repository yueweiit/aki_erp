// Keep Desk's own document sidebar, form controls and field permissions intact.
(() => {
	let current;
	let activeHelp;
	let dismissTimer;
	let nextId = 0;
	const rejectedSeries = new WeakMap();

	function mountSidebar(frm, expanded) {
		const { page, toolbar } = frm;
		const $side = page.sidebar;
		const $panel = frm.sidebar?.sidebar;
		if (frm.is_new() || frm.meta.hide_toolbar || page.hide_sidebar || !frappe.boot.desk_settings.form_sidebar ||
			!$panel?.length || !$side[0]?.contains($panel[0]) || $side.hasClass("hide-sidebar")) {
			return;
		}
		const $button = $('<button type="button" class="btn btn-default icon-btn aki-sidebar-toggle">');
		// Frappe empties its icon group when rebuilding the document menu.
		page.menu_btn_group.before($button);
		if (!$side.attr("id")) $side.attr("id", "aki-form-sidebar-" + ++nextId);
		$button.attr("aria-controls", $side.attr("id"));

		const mobile = () => frappe.utils.is_xs() || frappe.utils.is_sm();
		function updateButton() {
			const open = mobile() ? $panel.hasClass("opened") : $side.is(":visible");
			$panel[0].toggleAttribute("inert", !open);
			const label = open ? __("Hide document sidebar") : __("Show document sidebar");
			$button.attr({ "aria-expanded": String(open), "aria-label": label, title: label })
				.html(frappe.utils.icon(open ? "panel-right-close" : "panel-right-open", "sm"));
		}

		// The native mobile opener delegates a new anonymous click handler to
		// the long-lived wrapper on every open. Scope the overlay to this form
		// so the toolbar button and More menu share one removable handler.
		const originalOverlay = toolbar.setup_overlay_sidebar;
		const originalClose = toolbar.close_sidebar;
		let $backdrop;
		let previousOverflow;
		function openOverlay($wrapper) {
			if ($wrapper[0] !== $side[0]) return originalOverlay.call(this, $wrapper);
			if ($backdrop) return;
			previousOverflow = document.documentElement.style.overflowY;
			document.documentElement.style.overflowY = "hidden";
			$panel.addClass("opened");
			toolbar.close_sidebar = closeOverlay;
			$backdrop = $('<div class="close-sidebar">').appendTo($side).on("click", closeOverlay);
		}
		function closeOverlay() {
			if (!$backdrop) return;
			$backdrop.remove();
			$backdrop = null;
			$panel.removeClass("opened").find(".dropdown-toggle").removeClass("text-muted");
			document.documentElement.style.overflowY = previousOverflow;
			if (toolbar.close_sidebar === closeOverlay) toolbar.close_sidebar = originalClose;
		}
		toolbar.setup_overlay_sidebar = openOverlay;
		$panel.on("click.akiForm", "button:not(.dropdown-toggle)", closeOverlay);
		$button.on("click", () => {
			if (mobile() && $panel.hasClass("opened")) closeOverlay();
			else toolbar.setup_sidebar_toggle($side);
		});
		let small = mobile();
		$side.toggle(small || expanded);
		updateButton();
		// Also follow the native More > Toggle Sidebar command and mobile backdrop.
		$(document.body).on("toggleSidebar.akiForm", updateButton);
		const panelObserver = new MutationObserver(updateButton);
		panelObserver.observe($panel[0], { attributes: true, attributeFilter: ["class"] });
		$(window).on("resize.akiForm", () => {
			if (small === mobile()) return;
			small = mobile();
			closeOverlay();
			$side.toggle(small);
			updateButton();
		});
		return {
			expanded: () => !small && $button.attr("aria-expanded") === "true",
			dispose() {
				panelObserver.disconnect();
				$(window).off("resize.akiForm");
				$(document.body).off("toggleSidebar.akiForm");
				closeOverlay();
				$panel.off("click.akiForm", closeOverlay).removeAttr("inert");
				if (toolbar.setup_overlay_sidebar === openOverlay) toolbar.setup_overlay_sidebar = originalOverlay;
				$button.remove();
			},
		};
	}

	// Only collapse ordinary, translated field descriptions. Frappe uses the
	// very same help box for validation, password strength and transient notices.
	const sources = ".help-box, .grid-description, .aki-field-note";
	const feedback = '.text-danger, .text-warning, [role="alert"], [role="status"], ' +
		'[aria-live="assertive"], [aria-live="polite"], [aria-invalid="true"]';
	const managed = new WeakMap();

	function fieldHelp(control) {
		const field = control.fieldobj;
		const df = field?.df;
		if (!df || field.only_input || df.hidden || df.hidden_due_to_dependency ||
			field.disp_status === "None" || control.classList.contains("hide-control")) return;
		if (!df.description && !df.documentation_url && df.fieldtype !== "HTML") return;

		const label = field.label_area?.closest?.("label") ||
			control.querySelector(":scope > .grid-field > .control-label, :scope > .form-group > .control-label");
		if (!label || !label.textContent.trim()) return;
		const native = label.querySelector(".info-trigger");
		// Never consume another control's help text from a nested grid.
		const source = control.querySelector(":scope > .form-group > .control-input-wrapper > .help-box, " +
			":scope > .checkbox > .help-box, :scope > .grid-field > .grid-description, " +
			":scope > .form-group > .aki-field-note");
		const template = document.createElement("template");
		if (source?.matches(".aki-field-note")) template.content.append(source.textContent);
		else template.innerHTML = __(df.description || "", null, df.parent);

		const text = template.content.textContent.trim();
		const regular = source && text && source.textContent.trim() === text &&
			!source.matches(".hide, .hidden, [hidden], " + feedback) &&
			!source.querySelector("button, input, [onclick], .indicator, " + feedback) &&
			df.fieldtype !== "Barcode" && df.fieldname !== "__newname" &&
			!(field.doc?.__islocal && field.meta?.autoname === "field:" + df.fieldname) &&
			!(df.fieldtype === "Select" && text === __("Please attach a file first."));
		if (!regular && !native) return;
		return {
			label, native, source: regular ? source : null,
			content: regular || df.show_description_on_click ? template.content : null,
			url: df.documentation_url,
		};
	}

	function refreshHelp(control) {
		const help = fieldHelp(control);
		const previous = managed.get(control);
		if (previous?.source && previous.source !== help?.source) {
			previous.source.classList.remove("aki-description-source");
		}
		if (previous && (!help || previous.label !== help.label || previous.native !== help.native)) {
			if (previous.native) {
				$(previous.trigger).removeClass("aki-field-help").removeAttr("aria-expanded aria-label tabindex");
			} else {
				previous.trigger.remove();
			}
			managed.delete(control);
		}
		if (!help) return;

		const { label, native, source } = help;
		let trigger = native || managed.get(control)?.trigger;
		if (!trigger?.isConnected) {
			trigger = document.createElement("button");
			trigger.type = "button";
			trigger.innerHTML = frappe.utils.icon("info", "xs");
			label.after(trigger);
		}
		if (!trigger.classList.contains("aki-field-help")) {
			trigger.classList.add("aki-field-help");
			trigger.tabIndex = 0;
			trigger.setAttribute("aria-expanded", "false");
		}
		const title = (label.querySelector(".label-area") || label).firstChild?.textContent.trim();
		trigger.setAttribute("aria-label", __("Help for {0}", [title || __(control.fieldobj.df.label)]));
		if (source && !source.classList.contains("aki-description-source")) source.classList.add("aki-description-source");
		managed.set(control, { label, native, trigger, source });
	}

	// Render text and safe documentation links, never replay inline script or
	// copy control IDs / event handlers from the original help box.
	function appendHelp(parent, node) {
		if (node.nodeType === Node.TEXT_NODE) return parent.append(node.textContent);
		if (node.nodeType !== Node.ELEMENT_NODE || node.matches("script, style")) return;
		const tag = node.localName;
		let target = parent;
		if (tag === "a" && node.hasAttribute("href")) {
			// Relative URLs in an inert <template> need the active document's base.
			target = document.createElement("a");
			target.href = node.getAttribute("href");
			if (!["http:", "https:", "mailto:"].includes(target.protocol)) {
				parent.append(node.textContent);
				return;
			}
			target.target = "_blank";
			target.rel = "noopener noreferrer";
		} else if (["b", "strong", "em", "i", "code", "br", "p", "ul", "ol", "li"].includes(tag)) {
			target = document.createElement(tag);
		}
		if (target !== parent) parent.append(target);
		for (const child of node.childNodes) appendHelp(target, child);
	}

	function dismiss() {
		clearTimeout(dismissTimer);
		if (!activeHelp) return;
		const { trigger, card, popup, visibility } = activeHelp;
		visibility.disconnect();
		trigger.setAttribute("aria-expanded", "false");
		trigger.removeAttribute("aria-describedby");
		card.popper.destroy();
		popup.remove();
		activeHelp = null;
	}

	function showHelp(trigger, pin = false) {
		clearTimeout(dismissTimer);
		if (activeHelp?.trigger === trigger) {
			if (pin && activeHelp.pinned) dismiss();
			else if (pin) activeHelp.pinned = true;
			return;
		}
		if (activeHelp?.pinned && !pin && document.activeElement !== trigger) return;
		dismiss();
		const help = fieldHelp(trigger.closest(".frappe-control"));
		if (!help) return;
		const popup = $('<div class="aki-help-popup" role="tooltip" id="aki-field-description">')
			.appendTo(trigger.closest(".modal") || document.body);
		const card = new frappe.ui.SidebarCard({
			parent: popup, trigger, popper: true, hide_icon: true, title: "", message: "",
		});
		const body = card.card.find(".sidebar-card-description")[0];
		if (help.content) {
			for (const node of help.content.childNodes) appendHelp(body, node);
		}
		if (help.url) {
			const link = document.createElement("a");
			link.href = help.url;
			link.textContent = __("View Documentation");
			if (body.textContent) body.append(document.createElement("br"));
			appendHelp(body, link);
		}
		trigger.setAttribute("aria-expanded", "true");
		trigger.setAttribute("aria-describedby", popup.attr("id"));
		// Observe only the open trigger. This also covers scrolling inside
		// Quick Entry and grids without adding scroll handlers to the page.
		const visibility = new IntersectionObserver(entries => {
			if (activeHelp?.visibility === visibility && !entries.at(-1).isIntersecting) dismiss();
		});
		activeHelp = { trigger, popup, card, visibility, pinned: pin };
		visibility.observe(trigger);
		// Keep the current field's label visible when space is available above.
		card.popper.setOptions({ placement: "top" });
		card.show();
	}

	const triggerSelector = ".aki-field-help";
	const hoverSelector = triggerSelector + ", .aki-help-popup";
	$(document)
		.on("mouseenter.akiHelp focusin.akiHelp", hoverSelector, function () {
			if (this.matches(triggerSelector)) showHelp(this);
			else clearTimeout(dismissTimer);
		})
		.on("mouseleave.akiHelp focusout.akiHelp", hoverSelector, () => {
			clearTimeout(dismissTimer);
			if (!activeHelp?.pinned) dismissTimer = setTimeout(dismiss, 230);
		});
	function dismissOutside(event) {
		if (activeHelp && !event.target.closest?.(hoverSelector)) dismiss();
	}
	document.addEventListener("pointerdown", dismissOutside, true);
	document.addEventListener("focusin", dismissOutside, true);
	// Existing InfoCard SVGs sit in a label and already have a click handler.
	// Reuse that icon, without opening a second card or toggling its checkbox.
	document.addEventListener("click", (event) => {
		const trigger = event.target.closest?.(triggerSelector);
		if (!trigger) return;
		event.preventDefault();
		event.stopPropagation();
		showHelp(trigger, true);
	}, true);
	document.addEventListener("keydown", (event) => {
		if (event.key === "Escape" && activeHelp) {
			event.preventDefault();
			event.stopPropagation();
			// Only return focus when it actually moved into the help card.
			if (activeHelp.popup[0].contains(document.activeElement)) {
				activeHelp.trigger.focus({ preventScroll: true });
			}
			dismiss();
		} else if (event.key === "Tab" && activeHelp) {
			const { trigger, popup } = activeHelp;
			const links = popup.find("a").get();
			if (!event.shiftKey && event.target === trigger && links.length) {
				event.preventDefault();
				links[0].focus();
			} else if (event.shiftKey && event.target === links[0]) {
				event.preventDefault();
				trigger.focus({ preventScroll: true });
			} else if (!event.shiftKey && event.target === links.at(-1)) {
				trigger.focus({ preventScroll: true });
				dismiss();
			}
		} else if (event.target.matches?.(".info-trigger.aki-field-help") &&
			(event.key === "Enter" || event.key === " ")) {
			event.preventDefault();
			showHelp(event.target, true);
		}
	}, true);

	function watchFields(root) {
		// Scope work to this mounted form. In particular, do not rescan grids on
		// every keystroke or observe the entire Desk / list / report tree.
		const observer = new MutationObserver((records) => {
			const controls = new Set();
			for (const { target, addedNodes } of records) {
				const element = target.nodeType === Node.ELEMENT_NODE ? target : target.parentElement;
				const owner = element?.closest(".frappe-control");
				if (owner && (element === owner || element.closest(sources + ", label, .control-label"))) {
					controls.add(owner);
				}
				for (const node of addedNodes) {
					if (node.nodeType !== Node.ELEMENT_NODE) continue;
					if (node.matches(".frappe-control")) controls.add(node);
					if (owner && node.matches(sources + ", .control-label, .form-group")) controls.add(owner);
					node.querySelectorAll(".frappe-control").forEach(el => controls.add(el));
				}
			}
			if (activeHelp && (controls.has(activeHelp.trigger.closest(".frappe-control")) ||
				!activeHelp.trigger.getClientRects().length)) dismiss();
			for (const control of controls) {
				if (control.isConnected) refreshHelp(control);
			}
		});
		root.querySelectorAll(".frappe-control").forEach(refreshHelp);
		observer.observe(root, {
			childList: true, subtree: true, characterData: true, attributes: true,
			attributeFilter: ["class", "role", "aria-live", "aria-invalid", "hidden", "onclick"],
		});
		return () => {
			observer.disconnect();
			dismiss();
		};
	}

	// Sticky form tabs and the sidebar both read --page-head-height. Set it
	// on their ancestor only, so it cannot resize the observed toolbar itself.
	function watchHeader(frm) {
		const header = frm.$wrapper.find(".page-head-content")[0];
		const layout = frm.page.main.closest(".layout-main")[0];
		if (!header || !layout) return;
		const observer = new ResizeObserver(() => {
			if (header.offsetHeight) layout.style.setProperty("--page-head-height", header.offsetHeight + "px");
		});
		observer.observe(header);
		return () => {
			observer.disconnect();
			layout.style.removeProperty("--page-head-height");
		};
	}

	// Only a populated, unambiguous naming series is redundant. Use the live
	// control as well as its DocField: scripts can replace options on company change.
	function hasSingleSeries(field, value) {
		const { df, wrapper } = field;
		if (df.fieldtype !== "Select" || df.hidden || df.hidden_due_to_dependency || df.invalid ||
			!value || wrapper.matches(".has-error, .invalid, .highlight, " + feedback) ||
			wrapper.querySelector(".has-error, .invalid, " + feedback)) return false;
		const options = typeof df.options === "string" ? df.options.split("\n") : df.options;
		if (!Array.isArray(options)) return false;
		const series = options.filter(option => !option?.disabled)
			.map(option => typeof option === "string" ? option : option?.value)
			.filter(option => typeof option === "string" && option.trim());
		if (series.length !== 1 || series[0] !== value || ["[Select]", "Loading..."].includes(value)) return false;
		const input = field.$input?.[0];
		if (!input || field.disp_status === "Read") return true;
		const choices = Array.from(input.options).filter(option => !option.disabled && option.value.trim());
		return choices.length === 1 && input.value === value && choices[0].value === value;
	}

	function watchNamingSeries(frm) {
		const field = frm.fields_dict.naming_series;
		if (!frm.is_new() || frm.meta.autoname !== "naming_series:" || field?.df.fieldtype !== "Select") return;
		const doc = frm.doc;
		const { wrapper } = field;
		const sync = () => wrapper.classList.toggle("aki-single-naming-series",
			frm.doc === doc && frm.is_new() && rejectedSeries.get(doc) !== doc.naming_series &&
			hasSingleSeries(field, doc.naming_series));
		const showRejectedSeries = (_, xhr, request) => {
			if (xhr.responseJSON?.exc_type !== "InvalidNamingSeriesError" ||
				frm !== window.cur_frm || frm.doc !== doc || !frm.is_new() ||
				!request.url?.split("?")[0].endsWith("/api/method/frappe.desk.form.save.savedocs")) return;
			let sent;
			try {
				sent = JSON.parse(new URLSearchParams(request.data).get("doc"));
			} catch {
				return;
			}
			// Match the rejected save, including the value, before touching the live control.
			if (sent?.doctype !== doc.doctype || sent.name !== doc.name || sent.naming_series !== doc.naming_series) return;
			rejectedSeries.set(doc, sent.naming_series);
			sync();
		};
		const observer = new MutationObserver(sync);
		observer.observe(wrapper, {
			subtree: true, childList: true, attributes: true,
			attributeFilter: ["class", "value", "disabled", "selected", "role", "aria-invalid", "aria-live"],
		});
		$(wrapper).on("change.akiSeries select-change.akiSeries", "select", sync);
		$(document).on("ajaxError.akiSeries", showRejectedSeries);
		sync();
		return () => {
			observer.disconnect();
			$(wrapper).off(".akiSeries");
			$(document).off("ajaxError.akiSeries", showRejectedSeries);
			wrapper.classList.remove("aki-single-naming-series");
		};
	}

	// Only reflow native Desk columns. Sections with their own markup or layout
	// (including column headings and descriptions) keep control of their space.
	const nativeSectionClasses = new Set([
		"form-section", "card-section", "visible-section", "empty-section", "hide-border", "hide-control",
	]);
	const compactFields = new Set([
		"Data", "Link", "Dynamic Link", "Select", "Date", "Datetime", "Time", "Check",
		"Int", "Float", "Currency", "Percent", "Duration", "Read Only", "Phone",
	]);

	function columnLayout(section) {
		const wrapper = section.wrapper[0];
		const body = section.body[0];
		if (!wrapper.matches(".form-section") || wrapper.closest(".akv-quality-inspection-layout") ||
			[...wrapper.classList].some(name => !nativeSectionClasses.has(name)) ||
			body.children.length !== section.columns.length || getComputedStyle(body).display !== "flex") return;

		const empty = new Set();
		const visible = [];
		for (const column of section.columns) {
			const el = column.wrapper[0];
			const form = column.form[0];
			if (el.parentElement !== body || el.children.length !== 1 || form.parentElement !== el ||
				form.classList.length || form.style.display || el.style.display) return;
			if (el.matches(".hide-control, .hide, .hidden, [hidden]")) {
				empty.add(el);
				continue;
			}
			const start = visible.length;
			for (const node of form.childNodes) {
				if (node.nodeType === Node.TEXT_NODE && !node.textContent.trim()) continue;
				if (node.nodeType !== Node.ELEMENT_NODE || node.fieldobj?.layout !== section.layout ||
					!node.matches(".frappe-control")) return;
				// Check the field itself, not its ancestors. A previously empty
				// column or inactive tab must still be able to reveal a field.
				if (getComputedStyle(node).display !== "none") visible.push(node);
			}
			if (visible.length === start) empty.add(el);
		}
		if (!empty.size || !visible.length) return;
		const compact = empty.size === section.columns.length - 1 &&
			visible.every(node => compactFields.has(node.dataset.fieldtype));
		return { empty, compact };
	}

	function applyColumns(section, layout) {
		const body = section.body[0];
		body.toggleAttribute("data-aki-fit-columns", !!layout);
		body.toggleAttribute("data-aki-compact-fields", !!layout?.compact);
		for (const column of section.columns) {
			const el = column.wrapper[0];
			el.toggleAttribute("data-aki-empty-column", !!layout?.empty.has(el));
		}
	}

	function watchColumns(frm) {
		const sections = new Map(frm.layout.sections
			.filter(section => section.columns.length > 1)
			.map(section => [section.wrapper[0], section]));
		if (!sections.size) return () => {};
		// Resolve all display rules before changing any widths. Frappe can
		// refresh dozens of sections together after applying dependencies.
		const sync = changed => {
			const layouts = Array.from(changed, section => [section, columnLayout(section)]);
			for (const [section, layout] of layouts) applyColumns(section, layout);
		};
		const observer = new MutationObserver(records => {
			const changed = new Set();
			for (const { target, type } of records) {
				// Input redraws, dropdowns and child-table rows do not move columns.
				if (type === "childList" && target.matches(".frappe-control")) continue;
				if (!target.matches(".form-section, .section-body, .form-column, .form-column > form, " +
					".form-column > form > .frappe-control")) continue;
				const section = sections.get(target.closest(".form-section"));
				if (section) changed.add(section);
			}
			if (changed.size) sync(changed);
		});
		for (const wrapper of sections.keys()) {
			observer.observe(wrapper, {
				subtree: true, childList: true, attributes: true, attributeFilter: ["class", "style", "hidden"],
			});
		}

		let resizeFrame = null;
		const syncOnResize = () => {
			if (resizeFrame !== null) return;
			resizeFrame = requestAnimationFrame(() => {
				resizeFrame = null;
				sync(sections.values());
			});
		};
		let formWidth;
		const resize = new ResizeObserver(([entry]) => {
			const width = entry.contentRect.width;
			if (width === formWidth) return;
			formWidth = width;
			syncOnResize();
		});
		resize.observe(frm.page.main[0]);
		// Viewport media queries can change visibility even at a fixed form width.
		window.addEventListener("resize", syncOnResize);
		sync(sections.values());
		return () => {
			observer.disconnect();
			resize.disconnect();
			window.removeEventListener("resize", syncOnResize);
			if (resizeFrame !== null) cancelAnimationFrame(resizeFrame);
			for (const section of sections.values()) applyColumns(section, null);
		};
	}

	function unmount() {
		if (!current) return;
		current.sidebar?.dispose();
		current.stopHeader?.();
		current.stopColumns();
		current.stopSeries?.();
		current.stopWatching();
		current = null;
	}

	$(document).on("form-refresh.akiLayout", (_, frm) => {
		if (window.cur_frm && window.cur_frm !== frm) return;
		const same = current?.frm === frm && current.name === frm.doc.name;
		const expanded = same && current.sidebar?.expanded();
		unmount();
		frm.$wrapper.addClass("aki-document-form");
		current = {
			frm, name: frm.doc.name,
			sidebar: mountSidebar(frm, expanded),
			stopHeader: watchHeader(frm),
			stopSeries: watchNamingSeries(frm),
			stopColumns: watchColumns(frm),
			stopWatching: watchFields(frm.page.main[0]),
		};
	}).on("form-unload.akiLayout", (_, frm) => {
		if (current?.frm === frm) unmount();
	}).on("frappe.ui.Dialog:shown.akiLayout", () => {
		dismiss();
		const dialog = window.cur_dialog;
		if (frappe.ui.form.QuickEntryForm && dialog instanceof frappe.ui.form.QuickEntryForm) {
			dialog.$wrapper.one("hidden.bs.modal", watchFields(dialog.$wrapper[0]));
		}
	});
})();
