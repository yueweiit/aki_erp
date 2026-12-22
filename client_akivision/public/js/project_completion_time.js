// The workbench and Project form both show the recorded second, even on sites
// that use a minute-only time format for ordinary fields.
function format_project_completion_time(value) {
	if (!value) return "—";
	const local = frappe.datetime.convert_to_user_tz(value, false);
	return local.isValid() ? local.format(frappe.datetime.get_user_date_fmt().toUpperCase() + " HH:mm:ss") : "—";
}
