from frappe.website.page_renderers.base_renderer import BaseRenderer

from deeplinkerp_branding.brand_assets import APP_ICON_ROUTE, get_site_branding
from deeplinkerp_branding.deeplinkerp_branding.branding import BRAND_LOGO_URL, DEFAULT_APP_LOGO_PATHS

BRAND_BASE_TEMPLATE = "deeplinkerp_branding/templates/deeplinkerp_branding_base.html"
BRAND_SPLASH_IMAGE = BRAND_LOGO_URL
BRAND_ASSET_ROUTES = {
	APP_ICON_ROUTE.lstrip("/"): "icon",
	"favicon.ico": "favicon",
	"apple-touch-icon.png": "apple_touch_icon",
	"apple-touch-icon-precomposed.png": "apple_touch_icon",
	"site.webmanifest": "manifest",
	"manifest.json": "manifest",
	"assets/deeplinkerp_branding/manifest.webmanifest": "manifest",
}


def update_context(context):
	"""Use the site's icon assets and preserve its custom splash image."""
	branding = get_site_branding()
	values = {
		"favicon": branding["favicon"],
		"brand_apple_touch_icon": branding["apple_touch_icon"],
		"brand_manifest": branding["manifest"],
		"brand_name": branding["name"],
	}
	splash_image = context.get("splash_image")
	if not splash_image or splash_image.split("?", 1)[0] in DEFAULT_APP_LOGO_PATHS:
		values["splash_image"] = BRAND_SPLASH_IMAGE

	base_template_path = context.get("base_template_path")
	if base_template_path and base_template_path != "templates/base.html":
		return values

	values["base_template_path"] = BRAND_BASE_TEMPLATE
	return values


class BrandAssetRedirect(BaseRenderer):
	"""Resolve stable browser and app icon URLs to the current site's assets."""

	def can_render(self):
		return self.path in BRAND_ASSET_ROUTES

	def render(self):
		location = get_site_branding()[BRAND_ASSET_ROUTES[self.path]]
		return self.build_response("", 302, {"Location": location})
