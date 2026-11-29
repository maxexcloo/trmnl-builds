"""Discover upstream firmware, publish build results, and generate the Pages catalogue."""

import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

PATCHES = Path(__file__).resolve().parents[2] / "patches"
UPSTREAM = "usetrmnl/trmnl-firmware"


def catalogue():
    repo = os.environ["GITHUB_REPOSITORY"]
    entries = []
    for release in releases(repo):
        asset = next(
            (asset for asset in release["assets"] if asset["name"] == "manifest.json"),
            None,
        )
        if not asset:
            continue
        manifest = json.loads(
            run("gh", "api", asset["url"], "-H", "Accept: application/octet-stream")
        )
        urls = {
            asset["name"]: asset["browser_download_url"] for asset in release["assets"]
        }
        for result in manifest["targets"]:
            files = []
            for item in result["files"]:
                if item["name"] not in urls:
                    print(f"::warning::{release['tag_name']} is missing {item['name']}")
                    continue
                item["url"] = urls[item["name"]]
                files.append(item)
            result["files"] = files
            if result.get("flash") and result["flash"]["file"] not in urls:
                result["flash"] = None
        manifest["updated_at"] = asset["updated_at"]
        manifest["url"] = release["html_url"]
        entries.append(manifest)
    entries.sort(key=lambda entry: entry["published_at"], reverse=True)
    # Keep recent images under Pages' 1 GB limit; older images remain file-flashable.
    remaining = 750 * 1024 * 1024
    for entry in entries:
        for result in entry["targets"]:
            flash = result.get("flash")
            if not flash or flash["size"] > remaining:
                continue
            directory = Path("site/firmware") / entry["tag"]
            directory.mkdir(parents=True, exist_ok=True)
            run(
                "gh",
                "release",
                "download",
                entry["tag"],
                "--dir",
                str(directory),
                "--pattern",
                flash["file"],
                "--repo",
                repo,
            )
            remaining -= flash["size"]
            flash["path"] = str((directory / flash["file"]).relative_to("site"))
    Path("site/catalogue.json").write_text(json.dumps(entries, indent=2) + "\n")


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


def manifest(tag, sha, published_at, builds):
    repo = os.environ["GITHUB_REPOSITORY"]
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
                (destination / filename).write_bytes(data)
                files.append(
                    {"name": filename, "sha256": hashlib.sha256(data).hexdigest()}
                )
                # ESP image headers identify the chip, independent of target names.
                # Upstream merged images start with the bootloader at offset zero.
                if kind == "full-flash" and len(data) >= 24 and data[0] == 0xE9:
                    from esptool.targets import CHIP_DEFS

                    chip_id = int.from_bytes(data[12:14], "little")
                    chip = next(
                        (
                            definition.CHIP_NAME
                            for definition in CHIP_DEFS.values()
                            if getattr(definition, "IMAGE_CHIP_ID", None) == chip_id
                        ),
                        None,
                    )
                    if chip:
                        flash = {
                            "chipFamily": chip,
                            "file": filename,
                            "size": len(data),
                        }
    (destination / "result.json").write_text(
        json.dumps(
            {
                "status": outcome,
                "files": files,
                "flash": flash,
            }
        )
    )


def release_exists(repo, tag):
    endpoint = f"repos/{repo}/releases/tags/{urllib.parse.quote(tag, safe='')}"
    response = subprocess.run(
        ("gh", "api", "--include", "--silent", endpoint),
        capture_output=True,
        check=False,
        text=True,
    )
    if response.returncode == 0:
        return True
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
        if selected and release_exists(
            os.environ["GITHUB_REPOSITORY"], selected["tag_name"]
        ):
            selected = None
    tag = selected["tag_name"] if selected else ""
    output("latest", str(bool(tag) and tag == upstream[-1]["tag_name"]).lower())
    output("published_at", selected["published_at"] if selected else "")
    output("repository", UPSTREAM)
    output("tag", tag)


def releases(repo):
    pages = json.loads(
        run("gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100")
    )
    return [release for page in pages for release in page if not release["draft"]]


def run(*args):
    return subprocess.check_output(args, text=True).strip()


if __name__ == "__main__":
    globals()[sys.argv[1]](*sys.argv[2:])
