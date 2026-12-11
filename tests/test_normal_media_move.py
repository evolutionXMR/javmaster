"""Move tests use synthetic files only beneath TMPDIR (or the system temp dir)."""
import errno
import fcntl
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import normal_media as media


class NormalMediaMoveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / "task"
        self.output = self.base / "library"
        self.source.mkdir()
        self.output.mkdir()
        self.meta = {"Name": "Example Show", "ProductionYear": 2020,
                     "ProviderIds": {"Tmdb": "123"}}

    def file(self, name, data=b"synthetic video bytes"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def plan(self, files, kind="tv", metadata=None, roots=None, task_root=None):
        return media.build_plan(files, metadata or self.meta, kind,
                                str(self.output), roots or [str(self.source)], task_root=task_root)

    def assert_outputs(self, plan, contents):
        for item in plan["files"]:
            self.assertEqual(Path(item["destination"]).read_bytes(), contents[item["source"]])
        for item in plan["nfo"]:
            self.assertEqual(Path(item["path"]).read_text(), item["content"])

    def test_move_same_filesystem_video_and_subtitle(self):
        video = self.file("Film.mkv")
        subtitle = self.file("Film.en.srt", b"subtitle")
        plan = self.plan([video, subtitle], "movie")
        contents = {p: Path(p).read_bytes() for p in (video, subtitle)}
        inodes = {p: Path(p).stat().st_ino for p in contents}
        self.assertTrue(callable(getattr(media, "move_plan", None)), "explicit move API is required")
        result = media.move_plan(plan)
        self.assertEqual(result["moved"], 2)
        self.assertEqual(result["source_removed"], 2)
        self.assertEqual(result["remaining_sources"], [])
        self.assertEqual(result["source_cleanup_errors"], [])
        self.assertEqual(result["linked"], 2)
        self.assert_outputs(plan, contents)
        for item in plan["files"]:
            self.assertFalse(Path(item["source"]).exists())
            self.assertEqual(Path(item["destination"]).stat().st_ino, inodes[item["source"]])
    def test_rejects_source_alias_of_another_output_before_mutation(self):
        first = self.file("Show.S01E01.mkv")
        second = self.file("Show.S01E02.mkv")
        plan = self.plan([first, second])
        target = Path(plan["files"][0]["destination"])
        target.parent.mkdir(parents=True)
        os.link(second, target)
        with self.assertRaisesRegex(ValueError, "[Aa]lias"):
            media.move_plan(plan)
        self.assertTrue(Path(first).exists())
        self.assertTrue(Path(second).exists())
        self.assertTrue(os.path.samefile(second, target))
        self.assertFalse(Path(plan["files"][1]["destination"]).exists())
        self.assertFalse(Path(plan["nfo"][0]["path"]).exists())
    def test_parent_delete_permission_is_checked_before_output_writes(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        with mock.patch.object(media.os, "access", return_value=False):
            with self.assertRaises(PermissionError):
                media.move_plan(plan)
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertEqual(list(self.output.iterdir()), [])
    def test_content_change_after_verification_refuses_source_removal(self):
        # Review 3: content is verified once (hash or shared inode); later
        # checks compare (dev, ino, size, mtime_ns). A same-size rewrite is
        # caught through mtime. (Restoring mtime by hand is outside the
        # guarantee; with a hardlink the destination is that same inode.)
        video = self.file("Film.mkv", b"original bytes")
        plan = self.plan([video], "movie")
        previous = Path(video).stat()
        apply = media._apply

        def mutate_after_verification(*args):
            apply(*args)
            Path(video).write_bytes(b"modified bytes")
            os.utime(video, ns=(previous.st_atime_ns, previous.st_mtime_ns + 1_000_000))

        with mock.patch.object(media, "_apply", side_effect=mutate_after_verification):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertEqual(caught.exception.result["source_removed"], 0)
        self.assertEqual(Path(video).read_bytes(), b"modified bytes")
    def test_all_sources_and_metadata_rechecked_before_first_removal(self):
        for change in ("second_source", "metadata"):
            with self.subTest(change=change):
                first = self.file("Show.S01E01.mkv")
                second = self.file("Show.S01E02.mkv")
                plan = self.plan([first, second], metadata=dict(self.meta, Name=change, ProviderIds={}))
                apply = media._apply

                def change_after_verification(*args):
                    apply(*args)
                    path = second if change == "second_source" else plan["nfo"][-1]["path"]
                    Path(path).write_bytes(b"unexpected change")

                with mock.patch.object(media, "_apply", side_effect=change_after_verification):
                    with self.assertRaises(media.ExecutionError) as caught:
                        media.move_plan(plan)
                self.assertEqual(caught.exception.result["source_removed"], 0)
                self.assertTrue(Path(first).exists())
                self.assertTrue(Path(second).exists())
    def test_external_source_disappearance_never_rolls_back_surviving_output(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        original = Path(video).read_bytes()
        apply = media._apply

        def disappear_after_verification(*args):
            apply(*args)
            Path(video).unlink()

        with mock.patch.object(media, "_apply", side_effect=disappear_after_verification):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        result = caught.exception.result
        self.assertEqual(result["source_removed"], 0, "external deletions are not our successful moves")
        self.assertEqual(result["remaining_sources"], [video])
        self.assertEqual(result["rolled_back"], 0)
        self.assertTrue(result["destinations_preserved"])
        self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), original)
    def test_replacement_at_unlink_cannot_delete_unrelated_inode(self):
        for replacement in ("regular", "symlink"):
            with self.subTest(replacement=replacement):
                video = self.file(f"{replacement}.mkv")
                plan = self.plan([video], "movie", metadata=dict(self.meta, Name=replacement))
                outsider = self.base / f"outside-{replacement}"
                outsider.write_bytes(b"unrelated bytes")
                unlink = os.unlink
                injected = False

                def replace_at_unlink(name, *, dir_fd=None):
                    nonlocal injected
                    if str(name) == Path(video).name and not injected:
                        injected = True
                        if os.path.lexists(video):
                            unlink(video)
                        if replacement == "symlink":
                            Path(video).symlink_to(outsider)
                        else:
                            Path(video).write_bytes(b"unrelated replacement")
                    return unlink(name, dir_fd=dir_fd)

                with mock.patch.object(media.os, "unlink", side_effect=replace_at_unlink):
                    with self.assertRaises(media.ExecutionError):
                        media.move_plan(plan)
                self.assertTrue(injected)
                self.assertTrue(os.path.lexists(video))
                if replacement == "symlink":
                    self.assertTrue(Path(video).is_symlink())
                else:
                    self.assertEqual(Path(video).read_bytes(), b"unrelated replacement")
                self.assertEqual(outsider.read_bytes(), b"unrelated bytes")
                self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), b"synthetic video bytes")
    def test_only_empty_directories_strictly_inside_task_root_are_pruned(self):
        video = self.file("release/Season 01/Show.S01E01.mkv")
        task = self.source / "release"
        unrelated_empty = task / "untouched-empty"
        unrelated_empty.mkdir()
        plan = self.plan([video], roots=[str(task)], task_root=str(task))
        media.move_plan(plan)
        self.assertFalse((task / "Season 01").exists())
        self.assertTrue(unrelated_empty.is_dir(), "never scan/delete unrelated empty siblings")
        self.assertTrue(task.is_dir())
        self.assertTrue(self.source.is_dir(), "shared parent is never authorized")
        self.assertTrue(self.output.is_dir())

        second = self.file("release2/Season 02/Show.S02E01.mkv")
        second_task = self.source / "release2"
        second_plan = self.plan([second], roots=[str(second_task)], task_root=str(second_task))
        result = media.move_plan(second_plan)
        self.assertEqual(result["directories_pruned"], 1)
        self.assertFalse((second_task / "Season 02").exists())
        self.assertTrue(second_task.is_dir(), "the task root itself is never removed")
        self.assertTrue(self.source.is_dir())
    def test_cross_filesystem_copy_verifies_before_removing_sources(self):
        video = self.file("Film.mkv", b"cross device fixture" * 10000)
        subtitle = self.file("Film.en.srt", b"captions")
        plan = self.plan([video, subtitle], "movie")
        contents = {p: Path(p).read_bytes() for p in (video, subtitle)}
        inodes = {p: Path(p).stat().st_ino for p in contents}
        link = os.link

        def cross_device(src, dst, **kwargs):
            if not str(src).startswith(".normal-media-"):
                raise OSError(errno.EXDEV, "synthetic cross-filesystem source")
            return link(src, dst, **kwargs)

        jpeg = b"\xff\xd8\xffsynthetic jpeg\xff\xd9"
        with mock.patch.object(media.os, "link", side_effect=cross_device):
            result = media.move_plan(plan, jpeg)
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["linked"], 0)
        self.assertEqual(result["moved"], 2)
        self.assertEqual(result["verified"], 4)
        self.assert_outputs(plan, contents)
        self.assertEqual((Path(plan["output_dir"]) / "poster.jpg").read_bytes(), jpeg)
        for item in plan["files"]:
            self.assertFalse(Path(item["source"]).exists())
            self.assertNotEqual(Path(item["destination"]).stat().st_ino, inodes[item["source"]])
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_metadata_publication_failure_keeps_all_sources(self):
        videos = [self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv")]
        plan = self.plan(videos)
        with mock.patch.object(media, "_publish_bytes", side_effect=OSError(errno.ENOSPC, "metadata full")):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        result = caught.exception.result
        self.assertEqual(result["source_removed"], 0)
        self.assertEqual(result["moved"], 0)
        self.assertEqual(result["remaining_sources"], videos)
        self.assertEqual(result["rolled_back"], 0)
        self.assertTrue(result["destinations_preserved"])
        self.assertTrue(all(Path(p).exists() for p in videos))
        # Move failures never delete published data: external source changes
        # can make a new destination the sole surviving copy during rollback.
        self.assertTrue(all(Path(item["destination"]).exists() for item in plan["files"]))

    def test_conflicting_destination_changes_nothing(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        destination = Path(plan["files"][0]["destination"])
        destination.parent.mkdir()
        destination.write_bytes(b"existing different film")
        before = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        with self.assertRaises(ValueError):
            media.move_plan(plan)
        after = {str(p): p.read_bytes() for p in self.base.rglob("*") if p.is_file()}
        self.assertEqual(after, before)

    def test_identical_existing_copy_or_distinct_hardlink_deduplicates_source(self):
        for existing_kind in ("copy", "hardlink"):
            with self.subTest(existing_kind=existing_kind):
                video = self.file(f"{existing_kind}/Film.mkv")
                plan = self.plan([video], "movie", dict(self.meta, Name=existing_kind))
                destination = Path(plan["files"][0]["destination"])
                destination.parent.mkdir()
                if existing_kind == "copy":
                    destination.write_bytes(Path(video).read_bytes())
                else:
                    os.link(video, destination)
                inode = destination.stat().st_ino
                result = media.move_plan(plan)
                self.assertEqual(result["existing"], 1)
                self.assertEqual(result["moved"], 1)
                self.assertEqual(result["linked"], 0)
                self.assertFalse(Path(video).exists())
                self.assertEqual(destination.stat().st_ino, inode)
                self.assertEqual(destination.read_bytes(), b"synthetic video bytes")

    def test_first_unlink_failure_restores_source_without_loss(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        unlink = os.unlink

        def fail_source(name, *, dir_fd=None):
            if str(name) == Path(video).name:
                raise PermissionError(errno.EACCES, "synthetic delete denied")
            return unlink(name, dir_fd=dir_fd)

        with mock.patch.object(media.os, "unlink", side_effect=fail_source):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        result = caught.exception.result
        self.assertEqual(result["moved"], 0)
        self.assertEqual(result["source_removed"], 0)
        self.assertEqual(result["remaining_sources"], [video])
        self.assertTrue(result["source_cleanup_errors"])
        self.assertEqual(result["recovery_sources"], [])
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_second_unlink_failure_preserves_every_destination(self):
        videos = [self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv")]
        plan = self.plan(videos)
        contents = {p: Path(p).read_bytes() for p in videos}
        unlink = os.unlink

        def fail_second(name, *, dir_fd=None):
            if str(name) == Path(videos[1]).name:
                raise PermissionError(errno.EACCES, "second delete denied")
            return unlink(name, dir_fd=dir_fd)

        with mock.patch.object(media.os, "unlink", side_effect=fail_second):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        result = caught.exception.result
        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["source_removed"], 1)
        self.assertEqual(result["remaining_sources"], [videos[1]])
        self.assertEqual(result["source_cleanup_errors"][0]["path"], videos[1])
        self.assertEqual(result["rolled_back"], 0)
        self.assertTrue(result["partial"])
        self.assertTrue(result["destinations_preserved"])
        self.assertEqual(result["verified"], 5)
        self.assertFalse(Path(videos[0]).exists())
        self.assertTrue(Path(videos[1]).exists())
        self.assert_outputs(plan, contents)
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_skipped_and_unsupplied_members_survive(self):
        video = self.file("Film.mkv")
        ignored = [self.file(name) for name in ("Other.mkv.part", "Samples/Sample.mkv", "unmatched.srt", "notes.txt")]
        unsupplied = self.file("Other.mkv")
        unsupplied_subtitle = self.file("Film.en.srt", b"not selected captions")
        plan = self.plan([video] + ignored, "movie")
        result = media.move_plan(plan)
        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["skipped"], 4)
        self.assertFalse(Path(video).exists())
        for path in ignored + [unsupplied, unsupplied_subtitle]:
            self.assertTrue(Path(path).is_file())
        self.assertTrue(self.source.is_dir())

    def test_separate_season_moves_share_canonical_folder(self):
        first_source = self.file("first/Show.S01E01.mkv")
        first = self.plan([first_source], roots=[str(Path(first_source).parent)])
        media.move_plan(first)
        canonical_nfo = Path(first["nfo"][0]["path"]).read_bytes()
        second_source = self.file("second/Show.S02E01.mkv")
        second = self.plan([second_source], metadata=dict(self.meta, Name="Translated Name"),
                           roots=[str(Path(second_source).parent)])
        self.assertEqual(first["output_dir"], second["output_dir"])
        media.move_plan(second)
        self.assertEqual(Path(second["nfo"][0]["path"]).read_bytes(), canonical_nfo)
        self.assertEqual(len(list(self.output.iterdir())), 1)
        self.assertEqual(len(list(self.output.rglob("*.mkv"))), 2)
        self.assertFalse(Path(first_source).exists())
        self.assertFalse(Path(second_source).exists())

    def test_source_equal_destination_and_tampered_plan_reject_before_mutation(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        plan["files"][0]["destination"] = video
        with self.assertRaises(ValueError):
            media.move_plan(plan)
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertEqual(list(self.output.iterdir()), [])

        actual = self.output / "Example Show (2020) [tmdbid-123]" / "Example Show (2020).mkv"
        actual.parent.mkdir()
        actual.write_bytes(b"already in library")
        with self.assertRaises(ValueError):
            self.plan([str(actual)], "movie", roots=[str(actual)])
        self.assertEqual(actual.read_bytes(), b"already in library")

    def test_exact_file_authorization_does_not_prune_shared_library(self):
        video = self.output / "Loose.Film.mkv"
        video.write_bytes(b"movie")
        sibling = self.output / "Untouched.mkv"
        sibling.write_bytes(b"other")
        plan = self.plan([str(video)], "movie", roots=[str(video)])
        result = media.move_plan(plan)
        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["directories_pruned"], 0)
        self.assertFalse(video.exists())
        self.assertEqual(sibling.read_bytes(), b"other")
        self.assertTrue(self.output.is_dir())

    def test_output_root_lock_is_held_through_source_unlink(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        unlink = os.unlink
        checked = False

        def check_lock(name, *, dir_fd=None):
            nonlocal checked
            if str(name) == Path(video).name:
                fd = os.open(self.output, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    checked = True
                finally:
                    os.close(fd)
            return unlink(name, dir_fd=dir_fd)

        with mock.patch.object(media.os, "unlink", side_effect=check_lock):
            media.move_plan(plan)
        self.assertTrue(checked)
    def test_alias_introduced_after_publication_rejects_before_any_source_removal(self):
        first = self.file("Show.S01E01.mkv")
        second = self.file("Show.S01E02.mkv")
        plan = self.plan([first, second])
        apply = media._apply

        def alias_after_apply(*args):
            apply(*args)
            target = Path(plan["files"][0]["destination"])
            target.unlink()
            os.link(second, target)

        with mock.patch.object(media, "_apply", side_effect=alias_after_apply):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertEqual(caught.exception.result["source_removed"], 0)
        self.assertTrue(Path(first).exists())
        self.assertTrue(Path(second).exists())
    def test_fsync_failure_after_restoration_does_not_report_phantom_recovery_file(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        rename = media._rename_noreplace
        unlink = os.unlink
        fsync = os.fsync
        renames = 0
        failed = False

        def watch_rename(*args):
            nonlocal renames
            rename(*args)
            renames += 1

        def fail_source(name, *, dir_fd=None):
            if str(name) == Path(video).name:
                raise PermissionError(errno.EACCES, "unlink denied")
            return unlink(name, dir_fd=dir_fd)

        def fail_restored_sync(fd):
            nonlocal failed
            if renames == 2 and not failed:
                failed = True
                raise OSError(errno.EIO, "restore sync failed")
            return fsync(fd)

        with mock.patch.object(media, "_rename_noreplace", side_effect=watch_rename), \
                mock.patch.object(media.os, "unlink", side_effect=fail_source), \
                mock.patch.object(media.os, "fsync", side_effect=fail_restored_sync):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertTrue(failed)
        self.assertEqual(caught.exception.result["recovery_sources"], [])
        self.assertEqual(caught.exception.result["source_removed"], 0)
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertTrue(any("restore sync" in item["error"] for item in caught.exception.result["source_cleanup_errors"]))
    def test_source_replaced_at_capture_is_restored_without_unlinking_replacement(self):
        for replacement in ("regular", "symlink"):
            with self.subTest(replacement=replacement):
                video = self.file(f"{replacement}/Film.mkv")
                plan = self.plan([video], "movie", dict(self.meta, Name=replacement))
                outside = self.base / f"outside-{replacement}"
                outside.write_bytes(b"unrelated")
                rename = media._rename_noreplace
                injected = False

                def replace_at_capture(*args):
                    nonlocal injected
                    if not injected:
                        injected = True
                        Path(video).unlink()
                        if replacement == "symlink":
                            Path(video).symlink_to(outside)
                        else:
                            Path(video).write_bytes(b"unrelated replacement")
                    return rename(*args)

                with mock.patch.object(media, "_rename_noreplace", side_effect=replace_at_capture):
                    with self.assertRaises(media.ExecutionError) as caught:
                        media.move_plan(plan)
                self.assertEqual(caught.exception.result["source_removed"], 0)
                self.assertTrue(caught.exception.result["destinations_preserved"])
                self.assertEqual(caught.exception.result["recovery_sources"], [])
                self.assertTrue(os.path.lexists(video))
                if replacement == "symlink":
                    self.assertTrue(Path(video).is_symlink())
                else:
                    self.assertEqual(Path(video).read_bytes(), b"unrelated replacement")
                self.assertEqual(outside.read_bytes(), b"unrelated")
                self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), b"synthetic video bytes")
                self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_failed_unlink_with_recreated_name_leaves_recoverable_source_and_outputs(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        unlink = os.unlink

        def obstruct_restore(name, *, dir_fd=None):
            if str(name) == Path(video).name:
                Path(video).write_bytes(b"unrelated new download")
                raise PermissionError(errno.EACCES, "delete denied")
            return unlink(name, dir_fd=dir_fd)

        with mock.patch.object(media.os, "unlink", side_effect=obstruct_restore):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        result = caught.exception.result
        self.assertEqual(result["moved"], 0)
        self.assertEqual(result["remaining_sources"], [video])
        self.assertEqual(result["rolled_back"], 0)
        self.assertTrue(result["destinations_preserved"])
        self.assertEqual(len(result["recovery_sources"]), 1)
        recovery = result["recovery_sources"][0]
        self.assertEqual(recovery["source"], video)
        self.assertEqual(Path(recovery["path"]).read_bytes(), b"synthetic video bytes")
        self.assertEqual(Path(video).read_bytes(), b"unrelated new download")
        self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), b"synthetic video bytes")

    def test_destination_replacement_during_capture_restores_source(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        destination = Path(plan["files"][0]["destination"])
        rename = media._rename_noreplace
        captured = False

        def replace_output(*args):
            nonlocal captured
            rename(*args)
            if not captured:
                captured = True
                destination.unlink()
                destination.symlink_to(self.base / "missing")

        with mock.patch.object(media, "_rename_noreplace", side_effect=replace_output):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertEqual(caught.exception.result["source_removed"], 0)
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertTrue(destination.is_symlink(), "rollback must not unlink an external replacement")

    def test_fsync_failure_after_unlink_retains_verified_destinations(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        unlink = os.unlink
        fsync = os.fsync
        removed = False
        failed = False

        def watch_unlink(name, *, dir_fd=None):
            nonlocal removed
            unlink(name, dir_fd=dir_fd)
            if str(name) == Path(video).name:
                removed = True

        def fail_sync(fd):
            nonlocal failed
            if removed and not failed:
                failed = True
                raise OSError(errno.EIO, "source unlink sync failed")
            return fsync(fd)

        with mock.patch.object(media.os, "unlink", side_effect=watch_unlink), \
                mock.patch.object(media.os, "fsync", side_effect=fail_sync):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertTrue(failed)
        result = caught.exception.result
        self.assertEqual(result["moved"], 1)
        self.assertEqual(result["source_removed"], 1)
        self.assertEqual(result["remaining_sources"], [])
        self.assertEqual(result["rolled_back"], 0)
        self.assertEqual(result["recovery_sources"], [])
        self.assertFalse(Path(video).exists())
        self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), b"synthetic video bytes")

    def test_unsupported_safe_rename_leaves_originals_intact(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        with mock.patch.object(media, "_rename_noreplace", side_effect=OSError(errno.ENOSYS, "not available")):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertEqual(caught.exception.result["source_removed"], 0)
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertEqual(list(self.base.rglob("*.tmp")), [])

    def test_plan_source_replacement_or_symlink_after_preview_fails_before_writes(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        outside = self.base / "unrelated.mkv"
        outside.write_bytes(b"unrelated")
        Path(video).unlink()
        Path(video).symlink_to(outside)
        with self.assertRaises(ValueError):
            media.move_plan(plan)
        self.assertTrue(Path(video).is_symlink())
        self.assertEqual(outside.read_bytes(), b"unrelated")
        self.assertEqual(list(self.output.iterdir()), [])
    def test_metadata_alias_of_source_introduced_after_apply_is_rejected(self):
        video = self.file("Film.mkv")
        preliminary = self.plan([video], "movie")
        Path(video).write_bytes(preliminary["nfo"][0]["content"].encode("utf-8"))
        plan = self.plan([video], "movie")
        apply = media._apply

        def alias_metadata(*args):
            apply(*args)
            nfo = Path(plan["nfo"][0]["path"])
            nfo.unlink()
            os.link(video, nfo)

        with mock.patch.object(media, "_apply", side_effect=alias_metadata):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertEqual(caught.exception.result["source_removed"], 0)
        self.assertTrue(Path(video).is_file())
    def test_same_directory_entry_via_parent_alias_is_rejected_not_deduplicated(self):
        # Model a bind-mount alias without mounts or touching real media.
        video = self.file("Example Show (2020).mkv")
        plan = self.plan([video], "movie")
        directory = media._directory

        def alias_parent(path):
            return directory(str(self.source) if path == plan["output_dir"] else path)

        with mock.patch.object(media, "_directory", side_effect=alias_parent):
            with self.assertRaises(ValueError):
                media.move_plan(plan)
        self.assertEqual(Path(video).read_bytes(), b"synthetic video bytes")
        self.assertEqual(list(self.output.iterdir()), [])
        self.assertEqual(list(self.source.iterdir()), [Path(video)])
    def test_files_and_destination_ancestors_are_synced_before_source_capture(self):
        video = self.file("Film.mkv")
        plan = self.plan([video], "movie")
        fsync = os.fsync
        rename = media._rename_noreplace
        synced = set()
        durable_at_capture = []

        def record_sync(fd):
            fsync(fd)
            state = os.fstat(fd)
            synced.add((state.st_dev, state.st_ino))

        def check_capture(*args):
            paths = [self.output, Path(plan["output_dir"])]
            paths += [Path(item["destination"]) for item in plan["files"]]
            paths += [Path(item["path"]) for item in plan["nfo"]]
            durable_at_capture.append(all((p.stat().st_dev, p.stat().st_ino) in synced for p in paths))
            return rename(*args)

        with mock.patch.object(media.os, "fsync", side_effect=record_sync), \
                mock.patch.object(media, "_rename_noreplace", side_effect=check_capture):
            media.move_plan(plan)
        self.assertEqual(durable_at_capture, [True])


if __name__ == "__main__":
    unittest.main()
