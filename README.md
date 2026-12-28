# Beurer CosyNight

Home Assistant custom integration for controlling [Beurer CosyNight](https://www.beurer.com/) heated mattress pads via the Beurer cloud API. It signs in through Beurer's central login (`sso.connect.beurer.com`) and talks to the CosyNight backend (`cosynight.connect.beurer.com`), the same services the CosyNight app 1.8 uses.

## Installation

The integration needs Home Assistant 2026.10.4 or newer.

### HACS (recommended)

1. Open HACS in Home Assistant
2. Go to **Integrations** > **Custom repositories**
3. Add this repository URL: `https://github.com/damonkohler/home-assistant-beurer-cosynight`
4. Select **Integration** as the category
5. Install **Beurer CosyNight** and restart Home Assistant

### Manual

1. Copy the `custom_components/beurer_cosynight` folder into your `config/custom_components/` directory
2. Restart Home Assistant

## Configuration

This integration is configured through the Home Assistant UI:

1. Go to **Settings** > **Devices & services** > **Add integration**
2. Search for **Beurer CosyNight**
3. Enter your Beurer account email and password, the same ones you use in the CosyNight app

Sign into the CosyNight app (version 1.8 or later) once with the account before you set up the integration. Beurer's new login only lists blankets for accounts that have done so; until then the form reports that the account has no CosyNight underblanket.

The form checks the login and that the account lists at least one blanket. If it fails, it says why: wrong email or password, an account that is not confirmed, locked or waiting for deletion, no CosyNight blankets on the account, Beurer unreachable, or an unexpected server answer.

### Re-authentication

When Beurer's login rejects the stored email and password, the integration stops trying them, so it cannot lock your account, and prompts you to re-authenticate:

1. A "Re-authenticate" notification will appear in **Settings** > **Devices & services** for the Beurer CosyNight integration
2. Click **Re-authenticate** and enter your updated email and password
3. The integration will validate the new credentials and resume normal operation

The integration makes no further login attempts until a re-authentication succeeds, also across Home Assistant restarts. Other problems, such as Beurer being unreachable, a login-server error or an account without CosyNight access, do not ask you to re-authenticate; the integration retries on its own and logs the cause.

If the new credentials belong to a different account than the original setup, the re-authentication will be aborted to prevent accidental account switching.

### Upgrading from 2.x

Version 3.0.0 moves to Beurer's new login and backend. Beurer stopped the old cloud on 2026-12-01, so 2.x no longer works. When you open an older CosyNight app, it makes you update to version 1.8.

1. Update the CosyNight app to version 1.8 or later and sign in with the same Beurer account (email and password) that Home Assistant uses. Beurer's new login only lists blankets for an account that has signed into the app 1.8 at least once.
2. Check in the app that your blankets are listed and that you can control them.
3. Update the integration to 3.0.0: in HACS, open **Beurer CosyNight** and download version 3.0.0; for a manual install, replace `config/custom_components/beurer_cosynight` with the 3.0.0 folder.
4. Restart Home Assistant.
5. Open **Settings** > **Devices & services** > **Beurer CosyNight** and check that the blanket entities are available, that no duplicate entities with a `_2` suffix appeared, and that Home Assistant shows no re-authentication notification. The integration logs in with the email and password it already has.

If the entities stay unavailable, the integration keeps retrying and the Home Assistant log says why. When the log says the account has no CosyNight device access, do steps 1 and 2; the next retry picks the blankets up, or reload the integration to retry at once. When Beurer rejects the stored email and password, Home Assistant asks you to re-authenticate (see [Re-authentication](#re-authentication)).

#### Setup and re-authentication errors

When the login check fails, the setup or re-authentication form shows one of these errors:

- **Beurer did not accept this email and password.** Check them, for example by signing into the CosyNight app with them, and enter them again.
- **Your Beurer account is not confirmed yet.** Open the confirmation email Beurer sent you, confirm the account, then try again.
- **Your Beurer account is locked.** Unlock it or reset your password in the CosyNight app, then try again, with the new password if you changed it.
- **Your Beurer account or its CosyNight app registration is waiting for deletion, so Beurer refuses the login.** No login works for this account while the deletion is pending. If you did not ask for the deletion, contact Beurer support.
- **You are signed in, but this account has no CosyNight underblanket.** Sign into the CosyNight app 1.8 or later once with this account, check that your blankets are listed there, then try again (steps 1 and 2 above).
- **Cannot reach Beurer's servers, or they are failing right now.** Check Home Assistant's network connection and try again later.
- **Beurer's servers refused the request or sent an answer this integration does not understand.** Try again later. The Home Assistant log has the details, which help when you report the problem.

Re-authentication can also stop with **The credentials belong to a different account.** The email you entered is not the one the integration was set up with, and the integration does not switch accounts. Re-authenticate with the email exactly as you entered it at setup, including capital letters, or remove the integration entry and add the other account as a new one.

## Entities

Each connected mattress pad creates the following entities:

| Entity | Type | Description |
|--------|------|-------------|
| **Body Zone** | Select (0–9) | Heating level for the body zone. `0` is off. |
| **Feet Zone** | Select (0–9) | Heating level for the feet zone. `0` is off. |
| **Timer** | Number (1–240 min) | Session duration in minutes. Defaults to 60. Input via numeric box. |
| **Remaining Time** | Sensor (seconds) | Time remaining in the current heating session. |
| **Stop** | Button | Immediately stops the active heating session. |

Changing a zone level or timer starts (or updates) a heating session on the device. The **Stop** button sets both zones to 0 and ends the session.

## Services

### `beurer_cosynight.quickstart`

Start heating with explicit body and feet zone levels in a single API call. This is the preferred method for automations that need to set both zones simultaneously, as it avoids race conditions from concurrent zone updates.

| Parameter | Required | Description |
|-----------|----------|-------------|
| `device_id` | Yes | The HA device ID of the Beurer CosyNight device. |
| `body` | Yes | Heating level for the body zone (0-9). |
| `feet` | Yes | Heating level for the feet zone (0-9). |
| `timer` | No | Session duration in whole minutes (1-240). If omitted, the device's **Timer** entity sets the duration. |

**Example automation:**

```yaml
- action: beurer_cosynight.quickstart
  data:
    device_id: your_device_id_here
    body: 3
    feet: 3
    timer: 90
```

**Why use quickstart instead of zone selects?** When you call `select.select_option` on the body and feet zone entities sequentially, each call sends a separate API request to the Beurer cloud. The second request can race with the first, potentially overwriting the body setting back to its prior value. The quickstart service sets both zones in a single API request, eliminating this race condition. Both methods acquire the same per-device lock to prevent interleaving with other operations.

## License

[Apache 2.0](LICENSE)
