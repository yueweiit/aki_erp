(() => {
	const configuration = window.frappe?.boot?.aki_unread_drafts || {};
	const types = Object.freeze(configuration.types || {});
	const desk = (window.client_akivision ||= {});
	desk.unreadDraftTypes = types;
	desk.unreadDraftRevisionField = configuration.revision_field;
	desk.unreadDraftRevisionDoctypes = new Set(configuration.revision_doctypes || []);
	let unreadCounts = {};
	let refreshRequest;
	let refreshAgain = false;
	let timer;
	let moduleNavContainer;

	function hasBusinessFilters(query) {
		const options = new URLSearchParams(query);
		options.delete("sidebar");
		return options.size > 0;
	}

	function listSlug(link) {
		if (link.origin !== window.location.origin) return null;
		// Frappe can append route options after the tab fragment.
		const fragmentQuery = link.hash.indexOf("?");
		if (hasBusinessFilters(link.search) ||
			(fragmentQuery !== -1 && hasBusinessFilters(link.hash.slice(fragmentQuery)))) return null;
		const slug = link.pathname.match(/^\/(?:desk|app)\/([^/]+)(?:\/view\/list)?\/?$/)?.[1];
		return Object.hasOwn(types, slug) ? slug : null;
	}

	function sidebarListSlug(item) {
		if (item.type !== "Link") return null;
		try {
			if (item.link_type === "URL") {
				return item.url ? listSlug(new URL(item.url, document.baseURI)) : null;
			}
			if (item.link_type !== "DocType" || !item.link_to) return null;
			const slug = frappe.router.slug(item.link_to);
			if (!Object.hasOwn(types, slug)) return null;

			const filters = JSON.parse(item.filters || "[]");
			const options = JSON.parse(item.route_options || "{}");
			if (Object.keys(filters || {}).length || hasBusinessFilters(options || {})) {
				return null;
			}
			return slug;
		} catch (error) {
			if (error instanceof SyntaxError || error instanceof TypeError) return null;
			throw error;
		}
	}

	function unreadCount(slug) {
		return slug ? unreadCounts[slug.replaceAll("-", "_")] || 0 : 0;
	}

	function renderModuleBadges() {
		if (!moduleNavContainer) return;
		const sidebars = frappe.boot.workspace_sidebar_item || {};
		const visibleIcons = (frappe.boot.desktop_icons || []).filter(icon => icon?.label && Number(icon.hidden) !== 1);
		const parentLabels = new Set(visibleIcons.map(icon => icon.parent_icon).filter(Boolean));
		const unreadModules = new Set();
		for (const icon of visibleIcons) {
			const opensFolder = !icon.parent_icon && (icon.icon_type === "Folder" || parentLabels.has(icon.label));
			if (icon.link_type !== "Workspace Sidebar" || opensFolder) continue;
			const items = sidebars[icon.label.toLowerCase()]?.items || [];
			if (items.some(item => unreadCount(sidebarListSlug(item)) > 0)) {
				unreadModules.add(icon.parent_icon || icon.label);
			}
		}
		for (const button of moduleNavContainer.querySelectorAll("#custom-filters-right-sidebar button[data-icon-label]")) {
			const hasUnread = unreadModules.has(button.dataset.iconLabel);
			if (button.hasAttribute("data-aki-module-unread") === hasUnread) continue;
			button.toggleAttribute("data-aki-module-unread", hasUnread);
			const label = __(button.dataset.iconLabel);
			button.setAttribute("aria-label", hasUnread ? __("{0} has unread drafts", [label]) : label);
		}
	}

	function renderBadges() {
		for (const link of document.querySelectorAll(".body-sidebar .sidebar-items a.item-anchor[href]")) {
			const row = link.parentElement;
			const slug = listSlug(link);
			const count = unreadCount(slug);
			let badge = row.querySelector(":scope > .auto-fulfilment-badge");
			if (!(count > 0) || !link.querySelector(".sidebar-item-label")) {
				badge?.remove();
				continue;
			}
			if (!badge) {
				badge = document.createElement("a");
				badge.className = "auto-fulfilment-badge";
				link.after(badge);
			}
			badge.href = "/desk/aki-unread-drafts/" + slug;
			badge.textContent = count > 99 ? "99+" : String(count);
			const label = __("{0}: {1} unread drafts", [__(types[slug]), count]);
			badge.title = label;
			badge.setAttribute("aria-label", label);
		}
		renderModuleBadges();
	}

	function refresh() {
		if (!window.frappe?.session?.user) return;
		if (refreshRequest) {
			refreshAgain = true;
			return refreshRequest;
		}
		refreshRequest = Promise.resolve(frappe.call({
			method: "client_akivision.utils.auto_draft_read.get_unread_auto_draft_counts",
		})).then(
			(response) => {
				if (!response?.message) return false;
				unreadCounts = response.message;
				renderBadges();
				return true;
			},
			() => false
		).finally(() => {
			refreshRequest = null;
			if (refreshAgain) {
				refreshAgain = false;
				invalidate();
			}
		});
		return refreshRequest;
	}

	function invalidate() {
		if (timer) return;
		timer = setTimeout(() => {
			timer = null;
			refresh();
			$(document).trigger("aki-unread-drafts-refresh");
		}, 350 + Math.floor(Math.random() * 200));
	}

	const storageKey = () => "aki-unread-drafts:" + frappe.session.user;
	desk.unreadDraftsChanged = () => {
		invalidate();
		try {
			window.localStorage.setItem(storageKey(), String(Date.now()));
		} catch {
			// Realtime and focus still refresh when browser storage is unavailable.
		}
	};
	window.addEventListener("storage", (event) => { if (event.key === storageKey()) invalidate(); });
	window.addEventListener("focus", invalidate);
	document.addEventListener("visibilitychange", () => { if (!document.hidden) invalidate(); });
	const menuObserver = new MutationObserver(renderBadges);
	function observeMenu(sidebar) {
		menuObserver.disconnect();
		const menu = sidebar?.$items_container?.[0];
		if (menu) menuObserver.observe(menu, { childList: true });
		renderBadges();
	}
	$(document).on("sidebar_setup.akiAutoDraftBadges", (_event, data) => observeMenu(data?.sidebar));
	observeMenu(window.frappe?.app?.sidebar);

	const moduleObserver = new MutationObserver(renderModuleBadges);
	function observeModuleNav() {
		const container = document.querySelector(".custom-filters-right-sidebar-container");
		if (container === moduleNavContainer) return;
		moduleObserver.disconnect();
		moduleNavContainer = container;
		if (container) moduleObserver.observe(container, { childList: true, subtree: true });
		renderModuleBadges();
	}
	// Custom Filters mounts the module navigation directly under the body.
	new MutationObserver(observeModuleNav).observe(document.body, { childList: true });
	observeModuleNav();

	window.clientAkivisionRefreshAutoFulfilmentBadges = refresh;
	function bindRealtime() {
		frappe.realtime.on("aki_unread_drafts_changed", invalidate);
		frappe.realtime.on("sales_order_auto_fulfilment_complete", invalidate);
		frappe.realtime.on("connect", invalidate);
	}
	if (frappe.realtime?.socket) bindRealtime();
	else $(document).one("app_ready.akiAutoDraftBadges", bindRealtime);
	if (!window.frameElement) {
		window.setInterval(() => {
			if (!document.hidden && !frappe.realtime?.socket?.connected) invalidate();
		}, 60_000);
	}
	frappe.router?.on("change", refresh);
	window.setTimeout(refresh, 1000);
})();
