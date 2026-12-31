"""Discover upstream firmware and publish build results."""

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

from github_releases import releases, run

PATCHES = Path(__file__).resolve().parents[2] / "patches"
UPSTREAM = "usetrmnl/trmnl-firmware"


def discover(path):
    config = json.loads(Path(path).read_text())
    targets = []
    skipped = []
    for section, pairs in config:
        if not section.startswith("env:"):
            continue
        name = section[4:]
        options = dict(pairs)
        flags = str(options.get("build_flags", ""))
        # Base environments have no device selection; tests replace the application.
        device = re.search(r"(?:BOARD_[A-Z0-9_]+|DEVICE_MODEL)\b", flags)
        if options.get("board") and device and not options.get("test_build_src"):
            targets.append(name)
        else:
            skipped.append(name)
    if not targets:
        raise ValueError(
            "No firmware targets found; inspect the upstream configuration"
        )
    print("Excluded test/base environments:", ", ".join(sorted(skipped)))
    builds = []
    for target in sorted(targets):
        builds.append({"name": target, "patched": False, "target": target})
        if any((PATCHES / target).glob("*.patch")):
            builds.append(
                {"name": f"{target}-patched", "patched": True, "target": target}
            )
    output("builds", json.dumps(builds, separators=(",", ":")))


def gate(published_at, builds):
    previous = previous_manifest(published_at)
    succeeded = {
        result["target"]
        for result in (previous or {"targets": []})["targets"]
        if result["status"] == "success"
    }
    print("Comparing against", previous["tag"] if previous else "no earlier release")
    blocking = []
    for result in load_results(builds):
        if result["status"] == "success":
            continue
        name = result["target"]
        if result["patched"] or name in succeeded:
            blocking.append(name)
            reason = "patched variant" if result["patched"] else "regression"
            print(f"::error::{name} failed to build ({reason})")
        else:
            print(f"::notice::{name} failed to build (expected, no earlier success)")
    if blocking:
        sys.exit(1)


def load_results(builds):
    results = []
    for build in json.loads(builds):
        name = build["name"]
        path = Path("results") / name / "result.json"
        result = (
            json.loads(path.read_text())
            if path.exists()
            else {"status": "failure", "files": []}
        )
        result.update(
            environment=build["target"],
            patched=build["patched"],
            target=name,
        )
        results.append(result)
    return results


def manifest(tag, sha, published_at, builds):
    repo = os.environ["GITHUB_REPOSITORY"]
    results = load_results(builds)
    # A published manifest stops scheduled runs retrying its tag.
    if not any(result["status"] == "success" for result in results):
        print("::error::No targets built successfully; not publishing a release")
        sys.exit(1)
    manifest = {
        "commit": sha,
        "published_at": published_at,
        "run": f"https://github.com/{repo}/actions/runs/{os.environ['GITHUB_RUN_ID']}",
        "tag": tag,
        "targets": results,
    }
    Path("manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    failed = [result["target"] for result in results if result["status"] != "success"]
    notes = (
        f"Community builds of [{UPSTREAM} {tag}](https://github.com/{UPSTREAM}/tree/{sha}).\n\n"
        f"Upstream commit: `{sha}`. [Build logs]({manifest['run']}).\n\n"
        "Firmware is GPL-3.0; the exact prepared source is attached, including any "
        "local adjustments for explicitly patched variants. Each patched variant has its own "
        "source archive. Application binaries are not full-flash images.\n\n"
        + (
            "Failed targets: " + ", ".join(failed)
            if failed
            else "All discovered targets built successfully."
        )
    )
    Path("release-notes.md").write_text(notes + "\n")
    if failed:
        print(
            f"::warning::{len(failed)} targets failed; see release manifest and build logs"
        )


def output(name, value):
    with open(os.environ["GITHUB_OUTPUT"], "a") as stream:
        stream.write(f"{name}={value}\n")


def previous_manifest(published_at):
    repo = os.environ["GITHUB_REPOSITORY"]
    published = {
        release["tag_name"]
        for release in releases(repo)
        if any(asset["name"] == "manifest.json" for asset in release["assets"])
    }
    # Order by upstream date: rebuilding an older tag changes local release dates.
    earlier = [
        release
        for release in releases(UPSTREAM)
        if release["published_at"] < published_at and release["tag_name"] in published
    ]
    if not earlier:
        return None
    tag = max(earlier, key=lambda release: release["published_at"])["tag_name"]
    return json.loads(
        run(
            "gh",
            "release",
            "download",
            "--repo",
            repo,
            "--pattern",
            "manifest.json",
            "-O",
            "-",
            "--",
            tag,
        )
    )


def publish_manifest(tag):
    assets = set(
        run(
            "gh",
            "release",
            "view",
            "--json",
            "assets",
            "--jq",
            ".assets[].name",
            "--",
            tag,
        ).splitlines()
    )
    if "manifest.json" in assets:
        previous = json.loads(
            run(
                "gh",
                "release",
                "download",
                "--pattern",
                "manifest.json",
                "-O",
                "-",
                "--",
                tag,
            )
        )
        current = json.loads(Path("manifest.json").read_text())
        old_assets, new_assets = (
            {
                item["name"]
                for result in release["targets"]
                for item in result["files"]
                if item["name"].endswith(".bin")
            }
            | {
                f"{result['target']}-source.tar.gz"
                for result in release["targets"]
                if result.get("patched")
            }
            for release in (previous, current)
        )
        for name in sorted((old_assets - new_assets) & assets):
            run("gh", "release", "delete-asset", "--yes", "--", tag, name)
    run("gh", "release", "upload", "--clobber", "--", tag, "manifest.json")


def pack(target, outcome, name):
    destination = Path("results") / name
    destination.mkdir(parents=True, exist_ok=True)
    files = []
    flash = None
    if outcome == "success":
        build = Path("upstream/.pio/build") / target
        if not (build / "firmware.bin").is_file():
            raise ValueError(f"Missing firmware.bin for {target}")
        for filename, kind in [
            ("firmware.bin", "application"),
            ("merged_firmware.bin", "full-flash"),
        ]:
            source = build / filename
            if source.is_file():
                filename = f"{name}-{kind}.bin"
                data = source.read_bytes()
                # ESP image headers identify the chip, independent of target names.
                # Upstream merged images start at offset zero, so each chip's
                # bootloader sits at its own flash offset.
                if kind == "full-flash":
                    from esptool.targets import CHIP_DEFS

                    for chip in sorted(
                        CHIP_DEFS.values(),
                        key=lambda chip: chip.BOOTLOADER_FLASH_OFFSET,
                    ):
                        header = data[chip.BOOTLOADER_FLASH_OFFSET :][:14]
                        if (
                            len(header) == 14
                            and header[0] == 0xE9
                            and int.from_bytes(header[12:], "little")
                            == getattr(chip, "IMAGE_CHIP_ID", None)
                        ):
                            flash = {
                                "chipFamily": chip.CHIP_NAME,
                                "file": filename,
                                "size": len(data),
                            }
                            break
                    if flash is None:
                        print(
                            f"::warning::Skipping {filename}: no valid ESP bootloader header found"
                        )
                        continue
                (destination / filename).write_bytes(data)
                files.append(
                    {"name": filename, "sha256": hashlib.sha256(data).hexdigest()}
                )
    (destination / "result.json").write_text(
        json.dumps(
            {
                "status": outcome,
                "files": files,
                "flash": flash,
            }
        )
    )


def release_complete(repo, tag):
    endpoint = f"repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}"
    response = subprocess.run(
        ("gh", "api", "--include", endpoint),
        capture_output=True,
        check=False,
        text=True,
    )
    if response.returncode == 0:
        # The manifest is uploaded last, so without it publishing did not finish.
        release = json.loads(response.stdout.partition("\n\n")[2])
        return any(asset["name"] == "manifest.json" for asset in release["assets"])
    status = response.stdout.partition("\n")[0]
    if status.split(maxsplit=2)[1:2] == ["404"]:
        return False
    detail = (
        response.stderr.strip() or status or f"gh exited with {response.returncode}"
    )
    raise RuntimeError(f"Could not check release {tag!r}: {detail}")


def plan(tag=""):
    upstream = [release for release in releases(UPSTREAM) if not release["prerelease"]]
    upstream.sort(key=lambda release: release["published_at"])
    if tag:
        matches = [release for release in upstream if release["tag_name"] == tag]
        if not matches:
            raise ValueError("Choose a published, stable upstream release tag")
        selected = matches[0]
    else:
        selected = upstream[-1] if upstream else None
        if selected and release_complete(
            os.environ["GITHUB_REPOSITORY"], selected["tag_name"]
        ):
            selected = None
    tag = selected["tag_name"] if selected else ""
    output("latest", str(bool(tag) and tag == upstream[-1]["tag_name"]).lower())
    output("published_at", selected["published_at"] if selected else "")
    output("repository", UPSTREAM)
    output("tag", tag)


if __name__ == "__main__":
    globals()[sys.argv[1]](*sys.argv[2:])
