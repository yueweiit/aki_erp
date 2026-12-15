import frappe

# Frappe reads the app card and version logos from static app hooks.
APP_ICON_ROUTE = "/deeplinkerp-app-icon"
DEFAULT_ICON_URL = "/assets/deeplinkerp_branding/logo/deeplinkerp_logo_radius.png?v=0.0.6"
DEFAULT_BRANDING = {
	"name": "Deeplinkerp",
	"icon": DEFAULT_ICON_URL,
	"favicon": "/assets/deeplinkerp_branding/logo/tab_logo.svg?v=0.0.6",
	"apple_touch_icon": DEFAULT_ICON_URL,
	"manifest": "/assets/deeplinkerp_branding/deeplinkerp.webmanifest",
}


def get_site_branding():
	"""Resolve branding from the hooks of the apps installed on this site."""
	overrides = frappe.get_hooks("deeplinkerp_brand_assets", default={})
	return {key: (overrides.get(key) or [value])[-1] for key, value in DEFAULT_BRANDING.items()}
