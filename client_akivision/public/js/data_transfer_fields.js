(() => {
	const bind_field_hints = ($modal) => {
		const modal = $modal[0];
		const option_selector = ".client-inline-template-option";
		const description_selector = "[data-template-field-description]";
		const described_option_selector = `${option_selector}:has(${description_selector})`;
		let active_option = null;
		let active_tooltip = null;
		let hovered_option = null;
		let focused_option = null;
		let show_frame = 0;
		let hover_timer = 0;

		const close_tooltip = () => {
			window.clearTimeout(hover_timer);
			if (!active_option) return;
			if (show_frame) {
				window.cancelAnimationFrame(show_frame);
				show_frame = 0;
			} else {
				$(active_option).tooltip("hide").tooltip("dispose");
			}
			active_option = null;
			active_tooltip = null;
		};

		const hide = () => {
			hovered_option = null;
			focused_option = null;
			close_tooltip();
		};

		const show = (option) => {
			if (active_option === option) {
				window.clearTimeout(hover_timer);
				return;
			}
			close_tooltip();
			const hint = option?.querySelector(description_selector)?.textContent;
			if (!hint) return;

			active_option = option;
			// Let the browser scroll a newly focused field into view before positioning the tooltip.
			show_frame = window.requestAnimationFrame(() => {
				show_frame = 0;
				$(option).tooltip({
					title: hint,
					placement: "top",
					boundary: "viewport",
					container: document.body,
					trigger: "manual",
					animation: false,
					customClass: "client-inline-template-tooltip",
				}).tooltip("show");
				active_tooltip = document.getElementById(option.getAttribute("aria-describedby"));
				$(active_tooltip).on("pointerleave", schedule_hover_update);
			});
		};

		const schedule_hover_update = () => {
			window.clearTimeout(hover_timer);
			// Allow the pointer to cross from the option to the tooltip mounted outside the field list.
			hover_timer = window.setTimeout(() => {
				if (!active_tooltip?.matches(":hover")) show(hovered_option || focused_option);
			}, 150);
		};

		$modal
			// A layout change can uncover an option under a stationary pointer after Escape.
			.on("pointermove.inlineTemplateHint", described_option_selector, function (event) {
				if (hovered_option === this || event.originalEvent?.pointerType === "touch") return;
				hovered_option = this;
				if (active_option && active_option !== this) schedule_hover_update();
				else show(this);
			})
			.on("pointerleave.inlineTemplateHint", described_option_selector, function () {
				if (hovered_option !== this) return;
				hovered_option = null;
				schedule_hover_update();
			})
			.on("focusin.inlineTemplateHint", described_option_selector, function (event) {
				if (!event.target.matches(":focus-visible")) return;
				focused_option = this;
				show(this);
			})
			.on("focusout.inlineTemplateHint", described_option_selector, function (event) {
				if (focused_option !== this || this.contains(event.relatedTarget)) return;
				focused_option = null;
				schedule_hover_update();
			})
			.on("click.inlineTemplateHint", (event) => {
				const button = event.target.closest(".client-inline-template-field-help");
				if (button) {
					show(button.closest(option_selector));
				} else if (active_option && !active_option.contains(event.target)) {
					hide();
				}
			});

		const dismiss_on_escape = (event) => {
			if (event.key !== "Escape" || !active_option) return;
			event.preventDefault();
			event.stopPropagation();
			hide();
		};

		const dismiss_on_scroll = () => {
			if (!show_frame) hide();
		};
		modal.addEventListener("scroll", dismiss_on_scroll, true);
		modal.addEventListener("toggle", hide, true);
		document.addEventListener("keydown", dismiss_on_escape, true);

		return {
			hide,
			dispose() {
				hide();
				$modal.off(".inlineTemplateHint");
				modal.removeEventListener("scroll", dismiss_on_scroll, true);
				modal.removeEventListener("toggle", hide, true);
				document.removeEventListener("keydown", dismiss_on_escape, true);
			},
		};
	};


	// A field is identified by its parent table field and its own fieldname.
	// Two child tables can use the same DocType on one document.
	const ns = window.client_akivision ||= {};
	ns.transfer_field_picker = function ($root, groups, {show_readonly = false} = {}) {
		const escape = (value) => frappe.utils.escape_html(String(value ?? ""));
		const hints = bind_field_hints($root);
		const groups_html = groups.map((group, index) => `
			<details class="data-import-field-group" ${index === 0 ? "open" : ""}>
				<summary><strong>${escape(__(group.label))}</strong><span class="data-import-group-count"></span></summary>
				<div class="data-import-field-picker">${group.fields.map((field) => {
					const label = escape(__(field.label || field.fieldname));
					const hint = field.import_hint ? escape(__(field.import_hint)) : "";
					const id = hint ? frappe.dom.get_unique_id() : "";
					const description = id ? `aria-describedby="${id}"` : "";
					const disabled = !(field.selectable ?? field.writable) || field.locked;
					return `<div class="client-inline-template-option" data-name="${escape(field.fieldname)}">
						<label><input type="checkbox" data-group="${escape(group.key)}" data-fieldname="${escape(field.fieldname)}"
							${disabled ? "disabled" : ""} ${field.default_selected ? "checked" : ""} ${description}>
							<span class="client-inline-template-field-label">${label}${field.input_required ? " *" : ""}</span></label>
						${hint ? `<button type="button" class="client-inline-template-field-help" tabindex="${disabled ? 0 : -1}"
							aria-label="${label} · ${escape(__("Help"))}" ${description}>${frappe.utils.icon("info", "sm")}</button>
							<span id="${id}" data-template-field-description hidden>${hint}</span>` : ""}
					</div>`;
				}).join("")}</div>
			</details>`).join("");
		$root.addClass("aki-transfer-fields").html(`
			<div class="client-import-fields-toolbar">
				<span data-role="template-selected-count" aria-live="polite"></span>
				<input type="search" class="form-control input-xs" data-role="field-search"
					placeholder="${escape(__("Search fields"))}" aria-label="${escape(__("Search fields"))}">
				<label><input type="checkbox" data-role="selected-only"> ${escape(__("Selected only"))}</label>
				${show_readonly ? `<label><input type="checkbox" data-role="show-readonly"> ${escape(__("Show read-only fields"))}</label>` : ""}
				<button type="button" class="btn btn-default btn-xs" data-role="template-select-all">${escape(__("Select visible fields"))}</button>
				<button type="button" class="btn btn-default btn-xs" data-role="template-clear-all">${escape(__("Clear visible fields"))}</button>
			</div>${groups_html}<p data-role="no-fields" class="text-muted" hidden>${escape(__("No matching fields"))}</p>`);
		const sections = $root.find("details").toArray();
		const entries = sections.map((section, index) => Array.from(section.querySelectorAll(".client-inline-template-option"), (el, i) => {
			const field = groups[index].fields[i];
			return {el, input: el.querySelector("input"), field, search: (field.fieldname + " " + __(field.label)).toLowerCase()};
		}));
		let saved_open = null;
		function update() {
			const term = $root.find('[data-role="field-search"]').val().trim().toLowerCase();
			const selected_only = $root.find('[data-role="selected-only"]').prop("checked");
			const readonly = $root.find('[data-role="show-readonly"]').prop("checked");
			if (term && !saved_open) saved_open = sections.map(section => section.open);
			let total = 0;
			for (const [index, fields] of entries.entries()) {
				const identity = fields.find(entry => entry.field.child_identity);
				if (identity) identity.input.checked = fields.some(e => e !== identity && e.input.checked);
				let visible = 0, count = 0;
				for (const {el, input, field, search} of fields) {
					el.hidden = !(search.includes(term) && (!selected_only || input.checked) && (field.selectable || field.writable || readonly));
					if (!el.hidden) visible++;
					if (input.checked) count++;
				}
				const section = sections[index];
				section.hidden = visible === 0;
				if (term && visible) section.open = true;
				else if (!term && saved_open) section.open = saved_open[index];
				section.querySelector(".data-import-group-count").textContent = count;
				total += count;
			}
			if (!term) saved_open = null;
			$root.find('[data-role="template-selected-count"]').text(__("{0} fields selected", [total]));
			$root.find('[data-role="no-fields"]').prop("hidden", sections.some(s => !s.hidden));
		}
		$root.on("input.transfer", '[data-role="field-search"]', update)
			.on("change.transfer", "input[type=checkbox]", update)
			.on("click.transfer", '[data-role="template-select-all"], [data-role="template-clear-all"]', function () {
				const checked = this.dataset.role === "template-select-all";
				for (const [i, fields] of entries.entries()) {
					if (!sections[i].open || sections[i].hidden) continue;
					for (const {el, input} of fields) if (!el.hidden && !input.disabled) input.checked = checked;
				}
				update();
			});
		update();
		return {
			selected() {
				const result = {};
				for (const fields of entries) for (const {field, input} of fields) {
					if ((field.selectable ?? field.writable) && input.checked) (result[input.dataset.group] ||= []).push(field.fieldname);
				}
				return result;
			},
			hide_hint: hints.hide,
			dispose() { hints.dispose(); $root.off(".transfer"); },
		};
	};
})();
