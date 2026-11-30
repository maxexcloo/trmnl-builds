"""Generate the Pages catalogue and download full-flash images within its budget."""

import hashlib
import json
import os
from pathlib import Path

from github_releases import releases, run


def main():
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
        selected = []
        for result in entry["targets"]:
            flash = result.get("flash")
            if not flash or flash["size"] > remaining:
                continue
            remaining -= flash["size"]
            digest = next(
                item["sha256"]
                for item in result["files"]
                if item["name"] == flash["file"]
            )
            selected.append((flash, digest))
        if not selected:
            continue
        directory = Path("site/firmware") / entry["tag"]
        directory.mkdir(parents=True, exist_ok=True)
        patterns = [
            arg for flash, _ in selected for arg in ("--pattern", flash["file"])
        ]
        run(
            "gh",
            "release",
            "download",
            entry["tag"],
            "--dir",
            str(directory),
            "--repo",
            repo,
            *patterns,
        )
        for flash, digest in selected:
            path = directory / flash["file"]
            with path.open("rb") as image:
                if hashlib.file_digest(image, "sha256").hexdigest() != digest:
                    raise ValueError(f"SHA-256 mismatch for {entry['tag']}/{path.name}")
            flash["path"] = str(path.relative_to("site"))
    Path("site/catalogue.json").write_text(json.dumps(entries, indent=2) + "\n")


if __name__ == "__main__":
    main()
