# Trailcam SMTP Bridge development bundle

This private Linux x86-64 build of [`trailcam-smtp-bridge`](https://github.com/nocusham/trailcam-smtp-bridge) contains the project wheel, templates, license, changelog, selected deployment helpers, dependency pins and a manifest. Install dependencies separately through the installer. No third-party wheels or private state are bundled.

Use the trusted checkout matching `source_commit` in `manifest.json`. Verify the ZIP with the digest from the reviewed build and check its manifest before installation. Use the checkout's `install.sh` as an unprivileged owner with a new target. Run `inspect-fresh` before configuring credentials. The worker stays stopped.

Use a fresh schema-5 queue (`sd_intake`), explicit providers, the native reader, verified camera clock zones and named SMTP routes. Representative live checks covered all four provider/media paths, including UBox type-3 originals on the DL04; the tested UBox app offers no photo toggle and returned that camera to video mode when re-enrolled. The video-only XG-23 and WT08 require `video_jpeg` and system `ffmpeg`. Preserve current SQLite, receipts and media on program rollback. If an exchange is interrupted, keep the service stopped and follow the `--recover` procedure.

The guides live in the source repository. Use the matching revision for this bundle.

- [Installation in English](https://github.com/nocusham/trailcam-smtp-bridge/blob/main/docs/en/INSTALLATION.md) · [Installation auf Deutsch](https://github.com/nocusham/trailcam-smtp-bridge/blob/main/docs/de/INSTALLATION.md)
- [Operations](https://github.com/nocusham/trailcam-smtp-bridge/blob/main/docs/en/OPERATIONS.md) · [Betrieb](https://github.com/nocusham/trailcam-smtp-bridge/blob/main/docs/de/OPERATIONS.md)
- [Build and verification](https://github.com/nocusham/trailcam-smtp-bridge/blob/main/deploy/README.md) · [Release roadmap and approval status](https://github.com/nocusham/trailcam-smtp-bridge/blob/main/docs/development/RELEASE_ROADMAP.md)
