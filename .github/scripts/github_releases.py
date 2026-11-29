"""Read GitHub release data through the GitHub CLI."""

import json
import subprocess


def releases(repo):
    pages = json.loads(
        run("gh", "api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100")
    )
    return [release for page in pages for release in page if not release["draft"]]


def run(*args):
    return subprocess.check_output(args, text=True).strip()
