frappe.ui.form.on("Data Export", {
	refresh(frm) {
		const button = frm.page.set_primary_action(__("Export"), () => frm.aki_export_workspace?.download());
		if (frm.aki_export_panel) {
			button.prop("disabled", !frm.aki_export_ready);
			return;
		}
		const layout = frm.layout.wrapper;
		const panel = frm.aki_export_panel = $("<section>", {class: "aki-transfer-workspace"}).insertBefore(layout);
		layout.addClass("aki-transfer-replaced");
		const controls = $("<div>", {class: "aki-transfer-controls"}).appendTo(panel);
		const target = $("<div>").appendTo(controls);
		const label = $("<label>", {text: __("Module")}).appendTo(controls);
		const module = $("<select>", {class: "form-control", "data-role": "module"}).appendTo(label);
		module.append(new Option(__("All modules"), ""));
		for (const name of frappe.boot.user.permitted_modules || []) module.append(new Option(__(name), name));
		const content = $("<div>").appendTo(panel);
		let version = 0;
		const set_enabled = enabled => {
			frm.aki_export_ready = enabled;
			frm.page.btn_primary.prop("disabled", !enabled);
		};
		set_enabled(false);
		const control = frappe.ui.form.make_control({
			parent: target, doctype: "Data Export", render_input: true,
			df: {
				fieldtype: "Link", fieldname: "aki_export_doctype", options: "DocType", label: __("Business table"),
				get_query: () => ({filters: {issingle: 0, istable: 0, is_virtual: 0, name: ["in", frappe.boot.user.can_export], ...(module.val() ? {module: module.val()} : {})}}),
				async onchange() {
					const current = ++version;
					frm.aki_export_workspace?.dispose();
					delete frm.aki_export_workspace;
					set_enabled(false);
					const doctype = this.get_value();
					if (!doctype) return;
					await frappe.model.with_doctype(doctype);
					if (current !== version) return;
					frm.aki_export_workspace = client_akivision.export_workspace(content, {doctype, set_enabled});
				},
			},
		});
		module.on("change", async () => {
			await control.set_value("");
			control.$input.trigger("focus");
		});
		$(frm.page.wrapper).one("hide.akiExportWorkspace", () => {
			version++;
			frm.aki_export_workspace?.dispose();
			delete frm.aki_export_workspace;
			delete frm.aki_export_panel;
			panel.remove();
			layout.removeClass("aki-transfer-replaced");
		});
		if (frm.doc.reference_doctype) control.set_value(frm.doc.reference_doctype);
	},
});
