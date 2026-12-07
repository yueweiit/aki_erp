from unittest import TestCase

from client_akivision.utils.branding import apply_boot_branding


class TestDeskBranding(TestCase):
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
		self.assertIn("aki_sidebar_icon.svg", framework["logo_url"])
