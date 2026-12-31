import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from itertools import pairwise
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).parents[1] / ".github/scripts"))

import catalogue
import firmware


class FirmwareTests(unittest.TestCase):
    def test_discovery_excludes_tests_and_bases_but_keeps_devices(self):
        config = [
            ["env:base", [["board", "esp32"]]],
            ["env:native", [["platform", "native"]]],
            ["env:hardware", [["board", "esp32"], ["build_flags", ["-DBOARD_TRMNL"]]]],
            [
                "env:model",
                [["board", "esp32"], ["build_flags", ['-D DEVICE_MODEL="test"']]],
            ],
            [
                "env:test",
                [
                    ["board", "esp32"],
                    ["build_flags", ["-DBOARD_TRMNL"]],
                    ["test_build_src", True],
                ],
            ],
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config))
            with (
                patch.object(firmware, "output") as output,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                firmware.discover(path)
            self.assertEqual(
                [build["name"] for build in json.loads(output.call_args.args[1])],
                ["hardware", "model"],
            )

    def test_discovery_adds_only_targets_with_patches(self):
        config = [
            ["env:beta", [["board", "esp32"], ["build_flags", ["-DBOARD_BETA"]]]],
            ["env:alpha", [["board", "esp32"], ["build_flags", ["-DBOARD_ALPHA"]]]],
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "alpha").mkdir()
            (root / "alpha/0001-fix.patch").touch()
            path = root / "config.json"
            path.write_text(json.dumps(config))
            with (
                patch.object(firmware, "PATCHES", root),
                patch.object(firmware, "output") as output,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                firmware.discover(path)
            output.assert_called_once()
            self.assertEqual(
                json.loads(output.call_args.args[1]),
                [
                    {"name": "alpha", "patched": False, "target": "alpha"},
                    {"name": "alpha-patched", "patched": True, "target": "alpha"},
                    {"name": "beta", "patched": False, "target": "beta"},
                ],
            )

    def test_gate_fails_only_on_patched_failures_and_regressions(self):
        previous = {
            "tag": "v1",
            "targets": [
                {"status": "success", "target": "working"},
                {"status": "failure", "target": "broken"},
                {"status": "failure", "target": "broken-patched"},
            ],
        }
        for name, patched, status, manifest, fails in [
            ("working", False, "success", previous, False),
            ("working", False, "failure", previous, True),
            ("working", False, None, previous, True),
            ("broken", False, "failure", previous, False),
            ("new", False, "failure", previous, False),
            ("working", False, "failure", None, False),
            ("broken-patched", True, "success", previous, False),
            ("broken-patched", True, "failure", previous, True),
            ("broken-patched", True, "skipped", None, True),
        ]:
            with (
                self.subTest(name=name, status=status, previous=bool(manifest)),
                tempfile.TemporaryDirectory() as directory,
                contextlib.chdir(directory),
                contextlib.redirect_stdout(io.StringIO()),
                patch.object(firmware, "previous_manifest", return_value=manifest),
            ):
                if status:
                    path = Path("results") / name / "result.json"
                    path.parent.mkdir(parents=True)
                    path.write_text(json.dumps({"files": [], "status": status}))
                builds = [{"name": name, "patched": patched, "target": name}]
                with (
                    self.assertRaises(SystemExit) if fails else contextlib.nullcontext()
                ):
                    firmware.gate("2026-10-02", json.dumps(builds))

    def test_manifest_keeps_original_and_patched_variants_separate(self):
        builds = [
            {"name": "hardware", "patched": False, "target": "hardware"},
            {"name": "hardware-patched", "patched": True, "target": "hardware"},
            {"name": "other-patched", "patched": True, "target": "other"},
        ]
        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.chdir(directory),
            patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds", GITHUB_RUN_ID="1"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            build = Path("upstream/.pio/build/hardware")
            build.mkdir(parents=True)
            (build / "firmware.bin").write_bytes(b"original")
            firmware.pack("hardware", "success", "hardware")
            (build / "firmware.bin").write_bytes(b"patched")
            firmware.pack("hardware", "success", "hardware-patched")
            self.assertEqual(
                Path("results/hardware/hardware-application.bin").read_bytes(),
                b"original",
            )
            self.assertEqual(
                Path(
                    "results/hardware-patched/hardware-patched-application.bin"
                ).read_bytes(),
                b"patched",
            )
            firmware.manifest("v1", "commit", "2026-10-01", json.dumps(builds))
            manifest = json.loads(Path("manifest.json").read_text())
            self.assertEqual(manifest["published_at"], "2026-10-01")
            original, patched, missing = manifest["targets"]
            self.assertFalse(original["patched"])
            self.assertEqual(patched["environment"], "hardware")
            self.assertTrue(patched["patched"])
            self.assertEqual(patched["target"], "hardware-patched")
            self.assertEqual(
                missing,
                {
                    "environment": "other",
                    "files": [],
                    "patched": True,
                    "status": "failure",
                    "target": "other-patched",
                },
            )

    def test_manifest_fails_only_when_no_target_succeeded(self):
        builds = [
            {"name": name, "patched": False, "target": name}
            for name in ("first", "second")
        ]
        for statuses, fails in [
            (("success", "failure"), False),
            (("failure", "failure"), True),
            ((None, None), True),
        ]:
            with (
                self.subTest(statuses=statuses),
                tempfile.TemporaryDirectory() as directory,
                contextlib.chdir(directory),
                patch.dict(
                    os.environ, GITHUB_REPOSITORY="owner/builds", GITHUB_RUN_ID="1"
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                for build, status in zip(builds, statuses, strict=True):
                    if status:
                        path = Path("results") / build["name"] / "result.json"
                        path.parent.mkdir(parents=True)
                        path.write_text(json.dumps({"files": [], "status": status}))
                arguments = ("v1", "commit", "2026-10-01", json.dumps(builds))
                if fails:
                    with self.assertRaises(SystemExit) as error:
                        firmware.manifest(*arguments)
                    self.assertEqual(error.exception.code, 1)
                    self.assertFalse(Path("manifest.json").exists())
                else:
                    firmware.manifest(*arguments)
                    self.assertIn(
                        "Failed targets: second", Path("release-notes.md").read_text()
                    )
                    self.assertTrue(Path("manifest.json").exists())

    def test_pack_finds_bootloader_at_each_chip_offset(self):
        # 24-byte image headers: magic byte, then the chip ID at byte 12.
        for padding, chip_id, expected in [
            (0, 9, "ESP32-S3"),
            (0x2000, 23, "ESP32-C5"),
            (0, 999, None),
        ]:
            header = b"\xe9" + bytes(11) + chip_id.to_bytes(2, "little") + bytes(10)
            image = b"\xff" * padding + header
            with (
                self.subTest(expected=expected),
                tempfile.TemporaryDirectory() as directory,
                contextlib.chdir(directory),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                build = Path("upstream/.pio/build/hardware")
                build.mkdir(parents=True)
                (build / "firmware.bin").write_bytes(b"application")
                (build / "merged_firmware.bin").write_bytes(image)
                firmware.pack("hardware", "success", "hardware")
                result = json.loads(Path("results/hardware/result.json").read_text())
                flash = result["flash"]
                self.assertEqual(flash and flash["chipFamily"], expected)
                if expected:
                    self.assertEqual(flash["file"], "hardware-full-flash.bin")
                    self.assertTrue(
                        Path("results/hardware/hardware-full-flash.bin").is_file()
                    )
                else:
                    self.assertEqual(
                        [item["name"] for item in result["files"]],
                        ["hardware-application.bin"],
                    )
                    self.assertFalse(
                        Path("results/hardware/hardware-full-flash.bin").exists()
                    )

    def test_plan_selects_release_and_latest_marker(self):
        upstream = [
            {"prerelease": False, "published_at": f"2026-10-0{i}", "tag_name": f"v{i}"}
            for i in range(1, 5)
        ]
        for tag, complete, expected, latest in [
            ("", False, "v4", "true"),
            ("", True, "", "false"),
            ("v2", True, "v2", "false"),
            ("v4", True, "v4", "true"),
        ]:
            with (
                self.subTest(tag=tag, complete=complete),
                patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds"),
                patch.object(firmware, "releases", return_value=upstream) as releases,
                patch.object(
                    firmware, "release_complete", return_value=complete
                ) as lookup,
                patch.object(firmware, "output") as output,
            ):
                firmware.plan(tag)
                releases.assert_called_once_with(firmware.UPSTREAM)
                if tag:
                    lookup.assert_not_called()
                else:
                    lookup.assert_called_once_with("owner/builds", "v4")
                self.assertEqual(
                    output.call_args_list,
                    [
                        call("latest", latest),
                        call(
                            "published_at",
                            f"2026-10-0{expected[1:]}" if expected else "",
                        ),
                        call("repository", firmware.UPSTREAM),
                        call("tag", expected),
                    ],
                )

    def test_previous_manifest_uses_nearest_earlier_published_release(self):
        upstream = [
            {"published_at": f"2026-10-0{i}", "tag_name": f"v{i}"} for i in range(1, 6)
        ]
        # v3 has no manifest, v4 is the tag being rebuilt and v5 is newer.
        local = [
            {
                "assets": [{"name": "manifest.json"}] if tag != "v3" else [],
                "tag_name": tag,
            }
            for tag in ("v1", "v2", "v3", "v4", "v5")
        ]
        for published_at, expected in [("2026-10-04", "v2"), ("2026-10-01", None)]:
            with (
                self.subTest(published_at=published_at),
                patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds"),
                patch.object(firmware, "releases", side_effect=[local, upstream]),
                patch.object(
                    firmware, "run", side_effect=lambda *args: json.dumps(args[-1])
                ),
            ):
                self.assertEqual(firmware.previous_manifest(published_at), expected)

    def test_publish_manifest_prunes_only_previously_declared_assets(self):
        previous = {
            "targets": [
                {
                    "files": [
                        {"name": "kept.bin"},
                        {"name": "obsolete.bin"},
                        {"name": "already-removed.bin"},
                    ],
                    "patched": True,
                    "target": "obsolete-patched",
                }
            ]
        }
        current = {"targets": [{"files": [{"name": "kept.bin"}], "patched": False}]}
        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.chdir(directory),
            patch.object(
                firmware,
                "run",
                side_effect=[
                    "manifest.json\nkept.bin\nobsolete.bin\nobsolete-patched-source.tar.gz\nupstream-source.tar.gz\nother.bin",
                    json.dumps(previous),
                    "",
                    "",
                    "",
                ],
            ) as run,
        ):
            Path("manifest.json").write_text(json.dumps(current))
            firmware.publish_manifest("v1")

        self.assertEqual(
            run.call_args_list[2:],
            [
                call(
                    "gh",
                    "release",
                    "delete-asset",
                    "--yes",
                    "--",
                    "v1",
                    "obsolete-patched-source.tar.gz",
                ),
                call(
                    "gh", "release", "delete-asset", "--yes", "--", "v1", "obsolete.bin"
                ),
                call(
                    "gh", "release", "upload", "--clobber", "--", "v1", "manifest.json"
                ),
            ],
        )

    def test_plan_retries_existing_release_until_manifest_is_published(self):
        upstream = [
            {"prerelease": False, "published_at": "2026-10-01", "tag_name": "v1"}
        ]
        for assets, expected in [
            (["a-application.bin"], "v1"),
            (["a-application.bin", "manifest.json"], ""),
        ]:
            body = json.dumps({"assets": [{"name": name} for name in assets]})
            with (
                self.subTest(assets=assets),
                patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds"),
                patch.object(firmware, "releases", return_value=upstream),
                patch.object(firmware.subprocess, "run") as request,
                patch.object(firmware, "output") as output,
            ):
                request.return_value = firmware.subprocess.CompletedProcess(
                    [],
                    0,
                    stdout=f"HTTP/2.0 200 OK\nEtag: x\n\n{body}",
                    stderr="",
                )
                firmware.plan()
                self.assertIn(call("tag", expected), output.call_args_list)

    def test_release_lookup_distinguishes_missing_from_api_errors(self):
        complete = '{"assets": [{"name": "manifest.json"}]}'
        for status, code, body, expected in [
            (200, 0, complete, True),
            (200, 0, '{"assets": []}', False),
            (404, 1, "{}", False),
            (403, 1, "{}", None),
        ]:
            with (
                self.subTest(status=status, body=body),
                patch.object(firmware.subprocess, "run") as request,
            ):
                request.return_value = firmware.subprocess.CompletedProcess(
                    [], code, stdout=f"HTTP/2.0 {status} Status\n\n{body}", stderr=""
                )
                if expected is None:
                    with self.assertRaisesRegex(RuntimeError, "403"):
                        firmware.release_complete("owner/builds", "release/v1")
                else:
                    self.assertEqual(
                        firmware.release_complete("owner/builds", "release/v1"),
                        expected,
                    )
                self.assertEqual(
                    request.call_args.args[0][-1],
                    "repos/owner/builds/releases/tags/release%2Fv1",
                )

    def test_catalogue_skips_missing_release_assets(self):
        manifest = {
            "published_at": "2026-10-01",
            "tag": "v1",
            "targets": [
                {
                    "files": [
                        {"name": "a-application.bin"},
                        {"name": "a-full-flash.bin"},
                    ],
                    "flash": {"file": "a-full-flash.bin"},
                    "target": "a",
                }
            ],
        }
        release = {
            "assets": [
                {
                    "browser_download_url": "https://example.com/" + name,
                    "name": name,
                    "updated_at": "2026-10-02",
                    "url": "api/" + name,
                }
                for name in ("a-application.bin", "manifest.json")
            ],
            "html_url": "https://example.com/v1",
            "tag_name": "v1",
        }
        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.chdir(directory),
            contextlib.redirect_stdout(io.StringIO()) as stdout,
            patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds"),
            patch.object(catalogue, "releases", return_value=[release]),
            patch.object(catalogue, "run", return_value=json.dumps(manifest)),
        ):
            Path("site").mkdir()
            catalogue.main()
            result = json.loads(Path("site/catalogue.json").read_text())[0]["targets"][
                0
            ]
        self.assertEqual(
            [item["name"] for item in result["files"]], ["a-application.bin"]
        )
        self.assertIsNone(result["flash"])
        self.assertIn("v1 is missing a-full-flash.bin", stdout.getvalue())

    def test_catalogue_keeps_older_images_downloadable_when_pages_budget_is_full(self):
        binary = b"small fixture"
        budget = 750 * 1024 * 1024
        newest, newest_release = self._downloadable_release("v2", binary)
        older, older_release = self._downloadable_release("v1", binary)
        second, second_release = self._downloadable_release("v2", binary, "second")
        newest["targets"].extend(second["targets"])
        newest_release["assets"].append(second_release["assets"][0])
        newest["published_at"] = "2026-10-02"
        newest["targets"][0]["flash"]["size"] = budget - len(binary)

        def run_command(*args):
            if args[1] == "api":
                return json.dumps(older if args[2] == "api/v1/manifest" else newest)
            destination = Path(args[args.index("--dir") + 1])
            for flag, value in pairwise(args):
                if flag == "--pattern":
                    (destination / value).write_bytes(binary)
            return ""

        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.chdir(directory),
            patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds"),
            patch.object(
                catalogue, "releases", return_value=[older_release, newest_release]
            ),
            patch.object(catalogue, "run", side_effect=run_command) as run,
        ):
            Path("site").mkdir()
            catalogue.main()
            entries = json.loads(Path("site/catalogue.json").read_text())
            self.assertEqual([entry["tag"] for entry in entries], ["v2", "v1"])
            self.assertEqual(
                [result["flash"]["path"] for result in entries[0]["targets"]],
                [
                    "firmware/v2/hardware-full-flash.bin",
                    "firmware/v2/second-full-flash.bin",
                ],
            )
            fallback = entries[1]["targets"][0]
            self.assertNotIn("path", fallback["flash"])
            self.assertEqual(
                fallback["files"][0]["url"], "https://example.com/v1/firmware.bin"
            )
            self.assertEqual(
                fallback["files"][0]["sha256"], hashlib.sha256(binary).hexdigest()
            )
            self.assertFalse(Path("site/firmware/v1").exists())
            downloads = [
                request.args
                for request in run.call_args_list
                if request.args[1] == "release"
            ]
            self.assertEqual(len(downloads), 1)
            self.assertEqual(downloads[0][:4], ("gh", "release", "download", "v2"))
            self.assertEqual(
                downloads[0][-4:],
                (
                    "--pattern",
                    "hardware-full-flash.bin",
                    "--pattern",
                    "second-full-flash.bin",
                ),
            )

    def test_catalogue_rejects_download_with_wrong_checksum(self):
        manifest, release = self._downloadable_release("v1", b"right")

        def run_command(*args):
            if args[1] == "api":
                return json.dumps(manifest)
            destination = Path(args[args.index("--dir") + 1])
            (destination / "hardware-full-flash.bin").write_bytes(b"wrong")
            return ""

        with (
            tempfile.TemporaryDirectory() as directory,
            contextlib.chdir(directory),
            patch.dict(os.environ, GITHUB_REPOSITORY="owner/builds"),
            patch.object(catalogue, "releases", return_value=[release]),
            patch.object(catalogue, "run", side_effect=run_command),
            self.assertRaisesRegex(ValueError, "SHA-256 mismatch"),
        ):
            catalogue.main()

    def test_symlinked_patch_is_discovered_and_applied(self):
        config = [["env:beta", [["board", "esp32"], ["build_flags", ["-DBOARD_BETA"]]]]]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for target in ("alpha", "beta"):
                (root / target).mkdir()
            (root / "alpha/0001-fix.patch").write_text(
                "--- a/file\n+++ b/file\n@@ -1 +1 @@\n-old\n+new\n"
            )
            shared = root / "beta/0001-fix.patch"
            shared.symlink_to("../alpha/0001-fix.patch")
            path = root / "config.json"
            path.write_text(json.dumps(config))
            with (
                patch.object(firmware, "PATCHES", root),
                patch.object(firmware, "output") as output,
                contextlib.redirect_stdout(io.StringIO()),
            ):
                firmware.discover(path)
            self.assertIn(
                {"name": "beta-patched", "patched": True, "target": "beta"},
                json.loads(output.call_args.args[1]),
            )
            upstream = root / "upstream"
            upstream.mkdir()
            (upstream / "file").write_text("old\n")
            subprocess.run(["git", "init", "-q", upstream], check=True)
            subprocess.run(["git", "-C", upstream, "apply", shared], check=True)
            self.assertEqual((upstream / "file").read_text(), "new\n")

    def test_failure_never_packages_leftover_binaries(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.chdir(directory):
            build = Path("upstream/.pio/build/hardware")
            build.mkdir(parents=True)
            (build / "firmware.bin").write_bytes(b"stale")
            firmware.pack("hardware", "failure", "hardware")
            result = json.loads(Path("results/hardware/result.json").read_text())
            self.assertEqual(result["files"], [])
            self.assertEqual(list(Path("results").rglob("*.bin")), [])

    def _downloadable_release(self, tag, binary, target="hardware"):
        name = f"{target}-full-flash.bin"
        manifest = {
            "published_at": "2026-10-01",
            "tag": tag,
            "targets": [
                {
                    "target": target,
                    "files": [
                        {"name": name, "sha256": hashlib.sha256(binary).hexdigest()}
                    ],
                    "flash": {"file": name, "size": len(binary), "chipFamily": "ESP32"},
                }
            ],
        }
        release = {
            "tag_name": tag,
            "html_url": f"https://example.com/{tag}",
            "assets": [
                {
                    "name": name,
                    "browser_download_url": f"https://example.com/{tag}/firmware.bin",
                },
                {
                    "name": "manifest.json",
                    "browser_download_url": f"https://example.com/{tag}/manifest.json",
                    "url": f"api/{tag}/manifest",
                    "updated_at": "2026-10-02",
                },
            ],
        }
        return manifest, release


if __name__ == "__main__":
    unittest.main()
