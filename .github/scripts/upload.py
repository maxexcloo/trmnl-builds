"""Push the latest firmware release to Kuroshiro panels."""

import hashlib
import json
import os
import sys
import urllib.request
import uuid

RELEASE = "https://github.com/maxexcloo/trmnl-builds/releases/latest/download/"


def fetch(url, body=None, content_type="application/json", method=None):
    request = urllib.request.Request(
        url, body, {"Content-Type": content_type}, method=method
    )
    with urllib.request.urlopen(request) as response:
        return response.read()


def upload(api, name, data, fetch, **fields):
    mark = uuid.uuid4().hex
    body = "".join(
        f'--{mark}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'
        for key, value in fields.items()
    )
    body += (
        f'--{mark}\r\nContent-Disposition: form-data; name="file"; filename="{name}"'
        "\r\nContent-Type: application/octet-stream\r\n\r\n"
    )
    response = fetch(
        f"{api}/firmware/upload",
        body.encode() + data + f"\r\n--{mark}--\r\n".encode(),
        f"multipart/form-data; boundary={mark}",
    )
    return json.loads(response)["id"]


def suffix(name):
    return name.rsplit("_", 1)[-1].lower()


def matches(manifest, model):
    """The built targets for a model, each with its application binary."""
    return [
        (target, file)
        for target in manifest["targets"]
        if target["status"] == "success"
        and suffix(target["environment"]) == suffix(model)
        for file in target["files"]
        if file["name"] == f"{target['target']}-application.bin"
    ]


def update(api, wanted=None, check=False, fetch=fetch):
    """Update the wanted panels, returning whether any had no single target."""
    manifest = json.loads(fetch(RELEASE + "manifest.json"))
    panels = [
        panel
        for panel in json.loads(fetch(f"{api}/devices"))
        if wanted in (None, panel["name"])
    ]
    if not panels:
        sys.exit(f"No panel named {wanted}" if wanted else "No panels found")
    firmware = {
        row["version"]: row["id"]
        for row in json.loads(fetch(f"{api}/firmware"))["firmware"]
    }

    # Device details hold the MAC address and API key, so never print them.
    failed = False
    for panel in panels:
        name = panel["name"]
        device = json.loads(fetch(f"{api}/devices/{panel['id']}"))
        model = device["reported"]["model"]
        if not model:
            print(f"{name}: skipped, no model reported yet")
            continue
        if device["isMirrored"]:
            print(f"{name}: skipped, mirrored panels get firmware from TRMNL")
            continue
        if device["firmwareVersion"] == manifest["tag"].removeprefix("v"):
            print(f"{name}: skipped, already on {manifest['tag']}")
            continue
        targets = matches(manifest, model)
        environments = sorted({target["environment"] for target, _ in targets})
        if len(environments) != 1:
            found = ", ".join(environments) or "no target"
            print(f"{name}: failed, {model} matches {found}", file=sys.stderr)
            failed = True
            continue
        target, file = max(targets, key=lambda match: match[0]["patched"])
        version = f"{manifest['tag']}-{target['target']}"
        if (
            device["pending"]["firmwarePush"]
            and device["targetFirmware"]["version"] == version
        ):
            print(f"{name}: skipped, {version} already pending")
            continue
        if check:
            print(f"{name}: {device['firmwareVersion']} → {version}")
            continue
        if version not in firmware:
            data = fetch(RELEASE + file["name"])
            if hashlib.sha256(data).hexdigest() != file["sha256"]:
                sys.exit(f"{name}: checksum mismatch for {file['name']}")
            firmware[version] = upload(
                api,
                file["name"],
                data,
                fetch,
                version=version,
                compatibleModels=json.dumps([device["deviceModel"]["name"]]),
            )
        fetch(
            f"{api}/devices/{panel['id']}",
            json.dumps(
                {"targetFirmwareId": firmware[version], "updateFirmware": True}
            ).encode(),
            method="PATCH",
        )
        print(f"{name}: {version} installs at the next poll")
    return failed


def main():
    api = os.environ["KUROSHIRO_URL"].rstrip("/") + "/api"
    wanted = os.environ.get("usage_panel")
    sys.exit(update(api, wanted, os.environ.get("usage_check") == "true"))


if __name__ == "__main__":
    main()
