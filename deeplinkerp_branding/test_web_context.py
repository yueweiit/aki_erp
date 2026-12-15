from unittest import TestCase
from unittest.mock import patch

from deeplinkerp_branding.brand_assets import APP_ICON_ROUTE, DEFAULT_BRANDING, DEFAULT_ICON_URL
from deeplinkerp_branding.deeplinkerp_branding import branding
from deeplinkerp_branding.web_context import BRAND_SPLASH_IMAGE, BrandAssetRedirect, update_context


@patch("deeplinkerp_branding.brand_assets.frappe.get_hooks", return_value={})
class TestWebContext(TestCase):
	def test_earlier_customer_hook_controls_the_splash_image(self, _get_hooks):
		context = {"splash_image": "/assets/customer/images/wordmark.png?v=2"}

		self.assertEqual((context | update_context(context))["splash_image"], context["splash_image"])

	def test_default_splash_images_use_the_shared_brand(self, _get_hooks):
		for splash_image in (
			None,
			"/assets/frappe/images/frappe-framework-logo.svg",
			"/assets/erpnext/images/erpnext-logo.svg",
			BRAND_SPLASH_IMAGE,
		):
			with self.subTest(splash_image=splash_image):
				self.assertEqual(update_context({"splash_image": splash_image})["splash_image"], BRAND_SPLASH_IMAGE)

	def test_site_icons_are_used_in_the_website_context(self, get_hooks):
		get_hooks.return_value = {
			"favicon": ["/assets/customer/favicon.svg"],
			"apple_touch_icon": ["/assets/customer/touch-icon.png"],
			"manifest": ["/assets/customer/manifest.webmanifest"],
			"name": ["Customer Portal"],
		}

		context = update_context({})
		self.assertEqual(context["favicon"], "/assets/customer/favicon.svg")
		self.assertEqual(context["brand_apple_touch_icon"], "/assets/customer/touch-icon.png")
		self.assertEqual(context["brand_manifest"], "/assets/customer/manifest.webmanifest")
		self.assertEqual(context["brand_name"], "Customer Portal")

	def test_public_asset_routes_use_site_overrides_and_shared_defaults(self, get_hooks):
		get_hooks.return_value = {"icon": ["/assets/customer/icon.svg"]}
		expected_assets = {
			APP_ICON_ROUTE: "/assets/customer/icon.svg",
			"/favicon.ico": DEFAULT_BRANDING["favicon"],
			"/apple-touch-icon.png": DEFAULT_BRANDING["apple_touch_icon"],
			"/apple-touch-icon-precomposed.png": DEFAULT_BRANDING["apple_touch_icon"],
			"/site.webmanifest": DEFAULT_BRANDING["manifest"],
			"/manifest.json": DEFAULT_BRANDING["manifest"],
			"/assets/deeplinkerp_branding/manifest.webmanifest": DEFAULT_BRANDING["manifest"],
		}

		for route, expected in expected_assets.items():
			with self.subTest(route=route):
				renderer = BrandAssetRedirect(route)
				self.assertTrue(renderer.can_render())
				with patch.object(renderer, "build_response") as build_response:
					renderer.render()
				build_response.assert_called_once_with("", 302, {"Location": expected})

		self.assertFalse(BrandAssetRedirect("/login").can_render())

	def test_legacy_manifest_resolves_to_the_site_manifest(self, get_hooks):
		manifest = "/assets/customer/manifest.webmanifest"
		get_hooks.return_value = {"manifest": [manifest]}
		renderer = BrandAssetRedirect("/assets/deeplinkerp_branding/manifest.webmanifest")

		with patch.object(renderer, "build_response") as build_response:
			renderer.render()
		build_response.assert_called_once_with("", 302, {"Location": manifest})

	def test_desk_boot_includes_the_site_web_app_metadata(self, get_hooks):
		get_hooks.return_value = {
			"name": ["Customer Portal"],
			"manifest": ["/assets/customer/manifest.webmanifest"],
			"apple_touch_icon": ["/assets/customer/touch-icon.png"],
		}
		bootinfo = {}
		with (
			patch.object(branding, "can_access_admin_only_icons", return_value=False),
			patch.object(branding, "get_blocked_modules_for_current_user", return_value=set()),
		):
			branding.apply_boot_branding(bootinfo)

		self.assertEqual(
			bootinfo["deeplinkerp_web_app"],
			{
				"name": "Customer Portal",
				"manifest": "/assets/customer/manifest.webmanifest",
				"apple_touch_icon": "/assets/customer/touch-icon.png",
			},
		)

	def test_managed_default_logo_uses_the_site_route_and_preserves_uploads(self, get_hooks):
		get_hooks.return_value = {"icon": ["/assets/customer/default-icon.svg?v=2"]}

		for previous_logo in (None, DEFAULT_ICON_URL, "/assets/customer/default-icon.svg?v=1", APP_ICON_ROUTE):
			with self.subTest(previous_logo=previous_logo), patch.object(branding, "frappe") as framework:
				logos = {"Navbar Settings": previous_logo, "Website Settings": "/files/customer-logo.png"}
				framework.db.exists.return_value = True
				framework.db.get_single_value.side_effect = lambda doctype, _fieldname: logos[doctype]

				branding.apply_logo_branding()

				updates = [
					update.args
					for update in framework.db.set_single_value.call_args_list
					if update.args[1] == "app_logo"
				]
				expected = [] if previous_logo == APP_ICON_ROUTE else [("Navbar Settings", "app_logo", APP_ICON_ROUTE)]
				self.assertEqual(updates, expected)
