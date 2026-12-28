# Changelog

## [3.0.1] - 2026-12-28

### Changed

- The integration now needs Home Assistant 2026.10.4 or newer, the version it is tested with. On an older version, stay on 3.0.0.
- Its page in Home Assistant links to the place where you can report a problem.

Your blankets, entities and settings work as in 3.0.0.

## [3.0.0] - 2026-12-05

### Breaking Changes

- **Upgrading:** follow the steps in the README's [Upgrading from 2.x](https://github.com/damonkohler/home-assistant-beurer-cosynight#upgrading-from-2x) section, which also explains each setup and re-authentication error.
- **New Beurer login and backend.** Beurer stopped the old CosyNight cloud (`cosynight.azurewebsites.net`) on 2026-12-01. The integration now signs in through Beurer's central login (`sso.connect.beurer.com`) and controls the blankets through the new CosyNight backend (`cosynight.connect.beurer.com`), as the CosyNight app 1.8 does.
- **Sign into the CosyNight app 1.8 once before upgrading.** The new login only lists blankets for an account that has signed into the app 1.8 or later. Until then, setup keeps retrying and logs that the account has no CosyNight device access.

### Changed

- Existing installs keep their entities and devices: the old token file is ignored and the integration logs in again with the stored email and password.
- A rejected email and password opens re-authentication and stops further login attempts until you re-authenticate, so the integration cannot lock your Beurer account. Other login-server errors, outages and timeouts retry without asking you to re-authenticate.
- While the integration is running and polling, a failed login request is not repeated for at least a minute (five minutes when Beurer reports too many requests, or as long as Beurer asks, up to an hour), so an outage does not send your password over and over. A login that is still valid stays in use meanwhile. When Home Assistant retries setting up the integration, those retries follow Home Assistant's own schedule.
- The setup and re-authentication forms name the problem: wrong credentials, an unconfirmed, locked or deleted account, no CosyNight blankets on the account, Beurer unreachable, or an unexpected server answer. The form only succeeds when the account lists at least one blanket.
- Tokens refresh after 80% of their lifetime, also across Home Assistant restarts; concurrent requests share one login.
- Quickstart `timer` description: whole minutes (1-240), defaulting to the device's Timer number entity.

## [2.0.0] - 2026-04-05

### Breaking Changes

- **Timer entity changed from Select to Number.** The timer is now a `NumberEntity` with a 1-240 minute range (step 1) instead of a `SelectEntity` with fixed 30-minute increments. Existing entity customizations (name overrides, area assignments) are preserved automatically via unchanged unique IDs.
- **Quickstart service `timer` parameter changed from string to integer.** The `timer` parameter now accepts an integer (minutes) instead of a string label. For example, `timer: "1 hour"` becomes `timer: 60`. Automations calling `beurer_cosynight.quickstart` with the old string format will need to be updated.

### Added

- `RestoreEntity` support for the timer -- last-set value persists across HA restarts

## [1.1.0] - 2026-04-05

### Added

- Reauth flow -- re-authenticate directly from the HA UI when credentials expire
- `beurer_cosynight.quickstart` service for automation and script use, with lock serialization

### Fixed

- TOCTOU race: read coordinator state inside lock in select entity
- Proactive token refresh and retry on auth failure
- Type annotations for zone constructors and `HttpClient` protocol

### Changed

- Migrated from `requests` to `aiohttp` for native async HTTP
- Extracted `QUICKSTART_SCHEMA` to module level
- Added pre-commit hooks
- Replaced fragile zone-label test heuristic with call counter
- Code quality improvements

## [1.0.0] - 2026-03-22

Initial release.

- Config flow setup via the HA UI
- Auto-discovers all mattress pads linked to your Beurer account
- Per-device controls: body zone (0-9), feet zone (0-9), timer, stop button, and remaining time sensor
- `beurer_cosynight.quickstart` service for automation and script use

[3.0.0]: https://github.com/damonkohler/home-assistant-beurer-cosynight/releases/tag/v3.0.0
[2.0.0]: https://github.com/damonkohler/home-assistant-beurer-cosynight/releases/tag/v2.0.0
[1.1.0]: https://github.com/damonkohler/home-assistant-beurer-cosynight/releases/tag/v1.1.0
[1.0.0]: https://github.com/damonkohler/home-assistant-beurer-cosynight/releases/tag/v1.0.0
