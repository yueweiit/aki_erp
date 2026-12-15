from unittest import TestCase

from client_akivision.utils.branding import ICON_URL, SPLASH_IMAGE, apply_boot_branding, update_context


class TestDeskBranding(TestCase):
	def test_initial_html_uses_the_aki_icon_and_wordmark(self):
		self.assertEqual(update_context({}), {"favicon": ICON_URL, "splash_image": SPLASH_IMAGE})

	def test_framework_branding_keeps_the_key_used_by_child_icons(self):
		framework = {
			"name": "DLP Framework",
			"label": "DLP Framework",
			"link": "/desk/build",
		}
		child = {"name": "Build", "label": "Build", "parent_icon": "DLP Framework"}

		apply_boot_branding({"desktop_icons": [framework, child]})

		self.assertEqual(framework["label"], "DLP Framework")
		self.assertEqual(child["parent_icon"], framework["label"])
		self.assertEqual(framework["link"], "/desk/build")
		self.assertEqual(framework["logo_url"], ICON_URL)
