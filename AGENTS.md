# AGENTS.md

## Invariants

- Discover targets and releases dynamically; do not maintain static target or release lists.
- Poll only the newest stable upstream release (no automatic backfill); rebuilding older tags must not change `Latest`.
- Always build unchanged upstream targets alongside patched variants (`patches/<target>/*.patch`, rationale above the diff) so patch failures never block upstream builds, and publish each variant's exact prepared source archive (GPL-3.0).
- Bump patch-embedded pioarduino platform URLs by hand: newer versions require PlatformIO Core 6.2.0, which breaks upstream's older platforms (`pyproject.toml` pins `platformio!=6.2.0`).
- Keep firmware builds in read-only jobs and publishing in a separate job: upstream PlatformIO builds execute untrusted code.
- Keep the Pages app build-free in `site/index.html`, loading ESP Web Tools from unpkg.
- `catalogue.json` (`tag`, `targets[].status`, `files[].name`/`sha256`/`url`) and `<target>-application.bin` naming are consumed externally by LaraPaper (`maxexcloo/images`).

## Verification

- Run `mise run check`.
- Verify firmware builds with the `Firmware` workflow; a dispatch from a branch builds without publishing.
