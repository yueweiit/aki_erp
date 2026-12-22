(function () {
	if (window.__custom_filters_desk_tabs_loaded) return;
	window.__custom_filters_desk_tabs_loaded = true;

	const DESK_TABS_VERSION = "2026.12.22.2";
	const AUTO_PIN_MIGRATION_VERSION = 2;
	const MAX_TABS = 20;
	const VISIBLE_TAB_LIMIT = 7;
	const STORAGE_VERSION = 1;
	const BAR_ID = "custom-filters-desk-tabs-bar";
	const MENU_ID = "custom-filters-desk-tabs-menu";
	const OVERFLOW_MENU_ID = "custom-filters-desk-tabs-overflow-menu";
	const LOADED_CLASS = "custom-filters-desk-tabs-ready";
	const LIST_VIEWS = ["List", "Kanban", "Report", "Tree", "Calendar", "Gantt", "Dashboard", "Image", "Inbox", "Map"];
	const USER_EDITED_FORM = "__custom_filters_user_edited";

	function translate(text, args) {
		if (typeof __ === "function") return __(text, args);
		return text;
	}

	function normalize_route(route) {
		return (route || (window.frappe && frappe.get_route ? frappe.get_route() : []) || [])
			.map(function (part) {
				// Frappe route components are already decoded. A document name
				// may contain a literal percent sign (for example, 13% tax).
				return String(part || "").trim();
			})
			.filter(Boolean);
	}

	function route_key(route) {
		return normalize_route(route).join("/");
	}

	function is_same_route(left, right) {
		return route_key(left) === route_key(right);
	}

	function has_app_home() {
		return typeof window.custom_filters_open_desk_home === "function";
	}

	function is_ignored_route(route) {
		if (!route || !route.length) return true;
		const first = String(route[0]).toLowerCase();
		return ["login", "logout", "setup-wizard"].includes(first);
	}

	function storage_key() {
		const site = window.location.host || "site";
		// DOMContentLoaded can run before Desk copies the boot user into the session.
		const user = frappe.boot?.user?.name || frappe.session?.user || "Guest";
		return `custom_filters:desk_tabs:v${STORAGE_VERSION}:${site}:${user}`;
	}

	function classify_route(route) {
		const view = route[0];
		if (view === "Form") return route[2] && route[2].startsWith("new-") ? "form_new" : "form";
		if (view === "Workspaces") return "workspace";
		if (view === "query-report") return "query_report";
		if (LIST_VIEWS.includes(view)) return "list";
		return "page";
	}

	function get_doctype(route) {
		if (!route || !route.length) return null;
		if (route[0] === "Form" || LIST_VIEWS.includes(route[0])) return route[1] || null;
		return null;
	}

	function get_docname(route) {
		return route && route[0] === "Form" ? route[2] || null : null;
	}

	function strip_html(value) {
		const text = String(value || "");
		if (!text.includes("<")) return text;
		const tmp = document.createElement("div");
		tmp.innerHTML = text;
		return tmp.textContent || tmp.innerText || "";
	}

	function resolve_form_title(route) {
		const doctype = route[1];
		const docname = route[2];
		const translated_doctype = translate(doctype || "Document");

		if (docname && docname.startsWith("new-")) {
			return translate("New {0}", [translated_doctype]);
		}

		if (window.cur_frm && cur_frm.doctype === doctype && cur_frm.docname === docname) {
			if (typeof cur_frm.get_title === "function") {
				const title = strip_html(cur_frm.get_title());
				if (title) return title;
			}

			const doc = cur_frm.doc || {};
			return doc.__title || doc.title || doc.name || docname || translated_doctype;
		}

		return docname || translated_doctype;
	}

	function resolve_page_title(route) {
		const page_name = route[route.length - 1];
		const page_info = window.frappe && frappe.boot && frappe.boot.page_info && frappe.boot.page_info[page_name];
		const page_doc = window.locals && locals.Page && locals.Page[page_name];
		const loaded_page = window.frappe && frappe.pages && frappe.pages[page_name];
		const title = (page_info && page_info.title)
			|| (page_doc && page_doc.title)
			|| (loaded_page && loaded_page.label)
			|| page_name
			|| "Page";
		return translate(title);
	}

	function resolve_title(route) {
		const view = route[0];
		const doctype = route[1];
		const name = route[2];

		if (view === "Form") return resolve_form_title(route);
		if (view === "Workspaces") return translate(route[2] || route[1] || "Home");
		if (view === "query-report") return translate(doctype || "Report");

		if (LIST_VIEWS.includes(view)) {
			const base = translate(doctype || view);
			return view === "List" ? base : `${base} ${translate(view)}`;
		}

		if (view === "app" || view === "desk") return translate(name || doctype || view);
		return resolve_page_title(route);
	}

	// 表单类标签显示为「单据类型 + 名称」（如“销售发票 客户1”），与面包屑后两段一致；
	// tab.title 只存名称部分，渲染时拼接前缀，旧持久化数据无需迁移。
	function display_title(tab) {
		if (!tab) return "";
		if (tab.type === "form" && tab.doctype) {
			const doctype_label = translate(tab.doctype);
			const name = String(tab.title || "").trim();
			if (!name || name === doctype_label) return doctype_label;
			if (name.toLowerCase().startsWith((doctype_label + " ").toLowerCase())) return name;
			return `${doctype_label} ${name}`;
		}
		return tab.title || "";
	}

	function current_route_form() {
		const route = normalize_route();
		if (route[0] !== "Form" || !window.cur_frm || cur_frm.doctype !== route[1]) return null;

		const route_docname = route[2] || "";
		const form_docname = cur_frm.docname || (cur_frm.doc && cur_frm.doc.name) || "";
		if (route_docname && !route_docname.startsWith("new-") && route_docname !== form_docname) return null;
		return cur_frm;
	}

	function mark_current_form_edited(event) {
		if (!event.isTrusted || !event.target || !event.target.closest(".form-page")) return;
		const frm = current_route_form();
		if (frm) frm[USER_EDITED_FORM] = true;
	}

	document.addEventListener("input", mark_current_form_edited, true);
	document.addEventListener("change", mark_current_form_edited, true);

	function current_form_dirty() {
		const frm = current_route_form();
		if (!frm) return false;
		const dirty = typeof frm.is_dirty === "function" ? !!frm.is_dirty() : !!frm.dirty;
		if (!dirty) return false;

		const is_new = typeof frm.is_new === "function"
			? frm.is_new()
			: !!(frm.doc && frm.doc.__islocal);
		return !is_new || !!frm[USER_EDITED_FORM];
	}

	function warn_before_unload(event) {
		if (!current_form_dirty()) return;
		event.preventDefault();
		event.returnValue = "";
	}

	// An embedded form still warns about unsaved changes. Its routes
	// should not be added to the outer Desk's tabs.
	if (window.frameElement?.hasAttribute("data-frappe-embedded-desk")) {
		window.addEventListener("beforeunload", warn_before_unload);
		return;
	}

	function confirm_leave_if_dirty() {
		if (!current_form_dirty()) return Promise.resolve(true);
		return new Promise(function (resolve) {
			frappe.confirm(
				translate("The current form has unsaved changes that may be lost. Do you want to continue?"),
				function () { resolve(true); },
				function () { resolve(false); }
			);
		});
	}

	function make_tab(route) {
		const normalized = normalize_route(route);
		const key = route_key(normalized);
		return {
			id: key,
			route: normalized,
			route_key: key,
			title: resolve_title(normalized),
			type: classify_route(normalized),
			doctype: get_doctype(normalized),
			docname: get_docname(normalized),
			pinned: false,
			last_accessed: Date.now(),
		};
	}

	function compact_tab(tab) {
		return {
			id: tab.id,
			route: tab.route,
			route_key: tab.route_key,
			title: tab.title,
			type: tab.type,
			doctype: tab.doctype,
			docname: tab.docname,
			pinned: !!tab.pinned,
			last_accessed: tab.last_accessed || Date.now(),
		};
	}

	function can_use_clipboard() {
		return window.navigator && navigator.clipboard && typeof navigator.clipboard.writeText === "function";
	}

	function copy_text(text) {
		if (can_use_clipboard()) {
			return navigator.clipboard.writeText(text);
		}

		return new Promise(function (resolve, reject) {
			try {
				const textarea = document.createElement("textarea");
				textarea.value = text;
				textarea.setAttribute("readonly", "readonly");
				textarea.style.position = "fixed";
				textarea.style.left = "-9999px";
				document.body.appendChild(textarea);
				textarea.select();
				document.execCommand("copy");
				document.body.removeChild(textarea);
				resolve();
			} catch (error) {
				reject(error);
			}
		});
	}

	class DeskTabsController {
		constructor() {
			this.state = { tabs: [], active_route_key: null };
			this.container = null;
			this.menu = null;
			this.overflow_menu = null;
			this.last_route_key = null;
			this.navigating = false;
			this.navigation_timer = null;
			this.route_frame = null;
			this.menu_trigger = null;
			this.overflow_trigger = null;
			this.bound = false;
			this.pill = null;
			this.pill_frame = null;
			this.entering_key = null;
			this.drag = null;
			this.suppress_click = false;
			this.reduced_motion = window.matchMedia
				? window.matchMedia("(prefers-reduced-motion: reduce)")
				: { matches: false };
			this.save_state = frappe.utils.debounce(() => this.persist(), 300);
		}

		init() {
			if (this.bound) return;
			this.bound = true;
			this.restore();
			this.container = this.ensure_container();
			this.menu = this.ensure_menu();
			this.overflow_menu = this.ensure_overflow_menu();
			this.bind_events();
			this.bind_route();
			this.bind_beforeunload();
			this.on_route_change();
			this.render();
			document.body.classList.add(LOADED_CLASS);
			console.info(`[custom_filters desk_tabs] version ${DESK_TABS_VERSION}`);
		}

		ensure_container() {
			let el = document.getElementById(BAR_ID);
			if (!el) {
				el = document.createElement("div");
				el.id = BAR_ID;
				el.className = "custom-filters-desk-tabs-bar";
				el.setAttribute("role", "tablist");
			}

			if (!this.pill) {
				this.pill = document.createElement("div");
				this.pill.className = "custom-filters-desk-tabs-pill";
				this.pill.setAttribute("aria-hidden", "true");
			}

			const body = document.querySelector("#body") || document.body;
			if (el.parentNode !== body || body.firstElementChild !== el) {
				body.insertBefore(el, body.firstElementChild || null);
			}

			return el;
		}

		ensure_menu() {
			let menu = document.getElementById(MENU_ID);
			if (menu) return menu;

			menu = document.createElement("div");
			menu.id = MENU_ID;
			menu.className = "custom-filters-desk-tabs-menu";
			menu.setAttribute("role", "menu");
			document.body.appendChild(menu);
			return menu;
		}

		ensure_overflow_menu() {
			let menu = document.getElementById(OVERFLOW_MENU_ID);
			if (menu) return menu;

			menu = document.createElement("div");
			menu.id = OVERFLOW_MENU_ID;
			menu.className = "custom-filters-desk-tabs-overflow-menu";
			menu.setAttribute("role", "menu");
			document.body.appendChild(menu);
			return menu;
		}

		bind_events() {
			this.container.addEventListener("click", async (event) => {
				if (this.suppress_click) {
					this.suppress_click = false;
					event.preventDefault();
					event.stopPropagation();
					return;
				}

				const overflow_toggle = event.target.closest(".custom-filters-desk-tabs-overflow-toggle");
				if (overflow_toggle) {
					event.preventDefault();
					event.stopPropagation();
					this.toggle_overflow_menu(overflow_toggle);
					return;
				}

				const close = event.target.closest(".custom-filters-desk-tab-close");
				const item = event.target.closest(".custom-filters-desk-tab");
				if (!item) return;

				const key = item.dataset.routeKey;
				if (close) {
					event.stopPropagation();
					await this.close_tab(key);
					return;
				}

				await this.activate_tab(key);
			});

			this.container.addEventListener("contextmenu", (event) => {
				const item = event.target.closest(".custom-filters-desk-tab");
				if (!item) return;
				event.preventDefault();
				this.open_menu(item.dataset.routeKey, event.clientX, event.clientY, item);
			});

			this.container.addEventListener("auxclick", (event) => {
				if (event.button !== 1) return;
				const item = event.target.closest(".custom-filters-desk-tab");
				if (!item) return;
				event.preventDefault();
				this.close_tab(item.dataset.routeKey);
			});

			this.container.addEventListener("pointerdown", (event) => this.on_tab_pointerdown(event));

			this.container.addEventListener("wheel", (event) => {
				if (Math.abs(event.deltaY) <= Math.abs(event.deltaX)) return;
				if (this.container.scrollWidth <= this.container.clientWidth) return;
				event.preventDefault();
				const unit = event.deltaMode === 1 ? 16 : 1;
				this.container.scrollLeft += event.deltaY * unit;
			}, { passive: false });

			this.container.addEventListener("keydown", (event) => {
				const overflow_toggle = event.target.closest(".custom-filters-desk-tabs-overflow-toggle");
				if (overflow_toggle && ["Enter", " "].includes(event.key)) {
					event.preventDefault();
					this.toggle_overflow_menu(overflow_toggle);
					return;
				}

				const item = event.target.closest(".custom-filters-desk-tab");
				if (!item) return;

				if (event.key === "ContextMenu" || (event.shiftKey && event.key === "F10")) {
					event.preventDefault();
					const rect = item.getBoundingClientRect();
					this.open_menu(item.dataset.routeKey, rect.left, rect.bottom, item);
					return;
				}

				if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
				event.preventDefault();
				const tabs = [...this.container.querySelectorAll(".custom-filters-desk-tab")];
				const current_index = tabs.indexOf(item);
				if (current_index < 0 || !tabs.length) return;

				let target_index = current_index;
				if (event.key === "ArrowLeft") target_index = (current_index - 1 + tabs.length) % tabs.length;
				if (event.key === "ArrowRight") target_index = (current_index + 1) % tabs.length;
				if (event.key === "Home") target_index = 0;
				if (event.key === "End") target_index = tabs.length - 1;
				tabs[target_index].focus();
			});

			this.menu.addEventListener("click", async (event) => {
				const action = event.target.closest("[data-action]");
				if (!action) return;
				event.preventDefault();
				const key = this.menu.dataset.routeKey;
				this.close_menu();
				await this.handle_menu_action(key, action.dataset.action);
			});

			this.menu.addEventListener("keydown", (event) => {
				this.handle_menu_keydown(this.menu, event);
			});

			this.overflow_menu.addEventListener("click", async (event) => {
				const item = event.target.closest(".custom-filters-desk-tabs-overflow-item");
				if (!item) return;
				event.preventDefault();
				const key = item.dataset.routeKey;
				this.close_overflow_menu();
				await this.activate_tab(key);
			});

			this.overflow_menu.addEventListener("keydown", (event) => {
				if (["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) {
					this.handle_menu_keydown(this.overflow_menu, event);
				}
			});

			document.addEventListener("keydown", (event) => {
				if (event.key !== "Escape") return;
				if (this.drag) {
					event.preventDefault();
					this.finish_drag(false);
					return;
				}
				if (!this.menu.classList.contains("show") && !this.overflow_menu.classList.contains("show")) return;
				event.preventDefault();
				this.close_menus(true);
			});

			document.addEventListener("click", (event) => {
				if (!this.menu.contains(event.target)) this.close_menu();
				if (!this.overflow_menu.contains(event.target) && !event.target.closest(".custom-filters-desk-tabs-overflow-toggle")) {
					this.close_overflow_menu();
				}
			});
			window.addEventListener("scroll", (event) => {
				if (this.menu.contains(event.target) || this.overflow_menu.contains(event.target)) return;
				this.close_menus();
			}, true);
			window.addEventListener("resize", () => {
				this.close_menus();
				this.schedule_pill_update();
			});
		}

		bind_route() {
			frappe.router.on("change", () => {
				if (this.route_frame) return;
				this.route_frame = window.requestAnimationFrame(() => {
					this.route_frame = null;
					this.on_route_change();
				});
			});
		}

		bind_beforeunload() {
			window.addEventListener("beforeunload", warn_before_unload);
		}

		on_route_change() {
			this.clear_navigation_lock();
			const route = normalize_route(frappe.get_route());
			if (route[0]?.toLowerCase() === "desktop" && has_app_home()) {
				// A chooser may use the desktop shell without having a tab of its own.
				this.state.active_route_key = null;
				this.last_route_key = null;
				this.close_menus();
				this.render();
				this.save_state();
				return;
			}
			if (is_ignored_route(route)) return;

			const key = route_key(route);
			if (!key || key === this.last_route_key) return;

			const previous_active_key = this.state.active_route_key;
			const previous_active_tab = this.find_tab(previous_active_key);
			this.last_route_key = key;
			this.state.active_route_key = key;
			this.container = this.ensure_container();
			this.close_menus();

			let tab = this.find_tab(key);
			const can_upgrade_draft = previous_active_tab
				&& previous_active_tab.route_key !== key
				&& previous_active_tab.type === "form_new"
				&& route[0] === "Form"
				&& route[2]
				&& !route[2].startsWith("new-")
				&& previous_active_tab.doctype === route[1];

			if (can_upgrade_draft && tab) {
				this.state.tabs = this.state.tabs.filter((item) => item.route_key !== previous_active_key);
				this.update_tab_from_route(tab, route, true);
			} else if (can_upgrade_draft) {
				tab = previous_active_tab;
				this.update_tab_from_route(tab, route, false);
			} else if (!tab) {
				tab = make_tab(route);
				this.state.tabs.push(tab);
				this.entering_key = tab.route_key;
			} else {
				this.update_tab_from_route(tab, route, true);
			}

			this.trim_tabs();
			this.render();
			this.save_state();
		}

		find_tab(key) {
			return this.state.tabs.find(function (tab) {
				return tab.route_key === key;
			});
		}

		update_tab_from_route(tab, route, refresh_accessed) {
			const normalized = normalize_route(route);
			const key = route_key(normalized);
			tab.id = key;
			tab.route = normalized;
			tab.route_key = key;
			tab.title = resolve_title(normalized);
			tab.type = classify_route(normalized);
			tab.doctype = get_doctype(normalized);
			tab.docname = get_docname(normalized);
			if (refresh_accessed) tab.last_accessed = Date.now();
		}

		async activate_tab(key) {
			const tab = this.find_tab(key);
			if (!tab || key === route_key(frappe.get_route())) return;

			const ok = await confirm_leave_if_dirty();
			if (!ok) return;

			this.navigate(tab.route);
		}

		async close_tab(key, options) {
			const opts = options || {};
			const tab = this.find_tab(key);
			if (!tab || (tab.pinned && !opts.force)) return false;

			const is_current = key === route_key(frappe.get_route());
			if (is_current && !opts.skip_dirty_check) {
				const ok = await confirm_leave_if_dirty();
				if (!ok) return false;
			}

			await this.animate_tabs_out([key]);

			const closing_index = this.state.tabs.findIndex((item) => item.route_key === key);
			this.state.tabs = this.state.tabs.filter(function (item) {
				return item.route_key !== key;
			});

			if (is_current) {
				const next = this.get_adjacent_tab(closing_index);
				if (next) {
					this.state.active_route_key = next.route_key;
					this.navigate(next.route);
				}
				else this.ensure_desktop_tab();
			}

			this.render();
			this.save_state();
			return true;
		}

		async close_tabs(keys) {
			const current_key = route_key(frappe.get_route());
			const includes_current = keys.includes(current_key);
			const current_index = this.state.tabs.findIndex((tab) => tab.route_key === current_key);
			if (includes_current) {
				const ok = await confirm_leave_if_dirty();
				if (!ok) return;
			}

			const closing_keys = this.state.tabs
				.filter((tab) => !tab.pinned && keys.includes(tab.route_key))
				.map((tab) => tab.route_key);
			await this.animate_tabs_out(closing_keys);

			const key_set = new Set(keys);
			this.state.tabs = this.state.tabs.filter(function (tab) {
				return tab.pinned || !key_set.has(tab.route_key);
			});

			if (includes_current) {
				const next = this.get_adjacent_tab(current_index);
				if (next) {
					this.state.active_route_key = next.route_key;
					this.navigate(next.route);
				}
				else this.ensure_desktop_tab();
			}

			this.render();
			this.save_state();
		}

		get_adjacent_tab(previous_index) {
			if (!this.state.tabs.length) return null;
			return this.state.tabs[previous_index] || this.state.tabs[previous_index - 1] || null;
		}

		ensure_desktop_tab() {
			// An app may resolve home to a list, a report or a page. Let the
			// resulting route create its own tab, including a same-page refresh.
			if (has_app_home()) {
				this.state.active_route_key = null;
				this.last_route_key = null;
				window.custom_filters_open_desk_home();
				return;
			}
			const route = ["desktop"];
			const key = route_key(route);
			let tab = this.find_tab(key);
			if (!tab) {
				tab = make_tab(route);
				this.state.tabs.push(tab);
			}
			this.state.active_route_key = key;

			if (is_same_route(route, frappe.get_route())) {
				this.last_route_key = key;
				return;
			}

			this.last_route_key = null;
			this.navigate(route);
		}

		navigate(route) {
			const target = normalize_route(route);
			if (!target.length || is_same_route(target, frappe.get_route()) || this.navigating) return;

			this.navigating = true;
			window.clearTimeout(this.navigation_timer);
			this.navigation_timer = window.setTimeout(() => this.clear_navigation_lock(), 3000);
			Promise.resolve(frappe.set_route(target)).catch(() => this.clear_navigation_lock());
		}

		clear_navigation_lock() {
			this.navigating = false;
			if (this.navigation_timer) window.clearTimeout(this.navigation_timer);
			this.navigation_timer = null;
		}

		trim_tabs() {
			const normal_count = this.state.tabs.filter(function (tab) { return !tab.pinned; }).length;
			if (normal_count <= MAX_TABS) return;

			const removable = this.state.tabs
				.filter((tab) => !tab.pinned && tab.route_key !== this.state.active_route_key)
				.sort(function (a, b) { return (a.last_accessed || 0) - (b.last_accessed || 0); });

			while (this.state.tabs.filter(function (tab) { return !tab.pinned; }).length > MAX_TABS && removable.length) {
				const remove = removable.shift();
				this.state.tabs = this.state.tabs.filter(function (tab) {
					return tab.route_key !== remove.route_key;
				});
			}
		}

		render() {
			if (!this.container) return;
			const fragment = document.createDocumentFragment();
			const visible_tabs = this.get_visible_tabs();
			const hidden_tabs = this.get_hidden_tabs(visible_tabs);

			if (this.pill) fragment.appendChild(this.pill);

			visible_tabs.forEach((tab) => {
				fragment.appendChild(this.make_tab_element(tab));
			});

			if (hidden_tabs.length) {
				fragment.appendChild(this.make_overflow_button(hidden_tabs.length));
			}

			this.container.replaceChildren(fragment);
			this.schedule_pill_update();
			this.scroll_active_into_view();
			this.finish_entering_tab();
		}

		schedule_pill_update() {
			if (this.pill_frame) return;
			this.pill_frame = window.requestAnimationFrame(() => {
				this.pill_frame = null;
				this.update_pill();
			});
		}

		update_pill() {
			if (!this.pill || !this.container) return;
			const active = this.container.querySelector(".custom-filters-desk-tab.active");
			if (!active || active.classList.contains("is-entering") || active.classList.contains("is-closing")) {
				this.pill.style.opacity = "0";
				return;
			}

			this.pill.style.width = `${active.offsetWidth}px`;
			this.pill.style.transform = `translate(${active.offsetLeft}px, ${active.offsetTop}px)`;
			this.pill.style.opacity = "1";

			if (!this.pill.classList.contains("is-ready")) {
				// 首帧定位完成后再启用过渡，避免滑块从原点飞入
				window.requestAnimationFrame(() => this.pill.classList.add("is-ready"));
			}
		}

		scroll_active_into_view() {
			if (!this.container) return;
			const active = this.container.querySelector(".custom-filters-desk-tab.active");
			if (!active) return;
			active.scrollIntoView({
				behavior: this.reduced_motion.matches ? "auto" : "smooth",
				inline: "nearest",
				block: "nearest",
			});
		}

		finish_entering_tab() {
			if (!this.entering_key || !this.container) return;
			const entering = this.container.querySelector(".custom-filters-desk-tab.is-entering");
			this.entering_key = null;
			if (!entering) return;
			window.requestAnimationFrame(() => {
				entering.classList.remove("is-entering");
				window.setTimeout(() => this.schedule_pill_update(), 200);
			});
		}

		animate_tabs_out(keys) {
			if (!this.container || !keys.length || this.reduced_motion.matches) return Promise.resolve();

			const key_set = new Set(keys);
			const elements = [...this.container.querySelectorAll(".custom-filters-desk-tab")]
				.filter((el) => key_set.has(el.dataset.routeKey));
			if (!elements.length) return Promise.resolve();

			if (this.pill && elements.some((el) => el.classList.contains("active"))) {
				this.pill.style.opacity = "0";
			}
			elements.forEach((el) => el.classList.add("is-closing"));

			return new Promise((resolve) => window.setTimeout(resolve, 220));
		}

		on_tab_pointerdown(event) {
			if (event.button !== 0 || event.pointerType !== "mouse" || this.drag) return;
			const item = event.target.closest(".custom-filters-desk-tab");
			if (!item || event.target.closest(".custom-filters-desk-tab-close")) return;
			if (item.classList.contains("is-closing")) return;

			const slots = [...this.container.querySelectorAll(".custom-filters-desk-tab")]
				.map((el) => ({
					key: el.dataset.routeKey,
					el,
					left: el.offsetLeft,
					width: el.offsetWidth,
				}))
				.sort((a, b) => a.left - b.left);
			if (slots.length < 2) return;

			const key = item.dataset.routeKey;
			const from_index = slots.findIndex((slot) => slot.key === key);
			if (from_index < 0) return;

			const bar_left = this.container.getBoundingClientRect().left;
			const slot = slots[from_index];
			const abort = new AbortController();
			this.drag = {
				key,
				element: item,
				pointer_id: event.pointerId,
				start_client_x: event.clientX,
				last_client_x: event.clientX,
				pointer_start_x: event.clientX - bar_left + this.container.scrollLeft,
				start_left: slot.left,
				width: slot.width,
				min_left: slots[0].left,
				max_left: slots[slots.length - 1].left + slots[slots.length - 1].width - slot.width,
				slots,
				from_index,
				new_index: from_index,
				moved: false,
				scroll_velocity: 0,
				autoscroll_frame: null,
				abort,
			};

			const opts = { signal: abort.signal };
			window.addEventListener("pointermove", (e) => this.on_drag_pointermove(e), opts);
			window.addEventListener("pointerup", (e) => this.on_drag_pointerup(e), opts);
			window.addEventListener("pointercancel", (e) => this.on_drag_pointercancel(e), opts);
		}

		on_drag_pointermove(event) {
			const drag = this.drag;
			if (!drag || event.pointerId !== drag.pointer_id) return;
			drag.last_client_x = event.clientX;

			if (!drag.moved) {
				if (Math.abs(event.clientX - drag.start_client_x) < 5) return;
				drag.moved = true;
				this.container.classList.add("is-dragging");
				drag.element.classList.add("is-drag-source");
				if (drag.element.classList.contains("active") && this.pill) {
					this.pill.style.opacity = "0";
				}
				try { drag.element.setPointerCapture(drag.pointer_id); } catch (error) { /* 忽略 */ }
				drag.autoscroll_frame = window.requestAnimationFrame(() => this.drag_autoscroll_tick());
			}

			const rect = this.container.getBoundingClientRect();
			const edge = 28;
			drag.scroll_velocity = 0;
			if (this.container.scrollWidth > this.container.clientWidth) {
				const dist_left = event.clientX - rect.left;
				const dist_right = rect.right - event.clientX;
				if (dist_left < edge) drag.scroll_velocity = -Math.ceil(((edge - dist_left) / edge) * 10);
				else if (dist_right < edge) drag.scroll_velocity = Math.ceil(((edge - dist_right) / edge) * 10);
			}

			this.update_drag_position(event.clientX);
		}

		on_drag_pointerup(event) {
			if (!this.drag || event.pointerId !== this.drag.pointer_id) return;
			this.finish_drag(true);
		}

		on_drag_pointercancel(event) {
			if (!this.drag || event.pointerId !== this.drag.pointer_id) return;
			this.finish_drag(false);
		}

		drag_autoscroll_tick() {
			const drag = this.drag;
			if (!drag) return;
			if (drag.scroll_velocity) {
				this.container.scrollLeft += drag.scroll_velocity;
				this.update_drag_position(drag.last_client_x);
			}
			drag.autoscroll_frame = window.requestAnimationFrame(() => this.drag_autoscroll_tick());
		}

		update_drag_position(client_x) {
			const drag = this.drag;
			if (!drag || !drag.moved) return;

			const bar_left = this.container.getBoundingClientRect().left;
			const pointer_x = client_x - bar_left + this.container.scrollLeft;
			let target_left = drag.start_left + (pointer_x - drag.pointer_start_x);
			target_left = Math.max(drag.min_left, Math.min(drag.max_left, target_left));
			drag.element.style.transform = `translateX(${target_left - drag.start_left}px)`;

			const center = target_left + drag.width / 2;
			let new_index = 0;
			drag.slots.forEach((slot) => {
				if (slot.key !== drag.key && slot.left + slot.width / 2 < center) new_index += 1;
			});

			if (new_index !== drag.new_index) {
				drag.new_index = new_index;
				this.layout_drag_siblings();
			}
		}

		layout_drag_siblings() {
			const drag = this.drag;
			if (!drag) return;
			drag.slots.forEach((slot, index) => {
				if (slot.key === drag.key) return;
				let target = index;
				if (drag.from_index < drag.new_index && index > drag.from_index && index <= drag.new_index) {
					target = index - 1;
				} else if (drag.new_index < drag.from_index && index >= drag.new_index && index < drag.from_index) {
					target = index + 1;
				}
				const shift = drag.slots[target].left - slot.left;
				slot.el.style.transform = shift ? `translateX(${shift}px)` : "";
			});
		}

		finish_drag(commit) {
			const drag = this.drag;
			if (!drag) return;
			this.drag = null;
			drag.abort.abort();
			if (drag.autoscroll_frame) window.cancelAnimationFrame(drag.autoscroll_frame);

			if (!drag.moved) return;

			try { drag.element.releasePointerCapture(drag.pointer_id); } catch (error) { /* 忽略 */ }
			this.container.classList.remove("is-dragging");

			if (commit && drag.new_index !== drag.from_index) {
				const visible_keys = drag.slots.map((slot) => slot.key);
				const order = visible_keys.filter((key) => key !== drag.key);
				order.splice(drag.new_index, 0, drag.key);

				const visible_set = new Set(visible_keys);
				const by_key = new Map(this.state.tabs.map((tab) => [tab.route_key, tab]));
				const ordered = order.map((key) => by_key.get(key)).filter(Boolean);
				let slot_pos = 0;
				this.state.tabs = this.state.tabs.map((tab) =>
					visible_set.has(tab.route_key) ? ordered[slot_pos++] || tab : tab
				);
				this.save_state();
			}

			this.suppress_click = true;
			window.setTimeout(() => { this.suppress_click = false; }, 0);
			this.render();
		}

		get_visible_tabs() {
			if (this.state.tabs.length <= VISIBLE_TAB_LIMIT) return this.state.tabs;

			const keys = new Set();
			if (this.state.active_route_key) keys.add(this.state.active_route_key);

			const pinned = this.state.tabs.filter(function (tab) {
				return tab.pinned;
			});
			for (const tab of pinned) {
				if (keys.size >= VISIBLE_TAB_LIMIT) break;
				keys.add(tab.route_key);
			}

			const recent = [...this.state.tabs].sort(function (a, b) {
				return (b.last_accessed || 0) - (a.last_accessed || 0);
			});
			for (const tab of recent) {
				if (keys.size >= VISIBLE_TAB_LIMIT) break;
				keys.add(tab.route_key);
			}

			return this.state.tabs.filter(function (tab) {
				return keys.has(tab.route_key);
			});
		}

		get_hidden_tabs(visible_tabs) {
			const visible_keys = new Set((visible_tabs || this.get_visible_tabs()).map(function (tab) {
				return tab.route_key;
			}));

			return this.state.tabs.filter(function (tab) {
				return !visible_keys.has(tab.route_key);
			});
		}

		make_tab_element(tab) {
			const item = document.createElement("button");
			item.type = "button";
			item.className = "custom-filters-desk-tab";
			if (tab.route_key === this.state.active_route_key) item.classList.add("active");
			if (tab.pinned) item.classList.add("pinned");
			if (tab.route_key === this.entering_key) item.classList.add("is-entering");
			item.dataset.routeKey = tab.route_key;
			item.title = display_title(tab);
			item.setAttribute("role", "tab");
			item.setAttribute("aria-selected", tab.route_key === this.state.active_route_key ? "true" : "false");
			item.setAttribute("tabindex", tab.route_key === this.state.active_route_key ? "0" : "-1");

			if (tab.pinned) {
				const pin = document.createElement("span");
				pin.className = "custom-filters-desk-tab-pin";
				pin.textContent = "●";
				pin.setAttribute("aria-hidden", "true");
				item.appendChild(pin);
			}

			const title = document.createElement("span");
			title.className = "custom-filters-desk-tab-title";
			title.textContent = display_title(tab);
			item.appendChild(title);

			if (!tab.pinned) {
				const close = document.createElement("span");
				close.className = "custom-filters-desk-tab-close";
				close.setAttribute("aria-label", translate("Close"));
				close.setAttribute("title", translate("Close"));
				close.innerHTML = '<svg class="icon icon-xs" aria-hidden="true"><use href="#icon-close"></use></svg>';
				item.appendChild(close);
			}

			return item;
		}

		make_overflow_button(hidden_count) {
			const button = document.createElement("div");
			button.className = "custom-filters-desk-tabs-overflow-toggle";
			button.title = translate("View All Tabs");
			button.setAttribute("role", "button");
			button.setAttribute("tabindex", "0");
			button.setAttribute("aria-haspopup", "menu");
			button.setAttribute("aria-expanded", "false");
			button.setAttribute("aria-label", translate("View All Tabs"));

			const count = document.createElement("span");
			count.className = "custom-filters-desk-tabs-overflow-count";
			count.textContent = `+${hidden_count}`;
			button.appendChild(count);

			const caret = document.createElement("span");
			caret.className = "custom-filters-desk-tabs-overflow-caret";
			caret.textContent = "▾";
			button.appendChild(caret);

			return button;
		}

		open_menu(key, x, y, trigger) {
			const tab = this.find_tab(key);
			if (!tab) return;

			this.menu.dataset.routeKey = key;
			this.menu_trigger = trigger || null;
			this.menu.replaceChildren();

			const actions = [
				{ action: "close", label: translate("Close"), disabled: tab.pinned },
				{ action: "close_others", label: translate("Close Others") },
				{ action: "close_right", label: translate("Close Tabs to the Right") },
				{ action: "close_all", label: translate("Close All Unpinned") },
				{ action: "toggle_pin", label: tab.pinned ? translate("Unpin Tab") : translate("Pin Tab") },
				{ action: "copy_link", label: translate("Copy Link") },
			];

			actions.forEach((item) => {
				const button = document.createElement("button");
				button.type = "button";
				button.className = "custom-filters-desk-tabs-menu-item";
				button.setAttribute("role", "menuitem");
				button.dataset.action = item.action;
				button.textContent = item.label;
				button.disabled = !!item.disabled;
				this.menu.appendChild(button);
			});

			this.menu.classList.add("show");
			this.menu.style.left = `${Math.min(x, window.innerWidth - 180)}px`;
			this.menu.style.top = `${Math.min(y, window.innerHeight - 220)}px`;
			window.requestAnimationFrame(() => {
				const first_item = this.menu.querySelector(".custom-filters-desk-tabs-menu-item:not(:disabled)");
				if (first_item) first_item.focus();
			});
		}

		close_menu(restore_focus) {
			if (!this.menu) return;
			this.menu.classList.remove("show");
			delete this.menu.dataset.routeKey;
			if (restore_focus && this.menu_trigger && document.contains(this.menu_trigger)) this.menu_trigger.focus();
			this.menu_trigger = null;
		}

		close_overflow_menu(restore_focus) {
			if (!this.overflow_menu) return;
			this.overflow_menu.classList.remove("show");
			if (this.overflow_trigger) this.overflow_trigger.setAttribute("aria-expanded", "false");
			Object.assign(this.overflow_menu.style, {
				left: "",
				right: "",
				top: "",
				width: "",
				maxHeight: "",
			});
			if (restore_focus && this.overflow_trigger && document.contains(this.overflow_trigger)) this.overflow_trigger.focus();
			this.overflow_trigger = null;
		}

		close_menus(restore_focus) {
			this.close_menu(restore_focus);
			this.close_overflow_menu(restore_focus);
		}

		handle_menu_keydown(menu, event) {
			if (!["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key)) return;
			const items = [...menu.querySelectorAll('[role="menuitem"]:not(:disabled)')];
			if (!items.length) return;
			event.preventDefault();
			const current_index = Math.max(0, items.indexOf(document.activeElement));
			let target_index = current_index;
			if (event.key === "ArrowUp") target_index = (current_index - 1 + items.length) % items.length;
			if (event.key === "ArrowDown") target_index = (current_index + 1) % items.length;
			if (event.key === "Home") target_index = 0;
			if (event.key === "End") target_index = items.length - 1;
			items[target_index].focus();
		}

		toggle_overflow_menu(button) {
			if (this.overflow_menu.classList.contains("show")) {
				this.close_overflow_menu();
				return;
			}

			this.render_overflow_menu();
			this.overflow_trigger = button;
			button.setAttribute("aria-expanded", "true");
			const rect = button.getBoundingClientRect();
			const menu_width = Math.min(240, window.innerWidth - 16);
			const left = Math.max(8, Math.min(rect.left, window.innerWidth - menu_width - 8));
			const available_below = window.innerHeight - rect.bottom - 8;
			const max_height = Math.max(120, Math.min(320, available_below - 4));
			this.overflow_menu.classList.add("show");
			Object.assign(this.overflow_menu.style, {
				left: `${left}px`,
				right: "auto",
				top: `${rect.bottom + 4}px`,
				width: `${menu_width}px`,
				maxHeight: `${max_height}px`,
			});
			window.requestAnimationFrame(() => {
				const first_item = this.overflow_menu.querySelector(".custom-filters-desk-tabs-overflow-item");
				if (first_item) first_item.focus();
			});
		}

		render_overflow_menu() {
			this.overflow_menu.replaceChildren();
			const hidden_tabs = this.get_hidden_tabs();
			if (!hidden_tabs.length) {
				this.close_overflow_menu();
				return;
			}

			hidden_tabs.forEach((tab) => {
				const item = document.createElement("button");
				item.type = "button";
				item.className = "custom-filters-desk-tabs-overflow-item";
				item.dataset.routeKey = tab.route_key;
				item.title = display_title(tab);
				item.setAttribute("role", "menuitem");
				item.setAttribute("tabindex", "-1");

				const title = document.createElement("span");
				title.className = "custom-filters-desk-tabs-overflow-title";
				title.textContent = display_title(tab);
				item.appendChild(title);

				this.overflow_menu.appendChild(item);
			});
		}

		async handle_menu_action(key, action) {
			const tab = this.find_tab(key);
			if (!tab) return;

			if (action === "close") {
				await this.close_tab(key);
				return;
			}

			if (action === "close_others") {
				await this.close_tabs(this.state.tabs.filter((item) => !item.pinned && item.route_key !== key).map((item) => item.route_key));
				return;
			}

			if (action === "close_right") {
				const index = this.state.tabs.findIndex((item) => item.route_key === key);
				await this.close_tabs(this.state.tabs.slice(index + 1).filter((item) => !item.pinned).map((item) => item.route_key));
				return;
			}

			if (action === "close_all") {
				await this.close_tabs(this.state.tabs.filter((item) => !item.pinned).map((item) => item.route_key));
				return;
			}

			if (action === "toggle_pin") {
				tab.pinned = !tab.pinned;
				this.render();
				this.save_state();
				return;
			}

			if (action === "copy_link") {
				await this.copy_link(tab);
			}
		}

		async copy_link(tab) {
			try {
				const app_route = frappe.router.convert_from_standard_route
					? frappe.router.convert_from_standard_route(tab.route)
					: tab.route;
				const path = frappe.router.make_url ? frappe.router.make_url(app_route) : `/app/${tab.route.join("/")}`;
				const url = new URL(path, window.location.origin).toString();
				await copy_text(url);
				frappe.show_alert({ message: translate("Link copied"), indicator: "green" }, 3);
			} catch (error) {
				console.warn("[custom_filters desk_tabs] copy link failed", error);
				frappe.show_alert({ message: translate("Failed to copy link"), indicator: "red" }, 3);
			}
		}

		persist() {
			try {
				localStorage.setItem(storage_key(), JSON.stringify({
					version: STORAGE_VERSION,
					auto_pin_migration_version: AUTO_PIN_MIGRATION_VERSION,
					active_route_key: this.state.active_route_key,
					tabs: this.state.tabs.map(compact_tab),
				}));
			} catch (error) {
				console.warn("[custom_filters desk_tabs] persist failed", error);
			}
		}

		restore() {
			try {
				const raw = localStorage.getItem(storage_key());
				if (!raw) return;

				const data = JSON.parse(raw);
				if (!data || data.version !== STORAGE_VERSION || !Array.isArray(data.tabs)) return;

				this.state.tabs = data.tabs
					.filter(function (tab) {
						return tab && Array.isArray(tab.route) && tab.route_key && !is_ignored_route(tab.route);
					})
					.map(function (tab) {
						const normalized = normalize_route(tab.route);
						const type = tab.type || classify_route(normalized);
						return {
							id: route_key(normalized),
							route: normalized,
							route_key: route_key(normalized),
							title: type === "form" || type === "form_new" ? tab.title || resolve_title(normalized) : resolve_title(normalized),
							type,
							doctype: tab.doctype || get_doctype(normalized),
							docname: tab.docname || get_docname(normalized),
							pinned: !!tab.pinned,
							last_accessed: tab.last_accessed || Date.now(),
						};
					});

				// The old auto-pin could belong to the desktop itself. Migrate it
				// before removing that tab so a user's next pinned tab stays pinned.
				if (data.auto_pin_migration_version !== AUTO_PIN_MIGRATION_VERSION) {
					const legacy_auto_pinned_tab = this.state.tabs.find((tab) => tab.pinned);
					if (legacy_auto_pinned_tab) legacy_auto_pinned_tab.pinned = false;
				}
				if (has_app_home()) {
					this.state.tabs = this.state.tabs.filter(tab => tab.route[0]?.toLowerCase() !== "desktop");
				}
				this.state.active_route_key = this.find_tab(data.active_route_key)?.route_key || null;
				this.trim_tabs();
			} catch (error) {
				localStorage.removeItem(storage_key());
			}
		}
	}

	function boot() {
		if (!window.frappe || !frappe.router || !frappe.session || !frappe.utils || !frappe.utils.debounce) {
			window.setTimeout(boot, 100);
			return;
		}

		if (window.CustomFiltersDeskTabs) return;
		window.CustomFiltersDeskTabs = new DeskTabsController();
		window.CustomFiltersDeskTabs.init();
	}

	window.__custom_filters_desk_tabs_version = DESK_TABS_VERSION;

	if (document.readyState === "loading") {
		document.addEventListener("DOMContentLoaded", boot, { once: true });
	} else {
		boot();
	}
})();
