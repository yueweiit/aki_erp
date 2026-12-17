(() => {
	const configuration = window.frappe?.boot?.aki_unread_drafts || {};
	const types = Object.freeze(configuration.types || {});
	const desk = (window.client_akivision ||= {});
	desk.unreadDraftTypes = types;
	desk.unreadDraftRevisionField = configuration.revision_field;
	desk.unreadDraftRevisionDoctypes = new Set(configuration.revision_doctypes || []);
	let unreadCounts = {};
	let lastStartedRequest = 0;
	let lastAppliedRequest = 0;
	let timer;

	function listSlug(link) {
		if (link.origin !== window.location.origin) return;
		const options = new URLSearchParams(link.search);
		options.delete("sidebar");
		if (options.size) return;
		const slug = link.pathname.match(/^\/(?:desk|app)\/([^/]+)(?:\/view\/list)?\/?$/)?.[1];
		return Object.hasOwn(types, slug) ? slug : null;
	}

	function renderBadges() {
		for (const link of document.querySelectorAll(".body-sidebar .sidebar-items a.item-anchor[href]")) {
			const row = link.parentElement;
			const slug = listSlug(link);
			const count = slug && unreadCounts[slug.replaceAll("-", "_")];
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
	}

	function refresh() {
		if (!window.frappe?.session?.user) return;
		const request = ++lastStartedRequest;
		return frappe.call({
			method: "client_akivision.utils.auto_draft_read.get_unread_auto_draft_counts",
		}).then(
			(response) => {
				if (!response?.message || request < lastAppliedRequest) return false;
				lastAppliedRequest = request;
				unreadCounts = response.message;
				renderBadges();
				return true;
			},
			() => false
		);
	}

	function invalidate() {
		clearTimeout(timer);
		timer = setTimeout(() => {
			refresh();
			$(document).trigger("aki-unread-drafts-refresh");
		}, 100);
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
