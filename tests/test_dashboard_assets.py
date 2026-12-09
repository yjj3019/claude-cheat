# SPDX-License-Identifier: MIT
"""The dashboard UI is loaded from ``dashboard/`` instead of being built inline.

The extraction is only safe while three things stay true: every asset is present and
non-empty, the module globals are exactly the file contents, and every asset is part of
the source fingerprint (otherwise editing the UI would not refresh the version badge or
trigger the dashboard's self-restart).
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import routeDashboard as dash  # noqa: E402

ASSETS = ("page.css", "shared.js", "dashboard.js", "settings.js", "usage.js",
          "blackbox.js", "connectors.js", "skills.js", "triggers.js", "autopilot.js",
          "webhooks.js",
          "dashboard.html", "settings.html", "usage.html", "blackbox.html", "connectors.html",
          "skills.html", "triggers.html", "autopilot.html", "webhooks.html")


class DashboardAssetsTest(unittest.TestCase):
    def asset_path(self, name):
        return ROOT / "dashboard" / name

    def test_every_asset_exists_and_is_not_empty(self):
        for name in ASSETS:
            with self.subTest(asset=name):
                path = self.asset_path(name)
                self.assertTrue(path.is_file(), f"{name} is missing")
                self.assertGreater(path.stat().st_size, 0, f"{name} is empty")

    def test_assets_use_lf_endings(self):
        # A CRLF round trip would make the served page differ between machines.
        for name in ASSETS:
            with self.subTest(asset=name):
                self.assertNotIn(b"\r\n", self.asset_path(name).read_bytes())

    def test_module_globals_are_the_asset_contents(self):
        expected = {
            "PAGE_CSS": "page.css",
            "JS_SHARED": "shared.js",
            "JS_SETTINGS": "settings.js",
            "JS_USAGE": "usage.js",
            "JS_BLACKBOX": "blackbox.js",
            "JS_CONNECTORS": "connectors.js",
            "JS_SKILLS": "skills.js",
            "JS_TRIGGERS": "triggers.js",
            "JS_AUTOPILOT": "autopilot.js",
            "JS_WEBHOOKS": "webhooks.js",
            "DASHBOARD_BODY": "dashboard.html",
            "SETTINGS_BODY": "settings.html",
            "USAGE_BODY": "usage.html",
            "BLACKBOX_BODY": "blackbox.html",
            "CONNECTORS_BODY": "connectors.html",
            "SKILLS_BODY": "skills.html",
            "TRIGGERS_BODY": "triggers.html",
            "AUTOPILOT_BODY": "autopilot.html",
            "WEBHOOKS_BODY": "webhooks.html",
        }
        for attribute, name in expected.items():
            with self.subTest(attribute=attribute):
                self.assertEqual(getattr(dash, attribute), self.asset_path(name).read_text(encoding="utf-8"))
        self.assertEqual(
            dash.JS_DASHBOARD,
            self.asset_path("dashboard.js").read_text(encoding="utf-8")
            + (ROOT / "monitoringPanel.js").read_text(encoding="utf-8"))

    def test_every_asset_participates_in_the_source_fingerprint(self):
        tracked = {Path(path).resolve() for path in dash.DASHBOARD_SOURCE_FILES}
        for name in ASSETS:
            with self.subTest(asset=name):
                self.assertIn(self.asset_path(name).resolve(), tracked)

    def test_fingerprint_changes_when_an_asset_changes(self):
        path = self.asset_path("page.css")
        first = dash.source_fingerprint([path])
        self.assertEqual(first[0][1], path.stat().st_mtime_ns)
        self.assertEqual(first[0][2], path.stat().st_size)

    def test_pages_are_assembled_from_the_assets(self):
        for kind, script in (("dashboard", dash.JS_SHARED + dash.JS_DASHBOARD),
                             ("settings", dash.JS_SHARED + dash.JS_SETTINGS),
                             ("usage", dash.JS_SHARED + dash.JS_USAGE),
                             ("blackbox", dash.JS_SHARED + dash.JS_BLACKBOX),
                             ("connectors", dash.JS_SHARED + dash.JS_CONNECTORS),
                             ("skills", dash.JS_SHARED + dash.JS_SKILLS),
                             ("triggers", dash.JS_SHARED + dash.JS_TRIGGERS),
                             ("autopilot", dash.JS_SHARED + dash.JS_AUTOPILOT),
                             ("webhooks", dash.JS_SHARED + dash.JS_WEBHOOKS)):
            with self.subTest(page=kind):
                html = dash._page(kind)
                self.assertIn(dash.PAGE_CSS, html)
                self.assertIn(script, html)
                self.assertTrue(html.startswith("<!doctype html>"))


if __name__ == "__main__":
    unittest.main()
