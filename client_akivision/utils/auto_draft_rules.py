"""Sources shared by Desk reminder hooks, counts and document lists."""

MANUAL_ENTRY = "custom_aki_manual_order_entry"
FINANCE_SOURCE = "auto_reconciliation_statement"
DRAFT_REVISION = "custom_aki_unread_draft_revision"
READ_REVISION = "draft_revision"

SOURCE_FIELDS = {
	"Sales Order": MANUAL_ENTRY,
	"Work Order": "custom_auto_fulfilment",
	"Material Request": "custom_production_shortage_request",
	"Delivery Note": "custom_auto_fulfilment",
	"China Sales Settlement": FINANCE_SOURCE,
	"Purchase Follow Up": FINANCE_SOURCE,
	"Purchase Order": DRAFT_REVISION,
	"Purchase Receiving Notice": DRAFT_REVISION,
	"Purchase Receipt": DRAFT_REVISION,
	"Quality Inspection": DRAFT_REVISION,
	"Stock Entry": DRAFT_REVISION,
}
REVISION_DOCTYPES = tuple(doctype for doctype, source in SOURCE_FIELDS.items() if source == DRAFT_REVISION)

TEMPLATE_SOURCE_FIELDS = {
	"Purchase Receipt": ("supplier", "custom_receiving_notice"),
	"Quality Inspection": (
		"reference_type", "reference_name", "item_code", "child_row_reference", "custom_aki_source_row",
	),
	"Stock Entry": ("purpose", "work_order", "job_card", "pick_list", "custom_quality_inspection"),
}
