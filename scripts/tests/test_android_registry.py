"""Offline behavioral tests for the Android ROM registry scanner."""

import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from scripts import android_registry


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tracking = {
            "versions": {
                "12.1": {"codename_short": "Sv2", "codename": "SnowCone v2"},
                "16": {"codename_short": "B", "codename": "Baklava"},
            },
            "roms": [{
                "name": "Example ROM", "repo": "example/manifest", "target": "bacon",
                "artifact": {"matcher": "ZipFilePrefixer", "data": "Example"},
                "branches": [{"version": "16", "branch": "release-16.1"}],
                "ignored": [],
            }],
            "recoveries": [{
                "name": "Recovery", "repo": "example/recovery", "target": "recoveryimage",
                "artifact": {"matcher": "ExactMatcher", "data": "recovery.img"},
                "branches": [{"version": "12.1", "branch": "twrp-12.1"}],
                "ignored": [],
            }],
        }
        self.live = {
            "example/manifest": ["release-16.1", "release-16.2", "11.8"],
            "example/recovery": ["twrp-12.1"],
        }

    def test_unknown_branches_never_infer_android_version_even_11_8(self):
        output, report = android_registry.generate(self.tracking, self.live)
        roms = json.loads(output["roms.json"])
        self.assertEqual(roms[0]["branches"], [
            {"android_version": 16, "branch": "release-16.1"}])
        self.assertEqual(json.loads(output["recoveries.json"])[0]["branches"], [
            {"android_version": 12.1, "branch": "twrp-12.1"}])
        self.assertEqual([v["version"] for v in json.loads(output["versions.json"])],
                         [12.1, 16])
        self.assertIn("11.8", " ".join(report))
        self.assertIn("release-16.2", " ".join(report))
        self.assertEqual(output, android_registry.generate(self.tracking, self.live)[0])

    def test_nc_ignores_branch_but_numeric_answer_replaces_existing_mapping(self):
        answers = iter(["nc", "16"])
        android_registry.review(self.tracking, self.live, lambda prompt: next(answers))
        output, report = android_registry.generate(self.tracking, self.live)
        self.assertEqual(self.tracking["roms"][0]["ignored"],
                         ["11.8", "release-16.1"])
        self.assertEqual(json.loads(output["roms.json"])[0]["branches"], [
            {"android_version": 16, "branch": "release-16.2"}])
        self.assertEqual(report, [])

    def test_new_version_is_only_created_after_explicit_answer(self):
        self.live["example/manifest"] = ["release-16.1", "new-17"]
        android_registry.review(self.tracking, self.live, lambda prompt: "17")
        output, _ = android_registry.generate(self.tracking, self.live)
        self.assertEqual(json.loads(output["roms.json"])[0]["branches"][-1],
                         {"android_version": 17, "branch": "new-17"})
        self.assertEqual(json.loads(output["versions.json"])[-1],
                         {"version": 17, "codename_short": "17",
                          "codename": "Android 17"})

    def test_failed_or_empty_scan_cannot_remove_prior_branch(self):
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking, {"example/manifest": []})
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking,
                                      {"example/manifest": ["release-16.1"]})
        live = dict(self.live, **{"example/manifest": ["release-15.0"]})
        output, report = android_registry.generate(self.tracking, live)
        self.assertEqual(json.loads(output["roms.json"])[0]["branches"][0]["branch"],
                         "release-16.1")
        self.assertIn("release-16.1", " ".join(report))

    def test_review_report_is_deterministic_and_explains_unknown_branches(self):
        _, report = android_registry.generate(self.tracking, self.live)
        self.assertIn("example/manifest: unclassified branch '11.8'", "\n".join(report))
        self.assertEqual(report, android_registry.generate(self.tracking, self.live)[1])

    def test_toml_round_trip_persists_answers(self):
        android_registry.review(self.tracking, self.live, lambda prompt: "nc")
        self.assertEqual(tomllib.loads(android_registry.render_tracking(self.tracking)),
                         self.tracking)

    def test_duplicate_version_or_invalid_repo_is_rejected(self):
        self.tracking["roms"][0]["ignored"].append("release-16.1")
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking, self.live)
        self.tracking["roms"][0]["ignored"].clear()
        self.tracking["roms"][0]["repo"] = "example/../other"
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking, self.live)

    def test_invalid_answer_reprompts_without_guessing(self):
        answers = iter(["11.8-guess", "nc", "16"])
        android_registry.review(self.tracking, self.live,
                                lambda prompt: next(answers))
        self.assertEqual(self.tracking["roms"][0]["ignored"],
                         ["11.8", "release-16.1"])

    def test_equivalent_numeric_spelling_cannot_duplicate_version(self):
        self.tracking["roms"][0]["branches"].append(
            {"version": "16.0", "branch": "release-16.2"})
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking, self.live)

    def test_distinct_decimals_colliding_in_f32_are_rejected(self):
        self.tracking["roms"][0]["branches"].append(
            {"version": "16.0000001", "branch": "release-16.2"})
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking, self.live)
        with self.assertRaises(android_registry.ScanError):
            android_registry.version_number("999999999999999999999999999999999999999999999999999999")
        with self.assertRaises(android_registry.ScanError):
            android_registry.version_number("999999999999999999999999999999999999999999999999999999.5")

    def test_f32_version_collision_across_repositories_is_rejected(self):
        self.tracking["recoveries"][0]["branches"].append(
            {"version": "16.0000001", "branch": "other-recovery"})
        with self.assertRaises(android_registry.ScanError):
            android_registry.generate(self.tracking)

    def test_new_repository_requires_explicit_metadata_then_can_be_classified(self):
        answers = iter(["New ROM", "bacon", "ZipFilePrefixer", "NewROM"])
        android_registry.add_repository(self.tracking, "roms", "example/new",
                                        lambda prompt: next(answers))
        self.live["example/new"] = ["wild-branch"]
        android_registry.review(self.tracking, self.live, lambda prompt: "16")
        output, _ = android_registry.generate(self.tracking, self.live)
        self.assertEqual(json.loads(output["roms.json"])[-1]["branches"],
                         [{"android_version": 16, "branch": "wild-branch"}])

    def test_writes_only_expected_files_and_check_detects_drift(self):
        output, _ = android_registry.generate(self.tracking, self.live)
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            (path / "targets.json").write_text("untouched")
            android_registry.write_registry(path, output)
            self.assertTrue(android_registry.check_registry(path, output))
            (path / "roms.json").write_text("stale")
            self.assertFalse(android_registry.check_registry(path, output))
            self.assertEqual((path / "targets.json").read_text(), "untouched")

    def test_cli_answers_persist_in_toml_and_drive_generated_json(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            toml = path / "tracking.toml"
            toml.write_text(android_registry.render_tracking(self.tracking))
            with patch.object(android_registry, "fetch_branches",
                              side_effect=lambda repo, **kw: self.live[repo]):
                with patch("builtins.input", side_effect=["nc", "16"]):
                    self.assertEqual(android_registry.main([
                        "--tracking", str(toml), "--configs-dir", directory]), 0)
            saved = android_registry.load_tracking(toml)
            self.assertEqual(saved["roms"][0]["ignored"],
                             ["11.8", "release-16.1"])
            self.assertEqual(json.loads((path / "roms.json").read_text())[0]
                             ["branches"][0]["branch"], "release-16.2")
            self.assertEqual(android_registry.main([
                "--tracking", str(toml), "--configs-dir", directory, "--check"]), 0)

    def test_interrupted_toml_save_does_not_publish_unsaved_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            toml = path / "tracking.toml"
            toml.write_text(android_registry.render_tracking(self.tracking))
            android_registry.write_registry(path, android_registry.generate(self.tracking)[0])
            with patch.object(android_registry, "fetch_branches",
                              side_effect=lambda repo, **kw: self.live[repo]):
                with patch("builtins.input", return_value="16"):
                    with patch.object(android_registry, "apply_registry_update",
                                      side_effect=KeyboardInterrupt):
                        self.assertEqual(android_registry.main([
                            "--tracking", str(toml), "--configs-dir", directory]), 130)
            self.assertEqual(android_registry.load_tracking(toml), self.tracking)
            self.assertEqual(android_registry.main([
                "--tracking", str(toml), "--configs-dir", directory, "--check"]), 0)

    def test_second_answer_write_failure_keeps_first_saved_answer_consistent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            toml = path / "tracking.toml"
            toml.write_text(android_registry.render_tracking(self.tracking))
            android_registry.write_registry(path, android_registry.generate(self.tracking)[0])
            original_replace = android_registry.os.replace
            toml_writes = 0

            def fail_second_toml(src, dst, **kwargs):
                nonlocal toml_writes
                if pathlib.Path(dst) == toml:
                    toml_writes += 1
                    if toml_writes == 2:
                        raise OSError("second answer failed")
                return original_replace(src, dst, **kwargs)

            with patch.object(android_registry, "fetch_branches",
                              side_effect=lambda repo, **kw: self.live[repo]):
                with patch("builtins.input", side_effect=["16", "nc"]):
                    with patch.object(android_registry.os, "replace",
                                      side_effect=fail_second_toml):
                        self.assertEqual(android_registry.main([
                            "--tracking", str(toml), "--configs-dir", directory]), 1)
            committed = android_registry.load_tracking(toml)
            self.assertEqual(committed["roms"][0]["branches"][0]["branch"], "11.8")
            self.assertTrue(android_registry.check_registry(
                path, android_registry.generate(committed)[0]))

    def test_cli_add_recovery_prompts_for_metadata_and_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            toml = path / "tracking.toml"
            toml.write_text(android_registry.render_tracking(self.tracking))
            live = dict(self.live, **{"example/new-recovery": ["unknown-name"]})
            answers = ["New Recovery", "recoveryimage", "ExactMatcher",
                       "recovery.img", "nc", "16", "12.1"]
            with patch.object(android_registry, "fetch_branches",
                              side_effect=lambda repo, **kw: live[repo]):
                with patch("builtins.input", side_effect=answers):
                    self.assertEqual(android_registry.main([
                        "--tracking", str(toml), "--configs-dir", directory,
                        "--add-recovery", "example/new-recovery"]), 0)
            entry = android_registry.load_tracking(toml)["recoveries"][-1]
            self.assertEqual(entry["branches"],
                             [{"version": "12.1", "branch": "unknown-name"}])

    def test_all_nc_new_entry_remains_visible_as_unconfigured_json(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            answers = ["add-rom", "example/new", "New ROM", "bacon",
                       "ExactMatcher", "new.zip", "nc", "done"]
            with patch.object(android_registry, "fetch_branches",
                              return_value=["opaque-branch"]):
                with patch("builtins.input", side_effect=answers):
                    self.assertEqual(android_registry.main([
                        "--tracking", str(tracking_file), "--configs-dir", directory,
                        "--manage"]), 0)
            entry = android_registry.load_tracking(tracking_file)["roms"][-1]
            self.assertEqual(entry["ignored"], ["opaque-branch"])
            self.assertEqual(json.loads((configs / "roms.json").read_text())[-1]
                             ["branches"], [])

    def test_manage_deletes_rom_and_its_manifest_refs_only_after_confirmation(self):
        self.tracking["roms"].append({
            "name": "Other ROM", "repo": "example/other", "target": "bacon",
            "artifact": {"matcher": "ExactMatcher", "data": "other.zip"},
            "branches": [{"version": "16", "branch": "other-branch"}], "ignored": [],
        })
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            manifest_dir = configs / "manifest"
            manifest_dir.mkdir()
            manifest = manifest_dir / "local.json"
            content = {"name": "local", "url": "https://example.org/local", "branches": [
                {"target_rom": "Example ROM", "android_version": 16},
                {"target_rom": "Other ROM", "android_version": 16},
            ]}
            manifest.write_text(json.dumps(content))
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            with patch("builtins.input", side_effect=["delete-rom", "1", "no", "done"]):
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--manage"]), 0)
            self.assertEqual(json.loads(manifest.read_text()), content)
            self.assertEqual(android_registry.load_tracking(tracking_file), self.tracking)
            with patch("builtins.input", side_effect=[
                    "delete-rom", "1", "DELETE Example ROM", "done"]):
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--manage"]), 0)
            self.assertEqual(json.loads(manifest.read_text())["branches"],
                             [content["branches"][1]])
            self.assertEqual([entry["name"] for entry in
                              android_registry.load_tracking(tracking_file)["roms"]],
                             ["Other ROM"])
            self.assertEqual([entry["name"] for entry in
                              json.loads((configs / "roms.json").read_text())],
                             ["Other ROM"])

    def test_manage_deletes_recovery_manifest_file_and_regenerates(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            recovery_dir = configs / "manifest" / "recovery"
            recovery_dir.mkdir(parents=True)
            manifest = recovery_dir / "device.json"
            manifest.write_text(json.dumps({"name": "local recovery",
                                            "target_recovery": "Recovery",
                                            "android_version": 12.1}))
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            with patch("builtins.input", side_effect=[
                    "delete-recovery", "1", "DELETE Recovery", "done"]):
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--manage"]), 0)
            self.assertFalse(manifest.exists())
            self.assertEqual(json.loads((configs / "recoveries.json").read_text()), [])
            self.assertEqual([v["version"] for v in json.loads(
                (configs / "versions.json").read_text())], [16])

    def test_manage_can_add_rom_from_interactive_repo_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            answers = ["add-rom", "example/new", "New ROM", "bacon",
                       "ExactMatcher", "new.zip", "16", "done"]
            with patch.object(android_registry, "fetch_branches",
                              return_value=["opaque-branch"]):
                with patch("builtins.input", side_effect=answers):
                    self.assertEqual(android_registry.main([
                        "--tracking", str(tracking_file), "--configs-dir", directory,
                        "--manage"]), 0)
            added = android_registry.load_tracking(tracking_file)["roms"][-1]
            self.assertEqual(added["repo"], "example/new")
            self.assertEqual(added["branches"],
                             [{"version": "16", "branch": "opaque-branch"}])

    def test_manage_deletes_one_branch_mapping_and_only_its_manifest_refs(self):
        self.tracking["roms"][0]["branches"].append(
            {"version": "12.1", "branch": "release-twelve"})
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            manifests = configs / "manifest"
            manifests.mkdir()
            manifest = manifests / "local.json"
            manifest.write_text(json.dumps({"name": "local", "url": "u", "branches": [
                {"target_rom": "Example ROM", "android_version": 16.0000001},
                {"target_rom": "Example ROM", "android_version": 12.1},
            ]}))
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            with patch("builtins.input", side_effect=[
                    "delete-branch", "rom", "1", "1", "DELETE release-16.1", "done"]):
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--manage"]), 0)
            self.assertEqual(android_registry.load_tracking(tracking_file)["roms"][0]
                             ["branches"], [{"version": "12.1", "branch": "release-twelve"}])
            self.assertIn("release-16.1", android_registry.load_tracking(
                tracking_file)["roms"][0]["ignored"])
            self.assertEqual(json.loads(manifest.read_text())["branches"],
                             [{"target_rom": "Example ROM", "android_version": 12.1}])

    def test_manifest_validator_rejects_duplicate_resolver_selectors(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            manifests = configs / "manifest"
            manifests.mkdir()
            (manifests / "local.json").write_text(json.dumps({
                "name": "local", "url": "u", "branches": [
                    {"target_rom": "Example ROM", "android_version": 16,
                     "device": "device", "use_regex": False},
                    {"target_rom": "Example ROM", "android_version": 16,
                     "device": "device", "use_regex": False},
                ]}))
            with self.assertRaises(android_registry.ScanError):
                android_registry.validate_manifest_graph(configs, self.tracking, {}, "roms")

    def test_failed_delete_write_keeps_registry_and_manifests_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            (configs / "manifest" / "recovery").mkdir(parents=True)
            manifest = configs / "manifest" / "recovery" / "local.json"
            original = json.dumps({"name": "local", "target_recovery": "Recovery",
                                   "android_version": 12.1})
            manifest.write_text(original)
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            android_registry.write_registry(configs, android_registry.generate(self.tracking)[0])
            baseline = tracking_file.read_bytes()
            with patch("builtins.input", side_effect=[
                    "delete-recovery", "1", "DELETE Recovery"]):
                with patch.object(android_registry.os, "replace",
                                  side_effect=OSError("write blocked")):
                    self.assertEqual(android_registry.main([
                        "--tracking", str(tracking_file), "--configs-dir", directory,
                        "--manage"]), 1)
            self.assertEqual(android_registry.main([
                "--tracking", str(tracking_file), "--configs-dir", directory,
                "--check"]), 0)
            self.assertEqual(tracking_file.read_bytes(), baseline)
            self.assertEqual(manifest.read_text(), original)
            self.assertTrue(android_registry.check_registry(
                configs, android_registry.generate(self.tracking)[0]))

    def test_failed_second_delete_write_restores_removed_manifest(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            (configs / "manifest" / "recovery").mkdir(parents=True)
            manifest = configs / "manifest" / "recovery" / "local.json"
            manifest.write_text('{"target_recovery":"Recovery","android_version":12.1}')
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            original_replace = android_registry.os.replace
            replacements = 0

            def fail_second(src, dst, **kwargs):
                nonlocal replacements
                replacements += 1
                if replacements == 2:
                    raise OSError("second write blocked")
                return original_replace(src, dst, **kwargs)

            with patch("builtins.input", side_effect=[
                    "delete-recovery", "1", "DELETE Recovery"]):
                with patch.object(android_registry.os, "replace",
                                  side_effect=fail_second):
                    self.assertEqual(android_registry.main([
                        "--tracking", str(tracking_file), "--configs-dir", directory,
                        "--manage"]), 1)
            self.assertEqual(json.loads(manifest.read_text())["target_recovery"],
                             "Recovery")
            self.assertEqual(android_registry.load_tracking(tracking_file), self.tracking)

    def test_delete_requires_manifest_directory_before_confirming(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            tracking_file = configs / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            with patch("builtins.input", side_effect=["delete-recovery", "1"]):
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--manage"]), 1)
            self.assertEqual(android_registry.load_tracking(tracking_file), self.tracking)

    def test_replaced_registry_and_manifest_files_preserve_modes(self):
        with tempfile.TemporaryDirectory() as directory:
            configs = pathlib.Path(directory)
            manifest_dir = configs / "manifest"
            manifest_dir.mkdir()
            manifest = manifest_dir / "local.json"
            manifest.write_text(json.dumps({"name": "local", "url": "u", "branches": [
                {"target_rom": "Example ROM", "android_version": 16}]}))
            tracking_file = configs / "tracking.toml"
            self.tracking["roms"].append({
                "name": "Other", "repo": "example/other", "target": "bacon",
                "artifact": {"matcher": "ExactMatcher", "data": "other.zip"},
                "branches": [{"version": "16", "branch": "other"}], "ignored": [],
            })
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            android_registry.write_registry(configs, android_registry.generate(self.tracking)[0])
            files = [tracking_file, manifest] + [configs / name for name in
                                               android_registry.OUTPUTS]
            for file in files:
                file.chmod(0o644)
            with patch("builtins.input", side_effect=[
                    "delete-rom", "1", "DELETE Example ROM", "done"]):
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--manage"]), 0)
            self.assertEqual({stat.S_IMODE(file.stat().st_mode) for file in files},
                             {0o644})

    def test_failed_second_json_write_restores_all_three_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            original = android_registry.generate(self.tracking)[0]
            android_registry.write_registry(path, original)
            self.tracking["roms"][0]["branches"][0]["branch"] = "changed"
            replacement = android_registry.generate(self.tracking)[0]
            original_replace = android_registry.os.replace
            calls = 0

            def fail_second(src, dst, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("second JSON write blocked")
                return original_replace(src, dst, **kwargs)

            with patch.object(android_registry.os, "replace", side_effect=fail_second):
                with self.assertRaises(OSError):
                    android_registry.write_registry(path, replacement)
            self.assertTrue(android_registry.check_registry(path, original))

    def test_interrupted_second_json_write_restores_all_three_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            original = android_registry.generate(self.tracking)[0]
            android_registry.write_registry(path, original)
            self.tracking["roms"][0]["branches"][0]["branch"] = "changed"
            replacement = android_registry.generate(self.tracking)[0]
            original_replace = android_registry.os.replace
            calls = 0

            def interrupt_second(src, dst, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise KeyboardInterrupt
                return original_replace(src, dst, **kwargs)

            with patch.object(android_registry.os, "replace", side_effect=interrupt_second):
                with self.assertRaises(KeyboardInterrupt):
                    android_registry.write_registry(path, replacement)
            self.assertTrue(android_registry.check_registry(path, original))

    def test_failed_rollback_is_recoverable_on_next_invocation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            tracking_file = path / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            original = android_registry.generate(self.tracking)[0]
            android_registry.write_registry(path, original)
            self.tracking["roms"][0]["branches"][0]["branch"] = "changed"
            replacement = android_registry.generate(self.tracking)[0]
            original_replace = android_registry.os.replace
            calls = 0

            def fail_publish_and_rollback(src, dst, **kwargs):
                nonlocal calls
                calls += 1
                if calls in (2, 3):
                    raise OSError("failed publish or rollback")
                return original_replace(src, dst, **kwargs)

            with patch.object(android_registry.os, "replace",
                              side_effect=fail_publish_and_rollback):
                with patch.object(pathlib.Path, "write_bytes",
                                  side_effect=OSError("rollback write blocked")):
                    with self.assertRaises((OSError, android_registry.ScanError)):
                        android_registry.write_registry(path, replacement)
            self.assertEqual(android_registry.main([
                "--tracking", str(tracking_file), "--configs-dir", directory,
                "--check"]), 0)
            self.assertTrue(android_registry.check_registry(path, original))
            self.assertEqual(list(path.glob(".android-registry-txn-*")), [])

    def test_process_exit_mid_publication_recovers_on_next_run(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            tracking_file = path / "tracking.toml"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            original = android_registry.generate(self.tracking)[0]
            android_registry.write_registry(path, original)
            self.tracking["roms"][0]["branches"][0]["branch"] = "changed"
            replacement = android_registry.generate(self.tracking)[0]
            script = (
                "import os, pathlib\n"
                "from scripts import android_registry as r\n"
                "real = r.os.replace\n"
                "def exit_after_first(src, dst):\n"
                "    real(src, dst)\n"
                "    os._exit(87)\n"
                "r.os.replace = exit_after_first\n"
                "r.write_registry(pathlib.Path(os.environ['REGISTRY_DIR']), "
                "{'roms.json': os.environ['NEW_ROMS'], "
                "'recoveries.json': os.environ['NEW_RECOVERIES'], "
                "'versions.json': os.environ['NEW_VERSIONS']})\n"
            )
            environment = dict(os.environ, REGISTRY_DIR=str(path),
                               NEW_ROMS=replacement["roms.json"],
                               NEW_RECOVERIES=replacement["recoveries.json"],
                               NEW_VERSIONS=replacement["versions.json"])
            repo = pathlib.Path(android_registry.__file__).resolve().parents[1]
            child = subprocess.run([sys.executable, "-c", script], cwd=repo,
                                   env=environment, timeout=15, check=False)
            self.assertEqual(child.returncode, 87)
            self.assertNotEqual((path / "roms.json").read_text(), original["roms.json"])
            self.assertEqual(android_registry.main([
                "--tracking", str(tracking_file), "--configs-dir", directory,
                "--check"]), 0)
            self.assertTrue(android_registry.check_registry(path, original))
            self.assertEqual(list(path.glob(".android-registry-txn-*")), [])

    def test_forged_journal_cannot_follow_symlinked_parent_or_unrelated_path(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / "configs"
            root.mkdir()
            outside = pathlib.Path(directory) / "outside"
            outside.mkdir()
            victim = outside / "victim.json"
            victim.write_text("keep")
            registry_file = root / "roms.json"
            registry_file.write_text("keep registry")
            (root / "manifest").symlink_to(outside, target_is_directory=True)
            for target in (root / "manifest" / "victim.json", root / "other.json"):
                txn = pathlib.Path(tempfile.mkdtemp(prefix=".android-registry-txn-",
                                                    dir=root))
                (txn / "owner.marker").write_text("android-registry-v1\n")
                (txn / "journal.json").write_text(json.dumps([
                    {"path": str(target), "existed": False},
                    {"path": str(registry_file), "existed": False}]))
                with self.assertRaises(android_registry.ScanError):
                    android_registry.recover_pending(root)
                self.assertEqual(victim.read_text(), "keep")
                self.assertEqual(registry_file.read_text(), "keep registry")
                shutil.rmtree(txn)

    def test_recovery_parent_swap_cannot_replace_outside_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / "configs"
            manifest_dir = root / "manifest"
            manifest_dir.mkdir(parents=True)
            target = manifest_dir / "victim.json"
            target.write_text("new")
            outside = pathlib.Path(directory) / "outside"
            outside.mkdir()
            outside_victim = outside / "victim.json"
            outside_victim.write_text("outside")
            txn = pathlib.Path(tempfile.mkdtemp(prefix=".android-registry-txn-",
                                                dir=root))
            (txn / "owner.marker").write_text("android-registry-v1\n")
            (txn / "journal.json").write_text(json.dumps([
                {"path": str(target), "existed": True}]))
            (txn / "old-0").write_text("old")
            original_link = os.link
            swapped = False

            def swap_parent_then_link(src, dst, *args, **kwargs):
                nonlocal swapped
                if not swapped:
                    swapped = True
                    manifest_dir.rename(root / "manifest-old")
                    manifest_dir.symlink_to(outside, target_is_directory=True)
                return original_link(src, dst, *args, **kwargs)

            with patch.object(android_registry.os, "link",
                              side_effect=swap_parent_then_link):
                try:
                    android_registry.recover_pending(root)
                except (android_registry.ScanError, OSError):
                    pass  # Fail closed is acceptable; writing outside is not.
            self.assertEqual(outside_victim.read_text(), "outside")
            self.assertEqual((root / "manifest-old" / "victim.json").read_text(), "old")

    def test_transaction_directory_swap_cannot_write_outside_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory) / "configs"
            manifest_dir = root / "manifest"
            manifest_dir.mkdir(parents=True)
            target = manifest_dir / "victim.json"
            target.write_text("new")
            outside = pathlib.Path(directory) / "outside"
            outside.mkdir()
            outside_victim = outside / "victim"
            outside_victim.write_text("outside")
            txn = pathlib.Path(tempfile.mkdtemp(prefix=".android-registry-txn-",
                                                dir=root))
            (txn / "owner.marker").write_text("android-registry-v1\n")
            (txn / "journal.json").write_text(json.dumps([
                {"path": str(target), "existed": True}]))
            (txn / "old-0").write_text("old")
            original_replace = os.replace
            swapped = False

            def swap_tx_after_restore(src, dst, *args, **kwargs):
                nonlocal swapped
                result = original_replace(src, dst, *args, **kwargs)
                if kwargs.get("dst_dir_fd") is not None and not swapped:
                    swapped = True
                    txn.rename(root / "moved-tx")
                    txn.symlink_to(outside, target_is_directory=True)
                return result

            with patch.object(android_registry.os, "replace",
                              side_effect=swap_tx_after_restore):
                try:
                    android_registry.recover_pending(root)
                except (android_registry.ScanError, OSError):
                    pass
            self.assertEqual(outside_victim.read_text(), "outside")
            self.assertFalse((outside / "rolledback").exists())
            self.assertEqual(target.read_text(), "old")

    def test_cleanup_crash_after_marker_removal_does_not_roll_back_commit(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory)
            tracking_file = path / "tracking.toml"
            self.tracking["roms"][0]["branches"][0]["branch"] = "new"
            tracking_file.write_text(android_registry.render_tracking(self.tracking))
            desired = android_registry.generate(self.tracking)[0]
            for marker in ("committed", "owner.marker"):
                child_code = (
                    "import os, pathlib\n"
                    "from scripts import android_registry as r\n"
                    "real_unlink = os.unlink\n"
                    "def crash_unlink(name, *args, **kwargs):\n"
                    "    real_unlink(name, *args, **kwargs)\n"
                    "    if name == os.environ['MARKER']: os._exit(89)\n"
                    "os.unlink = crash_unlink\n"
                    "r.write_registry(pathlib.Path(os.environ['REGISTRY_DIR']), "
                    "{'roms.json': os.environ['ROM'], "
                    "'recoveries.json': os.environ['REC'], "
                    "'versions.json': os.environ['VER']})\n"
                )
                environment = dict(os.environ, MARKER=marker, REGISTRY_DIR=str(path),
                                   ROM=desired["roms.json"], REC=desired["recoveries.json"],
                                   VER=desired["versions.json"])
                repo = pathlib.Path(android_registry.__file__).resolve().parents[1]
                child = subprocess.run([sys.executable, "-c", child_code], cwd=repo,
                                       env=environment, timeout=15, check=False)
                self.assertEqual(child.returncode, 89)
                self.assertEqual(android_registry.main([
                    "--tracking", str(tracking_file), "--configs-dir", directory,
                    "--check"]), 0)
                self.assertTrue(android_registry.check_registry(path, desired))
                self.assertEqual(list(path.glob(".android-registry-txn-*")), [])

    def test_github_api_follows_pagination_and_fails_closed(self):
        class Handler(BaseHTTPRequestHandler):
            link_style = 'rel="next"'

            def do_GET(self):
                if self.path.endswith("page=1"):
                    payload = [{"name": "release-16.1"}]
                    link = f'<http://127.0.0.1:{self.server.server_address[1]}/repos/example/manifest/branches?per_page=100&page=2>; {Handler.link_style}'
                elif self.path.endswith("page=2"):
                    payload = [{"name": "release-16.2"}]
                    link = None
                else:
                    self.send_error(500)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                if link:
                    self.send_header("Link", link)
                self.end_headers()
                self.wfile.write(json.dumps(payload).encode())

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            self.assertEqual(android_registry.fetch_branches("example/manifest", base),
                             ["release-16.1", "release-16.2"])
            Handler.link_style = "rel=next"
            self.assertEqual(android_registry.fetch_branches("example/manifest", base),
                             ["release-16.1", "release-16.2"])
            with self.assertRaises(android_registry.ScanError):
                android_registry.fetch_branches("example/broken", base)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_github_api_does_not_forward_token_on_redirect(self):
        requests = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                if self.path.startswith("/repos/"):
                    self.send_response(302)
                    self.send_header("Location", "/external")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'[{"name":"branch"}]')

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with self.assertRaises(android_registry.ScanError):
                android_registry.fetch_branches("example/manifest", base, token="test-token")
            self.assertEqual(len(requests), 1)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
