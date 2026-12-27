# Public configuration templates

See [Configuration](../docs/en/CONFIGURATION.md) or [Konfiguration](../docs/de/CONFIGURATION.md) for provider credentials, routes, video, alerts and the offline preflight.

| Template | Installed private path | Usual checkout path |
| --- | --- | --- |
| [config.example.toml](config.example.toml) | `config/config.toml` | `config.local.toml` |
| [.env.example](.env.example) | `config/.env` | `.env` |

The installer creates both private files. Edit them as the owner, keep them at `0600` and preserve them across updates. Installed code has no implicit `.env` path. The unit sets `TRAILCAM_SECRETS_FILE`. Set it explicitly for manual worker runs. See the [credential rules](../docs/en/CONFIGURATION.md#credentials).

The TOML starts with global settings, one enabled Ucon starter and disabled dual-route Ucon and UBox examples. Replace or disable the starter before use. Review placeholders, clock zones and recipients before enabling further cameras. Alerts default to off. Retention defaults to on. The parser reference follows the example blocks.

The dual-route examples pair an archive mailbox with a single-image [third-party portal](../docs/en/CONFIGURATION.md#third-party-image-portals). Both use STARTTLS. Supply the portal server and addresses yourself and set `SMTP_PORTAL_PASSWORD` in the private credentials file. Every authenticated route requires `username` and `password_env`. Remove any literal `password` keys from older configurations, including disabled examples, before the offline check.
