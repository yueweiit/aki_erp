(() => {
	for (const doctype of Object.values(window.client_akivision.unreadDraftTypes)) {
		const settings = (frappe.listview_settings[doctype] ||= {});
		if (settings._auto_draft_badge_bound) continue;
		settings._auto_draft_badge_bound = true;
		const originalOnload = settings.onload;
		settings.onload = function (listview) {
			originalOnload?.call(this, listview);
			const originalRender = listview.render.bind(listview);
			let request = 0;
			const refresh = () => {
				const job = ++request;
				const register = listview._akiRegister;
				const unified = register?.active;
				const names = unified ? register.names : (listview.data || []).map(row => row.name).filter(Boolean);
				if (!names.length) return;
				frappe.call({
					method: "client_akivision.utils.auto_draft_read.get_unread_auto_draft_names",
					args: {doctype: listview.doctype, names,
						...(listview.akiSubcontracting ? {aki_subcontracting: 1} : {})},
				}).then(({message}) => {
					if (job !== request) return;
					const unread = new Set(message || []);
					const links = unified ? register.grid.find("a[data-name][data-doctype]")
						: listview.$result.find(".list-row .list-subject a[data-name]");
					links.each((_, link) => {
						if (unified && link.dataset.doctype !== listview.doctype) return;
						const dot = link.querySelector(".auto-draft-unread-dot");
						if (!unread.has(link.dataset.name)) {
							dot?.remove();
						} else if (!dot) {
							const label = __("Unread draft");
							$("<span>", {class: "auto-draft-unread-dot", role: "img", title: label, "aria-label": label}).appendTo(link);
						}
					});
				}).catch(() => {});
			};
			listview._akiRefreshUnread = refresh;
			listview.render = function (...args) {
				const result = originalRender(...args);
				if (!listview._akiRegister?.active) refresh();
				return result;
			};
			$(document).on("aki-unread-drafts-refresh", () => {
				if (window.cur_list === listview && frappe.get_route()[0] === "List") refresh();
			});
			refresh();
		};
	}
})();
