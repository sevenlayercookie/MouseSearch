"""A blank path template: files go straight into the destination folder. Also: paths that would
leave it, the one-time update for setups where blank meant {Author}/{Title}, and two books whose
files share a name."""
import json
import os
import shutil
import tempfile
import time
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


class SharedFolderClashTests(unittest.IsolatedAsyncioTestCase):
    async def organize_folder(self, hash_val, folder, library, db, *, title, use_copy=False):
        client = AsyncMock()
        client.get_torrent_info.return_value = {"name": folder.name, "save_path": str(folder.parent), "progress": 1}
        with patch.object(module, "DATABASE_FILE", db), patch.object(module, "torrent_client", client), \
             patch.object(module, "resolve_local_content_path", return_value=folder), \
             patch.object(module, "broadcast_toast", AsyncMock()) as toast, \
             patch.dict(module.app.config, ORGANIZED_PATH=str(library), AUTO_ORGANIZE_USE_COPY=use_copy,
                        AUTO_ORGANIZE_SAVE_COVER=False, REL_PATH_TEMPLATE="",
                        DESTINATION_PATHS=[], CATEGORY_OVERRIDES=[]):
            module.save_database({**module.load_database(), hash_val: {"status": "pending", "title": title,
                                                                         "author": "Someone", "main_cat": "13"}})
            result = await module._perform_organization(hash_val)
            return result, module.load_database()[hash_val]["status"], toast

    async def organize_folder_keeping_entry(self, hash_val, folder, library, db, *, use_copy=True):
        client = AsyncMock()
        client.get_torrent_info.return_value = {"name": folder.name, "save_path": str(folder.parent), "progress": 1}
        with patch.object(module, "DATABASE_FILE", db), patch.object(module, "torrent_client", client), \
             patch.object(module, "resolve_local_content_path", return_value=folder), \
             patch.object(module, "broadcast_toast", AsyncMock()) as toast, \
             patch.dict(module.app.config, ORGANIZED_PATH=str(library), AUTO_ORGANIZE_USE_COPY=use_copy,
                        AUTO_ORGANIZE_SAVE_COVER=False, REL_PATH_TEMPLATE="",
                        DESTINATION_PATHS=[], CATEGORY_OVERRIDES=[]):
            result = await module._perform_organization(hash_val)
            return result, module.load_database()[hash_val]["status"], toast

    def make_book(self, root, name, files, *, downloaded_at=None):
        folder = Path(root) / name
        folder.mkdir()
        for file_name, data in files.items():
            (folder / file_name).write_bytes(data)
            if downloaded_at is not None:
                os.utime(folder / file_name, (downloaded_at, downloaded_at))
        return folder

    async def test_a_second_book_with_the_same_file_names_is_not_mixed_in(self):
        with tempfile.TemporaryDirectory() as root:
            library, db = Path(root) / "library", str(Path(root) / "db.json")
            first = self.make_book(root, "Book One", {"01.mp3": b"one-1", "02.mp3": b"one-2"})
            # Same name and size as Book One's 01.mp3, but downloaded at another time.
            second = self.make_book(root, "Book Two", {"01.mp3": b"two-1", "03.mp3": b"two-3"},
                                    downloaded_at=time.time() + 3600)
            (ok, _), status, _ = await self.organize_folder("a" * 40, first, library, db, title="Book One")
            self.assertTrue(ok)
            self.assertEqual(status, "organized")

            with self.assertLogs(module.app.logger, "WARNING"):
                (ok, message), status, toast = await self.organize_folder("b" * 40, second, library, db, title="Book Two")
            self.assertFalse(ok)
            self.assertIn("01.mp3", message)
            self.assertEqual(status, "pending")
            self.assertIn("same name", toast.await_args.args[0])
            self.assertTrue(toast.await_args.kwargs["admins"])  # it names server folders
            # Nothing of Book Two was linked, and Book One's file is untouched.
            self.assertEqual((library / "01.mp3").read_bytes(), b"one-1")
            self.assertFalse((library / "03.mp3").exists())

    async def test_organizing_the_same_book_again_is_not_a_clash(self):
        for use_copy in (False, True):
            with self.subTest(use_copy=use_copy), tempfile.TemporaryDirectory() as root:
                library, db = Path(root) / "library", str(Path(root) / "db.json")
                book = self.make_book(root, "Book One", {"01.mp3": b"one-1"})
                (ok, _), _, _ = await self.organize_folder("a" * 40, book, library, db, title="Book One", use_copy=use_copy)
                self.assertTrue(ok)
                (ok, message), status, _ = await self.organize_folder("a" * 40, book, library, db, title="Book One",
                                                                      use_copy=use_copy)
                self.assertTrue(ok, message)
                self.assertEqual(status, "organized")

    def test_a_copy_is_judged_by_size_and_time_without_reading_it(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "source"
            source.write_bytes(b"audio")
            copy, other, longer = Path(root) / "copy", Path(root) / "other", Path(root) / "longer"
            shutil.copy2(source, copy)  # as organizing copies
            other.write_bytes(b"AUDIO")
            os.utime(other, (source.stat().st_mtime + 3600,) * 2)
            longer.write_bytes(b"more audio")
            os.utime(longer, (source.stat().st_mtime,) * 2)
            with patch("filecmp.cmp", side_effect=AssertionError("read the whole file")), \
                 patch("builtins.open", side_effect=AssertionError("read the whole file")):
                self.assertTrue(module.same_file(source, copy))
                self.assertFalse(module.same_file(source, other))   # same size, another time
                self.assertFalse(module.same_file(source, longer))  # same time, another size
                self.assertFalse(module.same_file(source, Path(root)))  # a folder in the way

    def readd(self, db, hash_val, title):
        """The same torrent downloaded again: a new pending entry, as add_torrent_to_client writes it."""
        with patch.object(module, "DATABASE_FILE", db):
            metadata = module.load_database()
            entry = {"status": "pending", "title": title, "author": "Someone", "main_cat": "13"}
            entry.update(module.organize_record(metadata.get(hash_val)))
            metadata[hash_val] = entry
            module.save_database(metadata)

    async def test_organizing_a_book_again_over_its_rewritten_copies_works(self):
        # A library app (Audiobookshelf, Calibre) rewrote the organized copies with metadata.
        with tempfile.TemporaryDirectory() as root:
            library, db = Path(root) / "library", str(Path(root) / "db.json")
            book = self.make_book(root, "Book One", {"01.mp3": b"one-1", "02.mp3": b"one-2"})
            (ok, _), _, _ = await self.organize_folder("a" * 40, book, library, db, title="Book One", use_copy=True)
            self.assertTrue(ok)
            with patch.object(module, "DATABASE_FILE", db):
                self.assertEqual(module.load_database()["a" * 40]["organized_to"], str(library))
            (library / "01.mp3").write_bytes(b"one-1 with tags written in")
            self.readd(db, "a" * 40, "Book One")
            (ok, message), status, _ = await self.organize_folder_keeping_entry("a" * 40, book, library, db)
            self.assertTrue(ok, message)
            self.assertEqual(status, "organized")
            self.assertEqual((library / "01.mp3").read_bytes(), b"one-1 with tags written in")  # not overwritten

    async def test_books_organized_before_folders_were_recorded_can_be_organized_again(self):
        with tempfile.TemporaryDirectory() as root:
            library, db = Path(root) / "library", str(Path(root) / "db.json")
            library.mkdir()
            (library / "01.mp3").write_bytes(b"one-1 with tags written in")
            book = self.make_book(root, "Book One", {"01.mp3": b"one-1"})
            with patch.object(module, "DATABASE_FILE", db):
                module.save_database({"a" * 40: {"status": "organized", "title": "Book One"}})  # an older entry
            self.readd(db, "a" * 40, "Book One")
            (ok, message), status, _ = await self.organize_folder_keeping_entry("a" * 40, book, library, db)
            self.assertTrue(ok, message)
            self.assertEqual(status, "organized")

    def test_a_new_entry_keeps_where_the_torrent_was_organized(self):
        self.assertEqual(module.organize_record({"status": "organized", "organized_to": "/lib/A"}),
                         {"organized_to": "/lib/A"})
        self.assertEqual(module.organize_record({"status": "organized"}), {"organized_before": True})
        self.assertEqual(module.organize_record({"status": "pending"}), {})
        self.assertEqual(module.organize_record(None), {})

if __name__ == "__main__":
    unittest.main()
