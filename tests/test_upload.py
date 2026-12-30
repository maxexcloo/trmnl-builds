"""Exercise what an upload sends to Kuroshiro, without a network."""

import contextlib
import hashlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / ".github/scripts"))

import upload

API = "http://kuroshiro.test/api"
DATA = b"firmware\r\n\x00\xff"


def build(name, environment=None, patched=False, status="success"):
    return {
        "target": name,
        "environment": environment or name,
        "patched": patched,
        "status": status,
        "files": [
            {"name": f"{name}-full.bin", "sha256": "unused"},
            {
                "name": f"{name}-application.bin",
                "sha256": hashlib.sha256(DATA).hexdigest(),
            },
        ],
    }


def panel(**changes):
    return {
        "reported": {"model": "reTerminal_E1001"},
        "isMirrored": False,
        "firmwareVersion": "1.0.0",
        "pending": {"firmwarePush": False},
        "targetFirmware": None,
        "deviceModel": {"name": "e1001"},
        **changes,
    }


class MatchesTests(unittest.TestCase):
    def names(self, model, *targets):
        found = upload.matches({"targets": targets}, model)
        return [(target["target"], file["name"]) for target, file in found]

    def test_matches_the_last_part_of_the_name_in_any_case(self):
        self.assertEqual(
            self.names("reterminal_e1001", build("seeed_E1001"), build("seeed_E1003")),
            [("seeed_E1001", "seeed_E1001-application.bin")],
        )

    def test_ignores_failed_builds_and_missing_application_binaries(self):
        partial = {**build("other_E1001"), "files": [{"name": "other_E1001-full.bin"}]}
        self.assertEqual(
            self.names("E1001", build("seeed_E1001", status="failure"), partial), []
        )


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.data = DATA
        self.devices = {"Desk": panel()}
        self.firmware = []
        self.targets = [
            build("seeed_E1001"),
            build("seeed_E1001-patched", "seeed_E1001", patched=True),
        ]

    def fetch(self, url, body=None, content_type="application/json", method=None):
        self.calls.append((method, url, body, content_type))
        if url == upload.RELEASE + "manifest.json":
            return json.dumps({"tag": "v1.1.0", "targets": self.targets}).encode()
        if url.startswith(upload.RELEASE):
            return self.data
        if url == f"{API}/devices":
            return json.dumps([{"id": n, "name": n} for n in self.devices]).encode()
        if url == f"{API}/firmware":
            return json.dumps({"firmware": self.firmware}).encode()
        if url == f"{API}/firmware/upload":
            return b'{"id": "uploaded"}'
        if method == "PATCH":
            return b""
        return json.dumps(self.devices[url.removeprefix(f"{API}/devices/")]).encode()

    def update(self, **options):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            failed = upload.update(API, fetch=self.fetch, **options)
        return failed, output.getvalue(), errors.getvalue()

    def writes(self):
        return [call for call in self.calls if call[2] is not None]

    def test_uploads_the_patched_build_once_and_installs_it_on_each_panel(self):
        self.devices["Shelf"] = panel()
        failed, output, _ = self.update()
        self.assertFalse(failed)
        self.assertIn("Desk: v1.1.0-seeed_E1001-patched installs", output)
        sent, *installs = self.writes()
        _, url, body, content_type = sent
        self.assertEqual(url, f"{API}/firmware/upload")
        mark = content_type.removeprefix("multipart/form-data; boundary=")
        self.assertEqual(
            body,
            (
                f'--{mark}\r\nContent-Disposition: form-data; name="version"\r\n\r\n'
                "v1.1.0-seeed_E1001-patched\r\n"
                f"--{mark}\r\nContent-Disposition: form-data; "
                'name="compatibleModels"\r\n\r\n["e1001"]\r\n'
                f'--{mark}\r\nContent-Disposition: form-data; name="file"; '
                'filename="seeed_E1001-patched-application.bin"\r\n'
                "Content-Type: application/octet-stream\r\n\r\n"
            ).encode()
            + DATA
            + f"\r\n--{mark}--\r\n".encode(),
        )
        self.assertEqual(
            [(method, url, json.loads(body)) for method, url, body, _ in installs],
            [
                (
                    "PATCH",
                    f"{API}/devices/{name}",
                    {"targetFirmwareId": "uploaded", "updateFirmware": True},
                )
                for name in ("Desk", "Shelf")
            ],
        )

    def test_reuses_firmware_already_in_kuroshiro(self):
        self.firmware = [{"version": "v1.1.0-seeed_E1001-patched", "id": "existing"}]
        self.update()
        (install,) = self.writes()
        self.assertEqual(json.loads(install[2])["targetFirmwareId"], "existing")

    def test_skips_panels_that_need_nothing(self):
        cases = {
            "no model reported yet": {"reported": {"model": None}},
            "mirrored panels": {"isMirrored": True},
            "already on v1.1.0": {"firmwareVersion": "1.1.0"},
            "already pending": {
                "pending": {"firmwarePush": True},
                "targetFirmware": {"version": "v1.1.0-seeed_E1001-patched"},
            },
        }
        for reason, changes in cases.items():
            with self.subTest(reason):
                self.devices = {"Desk": panel(**changes)}
                failed, output, _ = self.update()
                self.assertFalse(failed)
                self.assertIn("Desk: skipped, ", output)
                self.assertIn(reason, output)
                self.assertEqual(self.writes(), [])

    def test_check_lists_updates_without_sending_anything(self):
        _, output, _ = self.update(check=True)
        self.assertEqual(output, "Desk: 1.0.0 → v1.1.0-seeed_E1001-patched\n")
        self.assertEqual(self.writes(), [])

    def test_fails_without_a_single_target_but_continues(self):
        self.targets += [build("a_E1002"), build("b_E1002")]
        self.devices = {
            "None": panel(reported={"model": "X"}),
            "Many": panel(reported={"model": "E1002"}),
            "Desk": panel(),
        }
        failed, output, errors = self.update()
        self.assertTrue(failed)
        self.assertIn("None: failed, X matches no target", errors)
        self.assertIn("Many: failed, E1002 matches a_E1002, b_E1002", errors)
        self.assertIn("Desk: v1.1.0-seeed_E1001-patched installs", output)

    def test_checksum_mismatch_stops_before_sending_anything(self):
        self.data = b"corrupt"
        with self.assertRaisesRegex(SystemExit, "Desk: checksum mismatch"):
            self.update()
        self.assertEqual(self.writes(), [])

    def test_updates_only_the_wanted_panel(self):
        self.devices["Shelf"] = panel()
        _, output, _ = self.update(wanted="Shelf", check=True)
        self.assertNotIn("Desk", output)
        self.assertIn("Shelf", output)
        with self.assertRaisesRegex(SystemExit, "No panel named Hall"):
            self.update(wanted="Hall")


class MainTests(unittest.TestCase):
    def test_reads_the_mise_environment(self):
        environment = {
            "KUROSHIRO_URL": "http://kuroshiro.test/",
            "usage_check": "true",
            "usage_panel": "Desk",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(upload, "update", return_value=True) as update,
            self.assertRaises(SystemExit) as stopped,
        ):
            upload.main()
        update.assert_called_once_with(API, "Desk", True)
        self.assertEqual(int(stopped.exception.code), 1)


if __name__ == "__main__":
    unittest.main()
