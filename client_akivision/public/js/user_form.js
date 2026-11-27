// Reuse native authorization; initialize role and module editors independently.
(() => {
	const can_assign = (frm) => frm.can_edit_roles && frappe.perm.has_perm("User", 1, "write", frm.doc);
	const supports_modules = (frm) => can_assign(frm) && frm.doc.enabled && frm.doc.user_type === "System User";

	function sync_editor_actions(frm) {
		const modules_ready = supports_modules(frm) && Array.isArray(frm.doc.__onload?.all_modules);
		const modules_locked = !modules_ready || Boolean(frm.doc.module_profile);
		// A reused editor still contains the previous user's choices until show().
		// Hide the whole section and lock its controls while metadata is pending.
		frm.toggle_display("sb_allow_modules", Boolean(modules_ready));
		if (frm.module_editor) {
			frm.module_editor.disable = modules_locked;
			frm.module_editor.set_enable_disable();
		}
		frm.fields_dict.modules_html.$wrapper.find(".select-all, .deselect-all").prop("disabled", modules_locked);
		const roles_locked = !can_assign(frm) || !frm.doc.enabled || Boolean(frm.doc.role_profiles?.length);
		frm.fields_dict.roles_html.$wrapper.find(".select-all, .deselect-all").prop("disabled", roles_locked);
	}

	async function sync_editors(frm) {
		const doc = frm.doc;
		if (frm.is_new()) {
			const show_roles = can_assign(frm) && doc.enabled && ["System User", "Website User"].includes(doc.user_type);
			frm.toggle_display("sb1", Boolean(show_roles));
			if (show_roles) {
				const from_profile = Boolean(doc.role_profiles?.length);
				if (!frm.roles_editor) {
					const area = $('<div class="role-editor">').appendTo(frm.fields_dict.roles_html.wrapper);
					frm.roles_editor = new frappe.RoleEditor(area, frm, from_profile);
				} else {
					frm.roles_editor.disable = from_profile;
					frm.roles_editor.show();
				}
			}
		}
		sync_editor_actions(frm);
		if (!supports_modules(frm)) return;

		if (!Array.isArray(doc.__onload?.all_modules)) {
			// New documents do not run server onload. Reuse its module list through
			// a read-only, permission-checked endpoint; never insert a temporary user.
			frm.__aki_module_options ??= frappe.xcall("client_akivision.utils.user_form.get_module_options")
				.catch((error) => {
					delete frm.__aki_module_options;
					throw error;
				});
			const modules = await frm.__aki_module_options;
			// A pending response must not overwrite another user's onload data.
			if (frm.doc !== doc || !supports_modules(frm)) return;
			doc.__onload ??= {};
			doc.__onload.all_modules = modules;
		}
		if (!frm.module_editor) {
			const area = $("<div>").appendTo(frm.fields_dict.modules_html.wrapper);
			frm.module_editor = new frappe.ModuleEditor(frm, area, Boolean(doc.module_profile));
		}
		frm.module_editor.disable = Boolean(doc.module_profile);
		frm.module_editor.show();
		sync_editor_actions(frm);
	}

	frappe.ui.form.on("User", {
		refresh: sync_editors,
		// Run after the native handler has loaded the profile's restrictions.
		// Clearing a profile keeps its current choices and unlocks manual editing.
		module_profile: sync_editors,
		enabled(frm) {
			if (frm.is_new()) return sync_editors(frm);
		},
		user_type(frm) {
			if (frm.is_new()) return sync_editors(frm);
		},
	});

	frappe.ui.form.on("User Role Profile", {
		// Native profile events toggle bulk buttons globally. Restore each
		// editor's own lock after those events, including module-profile locks.
		role_profiles_add: sync_editor_actions,
		role_profiles_remove: sync_editor_actions,
	});
})();
