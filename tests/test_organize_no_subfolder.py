"""Organizing straight into the destination folder (a template of "."), and paths that would leave it."""
import tempfile
import unittest
from pathlib import Path

import app as module
from tests.test_organize_covers import OrganizeHelper


class NoSubfolderTests(OrganizeHelper, unittest.IsolatedAsyncioTestCase):
    async def test_no_subfolder_template_puts_files_in_the_destination_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            (success, message), library, fetch, _ = await self.organize(directory, template=".")
            self.assertTrue(success, message)
            self.assertEqual(sorted(p.name for p in library.iterdir()), ["Moby Dick.m4b"])
        fetch.assert_not_awaited()  # a shared cover.png would belong to no book

    async def test_no_subfolder_chosen_for_one_download(self):
        with tempfile.TemporaryDirectory() as directory:
            (success, message), library, _, _ = await self.organize(directory, meta={"custom_relative_path": "."})
            self.assertTrue(success, message)
            self.assertTrue((library / "Moby Dick.m4b").exists())

    async def test_no_subfolder_for_one_media_type_only(self):
        override = [{"main_cat": "14", "root_path": "", "rel_path_template": ".", "link_mode": ""}]
        with tempfile.TemporaryDirectory() as ebook_dir, tempfile.TemporaryDirectory() as audio_dir:
            (success, _), library, _, _ = await self.organize(ebook_dir, meta={"main_cat": "14"}, overrides=override)
            self.assertTrue(success)
            self.assertTrue((library / "Moby Dick.m4b").exists())
            # Audiobooks keep the global template.
            (success, _), library, _, _ = await self.organize(audio_dir, overrides=override)
            self.assertTrue(success)
            self.assertTrue((library / "Herman Melville" / "Moby Dick" / "Moby Dick.m4b").exists())

    async def test_blank_template_still_means_the_default(self):
        with tempfile.TemporaryDirectory() as directory:
            (success, _), library, _, _ = await self.organize(directory, template="")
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



if __name__ == "__main__":
    unittest.main()
