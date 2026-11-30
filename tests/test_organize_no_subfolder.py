"""A blank path template: files go straight into the destination folder. Also: paths that would
leave it, and the one-time update for setups where blank meant {Author}/{Title}."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app as module
from tests.test_organize_covers import OrganizeHelper


class BlankTemplateTests(OrganizeHelper, unittest.IsolatedAsyncioTestCase):
    async def test_blank_template_puts_files_in_the_destination_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            (success, message), library, fetch, _ = await self.organize(directory, template="")
            self.assertTrue(success, message)
            self.assertEqual(sorted(p.name for p in library.iterdir()), ["Moby Dick.m4b"])
        fetch.assert_not_awaited()  # a shared cover.png would belong to no book

    async def test_a_template_that_renders_nothing_still_gets_a_folder(self):
        # Not blank: {Series} for a standalone book renders empty, so the book gets Author/Title.
        with tempfile.TemporaryDirectory() as directory:
            (success, _), library, _, _ = await self.organize(directory, template="{Series}")
            self.assertTrue(success)
            self.assertTrue((library / "Herman Melville" / "Moby Dick" / "Moby Dick.m4b").exists())

    async def test_no_subfolder_chosen_for_one_download(self):
        # The Confirm Download dialog sends a blank template as "."; a blank path means "use the template".
        with tempfile.TemporaryDirectory() as directory:
            (success, message), library, _, _ = await self.organize(directory, meta={"custom_relative_path": "."})
            self.assertTrue(success, message)
            self.assertTrue((library / "Moby Dick.m4b").exists())

    async def test_blank_override_template_only_for_that_media_type(self):
        override = [{"main_cat": "14", "root_path": "", "rel_path_template": "", "link_mode": ""}]
        with tempfile.TemporaryDirectory() as ebook_dir, tempfile.TemporaryDirectory() as audio_dir:
            (success, _), library, _, _ = await self.organize(ebook_dir, meta={"main_cat": "14"}, overrides=override)
            self.assertTrue(success)
            self.assertTrue((library / "Moby Dick.m4b").exists())
            # Audiobooks keep the global template.
            (success, _), library, _, _ = await self.organize(audio_dir, overrides=override)
            self.assertTrue(success)
            self.assertTrue((library / "Herman Melville" / "Moby Dick" / "Moby Dick.m4b").exists())

    async def test_an_override_with_its_template_switched_off_uses_the_global_template(self):
        override = [{"main_cat": "13", "root_path": "", "rel_path_template": None, "link_mode": "copy"}]
        with tempfile.TemporaryDirectory() as directory:
            (success, _), library, _, _ = await self.organize(directory, overrides=override)
            self.assertTrue(success)
            self.assertTrue((library / "Herman Melville" / "Moby Dick" / "Moby Dick.m4b").exists())

    async def test_a_path_that_climbs_out_of_the_library_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertLogs(module.app.logger, "ERROR"):
                (success, message), library, _, _ = await self.organize(
                    directory, meta={"custom_relative_path": "../outside"})
            self.assertFalse(success)
            self.assertIn("Invalid relative path", message)
            self.assertFalse((Path(directory) / "outside").exists())


class OverrideStorageTests(unittest.TestCase):
    def test_switched_off_and_blank_are_kept_apart(self):
        rows = module.normalize_category_overrides([
            {"main_cat": "13", "rel_path_template": None},
            {"main_cat": "14", "rel_path_template": "  "},
            {"main_cat": "15", "rel_path_template": "{Title}"},
        ])
        self.assertEqual([row["rel_path_template"] for row in rows], [None, "", "{Title}"])


class OneTimeUpdateTests(unittest.TestCase):
    def test_blank_templates_that_meant_the_default_keep_meaning_it(self):
        raw = {"REL_PATH_TEMPLATE": "", "CATEGORY_OVERRIDES": [
            {"main_cat": "13", "rel_path_template": ""},          # switch on or off: both used the global one
            {"main_cat": "14", "rel_path_template": "{Title}"},
        ]}
        self.assertTrue(module.migrate_blank_path_templates(raw))
        self.assertEqual(raw["REL_PATH_TEMPLATE"], "{Author}/{Title}")
        self.assertEqual([o["rel_path_template"] for o in raw["CATEGORY_OVERRIDES"]], [None, "{Title}"])
        self.assertEqual(raw["PATH_TEMPLATE_VERSION"], 2)

    def test_runs_once_so_a_later_blank_choice_stays_blank(self):
        raw = {"REL_PATH_TEMPLATE": "", "PATH_TEMPLATE_VERSION": 2,
               "CATEGORY_OVERRIDES": [{"main_cat": "14", "rel_path_template": ""}]}
        self.assertFalse(module.migrate_blank_path_templates(raw))
        self.assertEqual(raw["REL_PATH_TEMPLATE"], "")
        self.assertEqual(raw["CATEGORY_OVERRIDES"][0]["rel_path_template"], "")

    def test_a_set_template_is_left_alone(self):
        raw = {"REL_PATH_TEMPLATE": "{Author}/{Series}/{Title}"}
        module.migrate_blank_path_templates(raw)
        self.assertEqual(raw["REL_PATH_TEMPLATE"], "{Author}/{Series}/{Title}")

    def test_a_blank_env_default_is_covered_too(self):
        raw = {}
        with patch.object(module, "DEFAULT_RELATIVE_PATH_TEMPLATE", ""):
            module.migrate_blank_path_templates(raw)
        self.assertEqual(raw["REL_PATH_TEMPLATE"], "{Author}/{Title}")

    def test_startup_writes_the_update_into_config_json(self):
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.json"
            config_file.write_text(json.dumps({"REL_PATH_TEMPLATE": "", "QUART_SECRET_KEY": "x"}))
            with patch.object(module, "CONFIG_FILE", config_file):
                module.initialize_config()
            saved = json.loads(config_file.read_text())
        self.assertEqual(saved["REL_PATH_TEMPLATE"], "{Author}/{Title}")
        self.assertEqual(saved["PATH_TEMPLATE_VERSION"], 2)

    def test_settings_saves_keep_the_marker(self):
        self.assertIn("PATH_TEMPLATE_VERSION", module.FALLBACK_CONFIG)


if __name__ == "__main__":
    unittest.main()
