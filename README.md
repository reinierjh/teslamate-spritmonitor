# TeslaMate–Spritmonitor

An experimental, self-hosted Docker service for comparing TeslaMateApi charging sessions with Spritmonitor. Sessions at the same rounded odometer are grouped. MultiTankcard is not required or included in this version.

**Preview software:** verify results before writing. There is no automatic background import; each eligible entry requires confirmation. Existing entries can be reviewed for an experimental, individually confirmed total-price update; no deletion is implemented.

The read-only comparison lists existing Spritmonitor entries alongside possible TeslaMate matches and differences. Matching considers local start and end dates; new entries use the latest session end date. A matching date and rounded odometer are not proof of identity; unknown units, overlapping sessions and incomplete data are flagged for review. Tire and trailer history cannot be reconstructed reliably and is not automatically judged incorrect.

## Safety and limitations

- TeslaMate costs are summed only when every session in a group has a known positive cost. TeslaMateApi reports both missing and zero costs as zero, so a zero amount requires manual review. Missing costs require explicit user-provided values; unverified currencies prevent writing. The source currency must be configured explicitly; the Spritmonitor currency ID is verified against its API. Cost is sent as a total, not a unit price.
- The service uses the TeslaMateApi `charge_energy_used` response, an estimated charging-side value, not necessarily a direct charging-station meter reading. TeslaMateApi may itself fall back to `charge_energy_added`; the raw source cannot be verified from this response. The service adds no further fallback. Missing values and groups containing multiple sessions require manual review. Eligible review cases allow users to enter and explicitly confirm a total quantity and price; no automatic correction is performed.
- AC/DC is inferred from charge detail samples for the next writable candidate. Missing, inconsistent or mixed evidence is left unknown and omitted from writes. The inferred type is not proof of charger type or a wallbox measurement.
- Charging power is the optional highest observed valid TeslaMate sample, not necessarily the charger's nominal power or its true peak. Unknown values are omitted.
- The final battery percentage comes from the chronologically last session. Charging duration is the sum of non-overlapping TeslaMate session durations, excluding gaps; it is an elapsed sample interval, not verified active charging time. Missing or unsafe values are omitted.
- The entry type is `full` only when the final battery percentage is exactly 100%; otherwise it is `notfull`. New entries include a short application and data-source note; existing notes are not changed.
- `INCLUDE_SESSION_IDS_IN_NOTE=true` optionally adds TeslaMate session IDs to new notes. Notes may be publicly visible; the default is `false`.
- `MEASUREMENT_SOURCE=vehicle` is an explicit opt-in for automatically sourced energy: TeslaMate's estimate is derived from vehicle data and can include losses, while Spritmonitor describes its vehicle measurement as excluding losses. The default is unset. Manually entered energy is not labelled as vehicle-measured.
- Location and GPS are separately opt-in and shown before confirmation. GPS requires configured excluded location names, complete consistent coordinates, authentication to read the preview and explicit consent for each write. Name-based exclusion cannot guarantee privacy if a geofence is missing, renamed or misidentified; confirm the coordinates are not private before sending. Spritmonitor visibility can change; check its privacy settings. GPS is disabled by default.
- The last existing Spritmonitor entry and potential duplicates require manual review. Later changes to a previously written same-odometer group are not automatically applied.
- An existing-entry price update requires a verified, current vehicle backup and an explicit preview and risk acknowledgement. It attempts to preserve visible fields, but Spritmonitor's update semantics and hidden fields cannot be fully verified. Stop external edits during the operation. An uncertain result is locked and never retried automatically; there is no automatic rollback or deletion. This flow has not yet been tested with a live update.
- Record only days on which a trailer was used; unreported days default to no trailer. Record tyre types with their effective dates. Historical assumptions must be checked by the user.
- Optional `DEFAULT_DRIVING_STYLE` and `DEFAULT_STREETS` settings apply to new entries only. Leave them blank if unknown; these defaults are assumptions, not automatically detected driving conditions.
- An uncertain write is locked against retries. A failed response does not prove that nothing was saved: inspect Spritmonitor before taking further action. For an ID-only response, the service checks a new unique ID and the returned record against the attempted values. If some optional fields cannot be verified, it reports that the entry exists but needs review; mismatches or failed checks remain uncertain. No write is retried automatically. Diagnostics contain only safe response structure metadata, not raw values.
- The SQLite database contains user data and the write journal. Back it up securely. Deleting it can undermine duplicate protection. Never publish `.env` files or databases.
- Data routes and mutations require the local API token; the static interface, health check and UI-configuration hint are public. Compose binds to localhost and validates the Host header. Use an SSH tunnel or a properly secured HTTPS reverse proxy with authentication; do not expose the service directly.
- `UI_PROXY_MANAGED_AUTH=true` is a **UI-only setting**, not authentication. Enable it only when a trusted proxy authenticates every request and overwrites `X-Sync-API-Token` with the server-side token. The backend still requires the token. The default is `false`.
- TeslaMateApi is a third-party integration; API changes may break this service.

## Installation

Requirements: Docker Compose, a reachable [TeslaMateApi](https://github.com/tobiasehlert/teslamateapi), a [Spritmonitor application token](https://spritmonitor.de/en/request_apptoken.html), and a personal bearer token. Never share tokens in issues or chat.

1. Copy `.env.example` to `.env`, run `chmod 600 .env`, and enter your own settings. Generate a local API token with `openssl rand -hex 32`. Obtain vehicle, tank, fuel-sort and currency IDs from the respective APIs. Set `TESLAMATE_COST_CURRENCY` and `SPRITMONITOR_CURRENCY_ID` only after verifying the source currency and its Spritmonitor ID; ID `0` is valid. Set the appropriate local time zone.
2. Run `docker compose up -d --build`. The persistent `sync-data` volume stores the application database.
3. Access the local port through an SSH tunnel or a secured HTTPS proxy. For example, from a client with SSH access: `ssh -L 8079:127.0.0.1:8079 <user>@<docker-host>`, then open `http://127.0.0.1:8079/`. Adjust the port if `SYNC_PORT` differs.
4. Enter the local API token in the interface unless a correctly configured trusted proxy supplies it. Record tyre changes and trailer days, then review candidates. Confirm a write only after checking the source data and existing Spritmonitor entries.

For proxy access, configure `SYNC_ALLOWED_HOSTS` for the upstream Host header. Proxy authentication, TLS, firewall rules, token injection and certificate trust must be configured separately; this application does not provide them. Never expose the backend directly to the internet.

For example, a Caddy `reverse_proxy` behind authentication on **every route** can use `header_up X-Sync-API-Token {$SYNC_API_TOKEN}` to overwrite any client-supplied header with a server-side environment variable. Supply that variable securely to Caddy, set the same token for the backend, and only then enable `UI_PROXY_MANAGED_AUTH=true`. Do not commit either environment file. Verify that unauthenticated requests are rejected and that direct backend access is restricted to localhost before relying on this mode.

## Back up before editing existing entries

The backup tool uses only read requests and copies the local SQLite state with SQLite's backup API. It creates a private bundle under the persistent application volume, with checksums and an integrity report. It cannot export hidden fields or guarantee that every field can be restored. The experimental price-update flow verifies the selected backup against the current visible history before proceeding.

Rebuild the application, then run:

```sh
docker compose up -d --build
docker compose exec -T teslamate-spritmonitor-sync sh -c \
  'python /app/backup_tool.py --vehicle-id "$SPRITMONITOR_VEHICLE_ID" --database "$DATABASE_PATH" --output-dir /data/backups'
```

Only continue if the command reports completion. Copy the bundles outside the container volume into a new private directory on the Docker host:

```sh
umask 077
destination=$(mktemp -d "${HOME}/spritmonitor-backups-XXXXXX")
docker cp teslamate-spritmonitor-sync:/data/backups/. "$destination/"
printf 'Private host copy: %s\n' "$destination"
```

Check the bundle's `manifest.json`, including its completion status, file checksums and limitations. Keep a protected copy on a separate machine or backup medium. The files contain private vehicle, location and charging data; do not upload them or share them publicly. An `.incomplete` or `.partial` bundle is not a usable backup.

## Development and SBOM

`requirements.txt` is a hashed Python 3.12 lock. Run `python -m pip install -r requirements-dev.txt` and `python -m pytest -q`. `sbom.cdx.json` is a reproducible CycloneDX 1.6 SBOM for Python application dependencies; regenerate it with `scripts/generate_sbom.sh`. It identifies the base image but excludes OS packages, the Python standard library and preinstalled tools. Scan the built image separately for a complete inventory.
