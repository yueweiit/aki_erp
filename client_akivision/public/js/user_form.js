// Reuse native authorization; initialize role and module editors independently.
(() => {
	const mode_field = "custom_aki_module_selection";
	const home_field = "custom_aki_default_job_profile";
	const by_profile = "By Role Profile";
	const can_assign = (frm) => frm.can_edit_roles && frappe.perm.has_perm("User", 1, "write", frm.doc);
	const supports_modules = (frm) => can_assign(frm) && frm.doc.enabled && frm.doc.user_type === "System User";

	function job_modules(frm) {
		const doc = frm.doc;
		const defaults = doc.__onload?.aki_profile_modules;
		if (!frm.fields_dict[mode_field] || !defaults || doc.module_profile || !supports_modules(frm)
			|| ["Administrator", "Guest"].includes(doc.name)) return null;
		const profiles = [...new Set((doc.role_profiles || []).map((row) => row.role_profile).filter(Boolean))].sort();
		const jobs = profiles.filter((name) => Object.hasOwn(defaults, name));
		if (!jobs.length) {
			if (doc[mode_field] !== by_profile) return null;
			return {profiles, allowed: new Set(doc.__onload.aki_common_modules)};
		}
		return {profiles, allowed: new Set(jobs.flatMap((name) => defaults[name]))};
	}

	function apply_job_modules(frm, job) {
		const doc = frm.doc;
		if (!job) return;
		if (!doc[mode_field]) {
			const original = doc.__onload.aki_original_role_profiles || [];
			const enabling = doc.__onload.aki_was_enabled === 0 && doc.enabled;
			const keep = doc.block_modules?.length || (!frm.is_new() && (doc.__onload.aki_had_module_selection
				|| (!enabling && JSON.stringify(original) === JSON.stringify(job.profiles))));
			if (keep) return;
			doc[mode_field] = by_profile;
			frm.refresh_field(mode_field);
			frm.dirty();
		}
		if (doc[mode_field] !== by_profile) return;
		const rows = doc.block_modules || [];
		const blocked = new Set(rows.map((row) => row.module));
		for (const row of [...rows]) {
			if (job.allowed.has(row.module)) {
				frappe.model.clear_doc(row.doctype, row.name);
				frm.dirty();
			}
		}
		for (const module of doc.__onload.all_modules) {
			if (!job.allowed.has(module) && !blocked.has(module)) {
				frm.add_child("block_modules", {module});
			}
		}
	}

	function sync_profile_roles(frm) {
		if (!can_assign(frm) || !frm.fields_dict[mode_field] || !frm.roles_editor) return;
		const doc = frm.doc;
		const profiles = (doc.role_profiles || []).map((row) => row.role_profile).filter(Boolean);
		const mirror = doc.role_profile_name;
		if (mirror && !profiles.includes(mirror) && (doc[mode_field] === by_profile
			|| Object.hasOwn(doc.__onload?.aki_profile_modules || {}, mirror))) {
			doc.role_profile_name = null;
		}
		const members = doc.__onload?.aki_job_profile_roles || {};
		const known = profiles.length && profiles.every((name) => Object.hasOwn(members, name));
		const remaining = known && new Set(profiles.flatMap((name) => members[name]));
		for (const row of [...(doc.roles || [])]) {
			if (cint(row.custom_aki_from_job_profile) && (!profiles.length || (known && !remaining.has(row.role)))) {
				frappe.model.clear_doc(row.doctype, row.name);
				frm.dirty();
			}
		}
		frm.roles_editor.disable = Boolean(profiles.length) || !doc.enabled;
		if (Array.isArray(frm.roles_editor.multicheck.options)) frm.roles_editor.show();
	}

	function sync_default_job(frm) {
		if (!frm.fields_dict[home_field]) return;
		const profiles = frm.doc.__onload?.aki_home_profiles;
		const assigned = (frm.doc.role_profiles || []).map(row => row.role_profile)
			.filter(name => profiles?.includes(name));
		const editable = supports_modules(frm) && !["Administrator", "Guest"].includes(frm.doc.name);
		frm.toggle_display(home_field, editable && assigned.length > 1);
		frm.set_query(home_field, () => ({filters: {name: ["in", assigned]}}));
		if (editable && profiles && frm.doc[home_field] && !assigned.includes(frm.doc[home_field])) {
			frm.set_value(home_field, null);
		}
	}

	function show_job_summary(frm) {
		const wrapper = frm.fields_dict.role_profiles?.$wrapper;
		if (!wrapper?.find) return;
		wrapper.find(".aki-job-summary").remove();
		const summaries = frm.doc.__onload?.aki_job_summary || {};
		const profiles = (frm.doc.role_profiles || []).map(row => row.role_profile)
			.filter(name => Object.hasOwn(summaries, name));
		if (!profiles.length || !can_assign(frm)) return;
		const box = $('<div class="aki-job-summary table-responsive mt-3"></div>').appendTo(wrapper);
		const table = $('<table class="table table-bordered table-sm"></table>').appendTo(box);
		const head = $("<tr>").appendTo($("<thead>").appendTo(table));
		for (const title of [__("Role Profile"), __("Can operate"), __("Can view"), __("Data scope"), __("Price visibility")]) {
			$("<th>").text(title).appendTo(head);
		}
		const body = $("<tbody>").appendTo(table);
		for (const name of profiles) {
			const {operate, view, scope, prices} = summaries[name];
			const row = $("<tr>").appendTo(body);
			for (const text of [__(name), operate, view, scope, prices]) $("<td>").text(text).appendTo(row);
		}
	}

	function sync_editor_actions(frm) {
		show_job_summary(frm);
		sync_default_job(frm);
		if (can_assign(frm) && frm.fields_dict.role_profiles) {
			frm.set_df_property("role_profiles", "description",
				__("Assign AKI Master Data to maintain items and products. Other jobs can select existing items within their access."));
		}
		const modules_ready = supports_modules(frm) && Array.isArray(frm.doc.__onload?.all_modules);
		const job = modules_ready && job_modules(frm);
		const automatic = Boolean(job && frm.doc[mode_field] === by_profile);
		const modules_locked = !modules_ready || Boolean(frm.doc.module_profile) || automatic;
		// A reused editor still contains the previous user's choices until show().
		// Hide the whole section and lock its controls while metadata is pending.
		frm.toggle_display("sb_allow_modules", Boolean(modules_ready));
		if (frm.fields_dict[mode_field]) frm.toggle_display(mode_field, Boolean(job));
		if (frm.module_editor) {
			frm.module_editor.disable = modules_locked;
			frm.module_editor.set_enable_disable();
			const choices = frm.module_editor.multicheck;
			choices.$select_buttons.toggle(!automatic);
			for (const option of choices.options || []) {
				option.$checkbox.toggle(!automatic || job.allowed.has(option.value));
			}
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
				} else if (!frm.fields_dict[mode_field]) {
					frm.roles_editor.disable = from_profile;
					frm.roles_editor.show();
				}
			}
		}
		sync_profile_roles(frm);
		sync_editor_actions(frm);
		if (!supports_modules(frm)) return;

		if (!Array.isArray(doc.__onload?.all_modules)) {
			// New documents do not run server onload. Reuse its module list through
			// a read-only, permission-checked endpoint; never insert a temporary user.
			frm.__aki_module_options ??= frappe.xcall("client_akivision.utils.user_form.get_module_options",
				{with_profile_defaults: 1})
				.catch((error) => {
					delete frm.__aki_module_options;
					throw error;
				});
			const options = await frm.__aki_module_options;
			// A pending response must not overwrite another user's onload data.
			if (frm.doc !== doc || !supports_modules(frm)) return;
			doc.__onload ??= {};
			Object.assign(doc.__onload, options);
		}
		apply_job_modules(frm, job_modules(frm));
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
		// Clearing a module profile returns to the user's current selection mode.
		module_profile: sync_editors,
		role_profiles: sync_editors,
		[mode_field]: sync_editors,
		enabled: sync_editors,
		user_type: sync_editors,
	});

	frappe.ui.form.on("User Role Profile", {
		// Native profile events toggle bulk buttons globally. Restore each
		// editor's own lock after those events, including module-profile locks.
		role_profiles_add: sync_editors,
		role_profiles_remove: sync_editors,
	});
})();
