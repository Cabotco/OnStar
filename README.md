# OnStar for Home Assistant (unofficial)

A native Home Assistant custom integration for GM vehicles with OnStar (Chevrolet, GMC, Buick, Cadillac): diagnostics sensors, location, door lock, horn and lights, and **remote start with an adjustable run time**. It needs no MQTT and no add-on.

It uses GM's private mobile API, ported to Python from [BigThunderSR/OnStarJS](https://github.com/BigThunderSR/OnStarJS). GM can change or block that API at any time. This integration is not affiliated with GM or OnStar. Only US and Canadian accounts are known to work.

## Install

**HACS:** HACS → ⋮ → Custom repositories → add this repo as type *Integration* → install **OnStar (unofficial)** → restart Home Assistant.

**Manual:** copy `custom_components/onstar` into your HA `config/custom_components/` folder → restart.

Then go to **Settings → Devices & services → Add integration → OnStar (unofficial)**.

## Signing in

GM blocks scripted logins, so you sign in once yourself in a desktop browser:

1. Choose **Sign in with my browser**.
2. Open your browser's developer tools (F12). In Chrome or Edge, have the **Console** visible. In Firefox, use the **Network** tab.
3. Click the GM link shown in Home Assistant and sign in normally, including GM's verification code.
4. The last page tries to open `msauth.com.gm.myChevrolet://auth?code=…` and seems to do nothing. Copy that full address:
   - **Chrome or Edge:** from the Console line *"Failed to launch 'msauth.com.gm.myChevrolet://auth?code=…'"*
   - **Firefox:** from the last request in the Network tab (the **Location** response header)
5. Paste it into Home Assistant within a couple of minutes, since codes expire quickly and work only once.

From then on the integration renews its tokens itself. If GM ever ends the session (often after about 60–90 days), Home Assistant shows a **Reconfigure** prompt, and you repeat the sign-in.

**Already use the OnStar2MQTT add-on or the OnStar Auth Token Saver extension?** Choose **Paste a microsoft_tokens.json** and paste the contents of that file.

## What you get

| Entity | Notes |
|---|---|
| Sensors for every diagnostic element GM reports | Odometer, tire pressures, oil life, fuel/battery, and so on. Which ones appear depends on the vehicle, and new ones are added automatically. |
| Vehicle health | Overall status, with recommended action as an attribute. |
| Device tracker | Last known position from OnStar. Use the **Refresh location** button to ask the car for a fresh fix. |
| Doors lock | Lock and unlock. *Assumed state:* GM doesn't report the actual lock status, so this shows the last command sent. |
| Remote start / Stop remote start | Uses the **Remote start run time** number. |
| Remote start run time | Slider (config entity). |
| Remote start ends | Timestamp of the current run (`running`, `extended`, `max_minutes` and `last_error` attributes). |
| Honk and flash / Flash lights / Stop horn and lights | |
| Lock trunk / Unlock trunk | Disabled by default. Enable them if your vehicle supports it. |
| Refresh data / Refresh location | Diagnostic buttons. |

Buttons only appear for commands your vehicle lists as supported. If GM doesn't return a command list, all of them appear.

## Adjustable remote start run time

GM's remote start command has no duration setting. The vehicle runs for a fixed cycle (usually 10 minutes) and allows one extra start before the key has to be used. This integration works around that:

- **Shorter than one cycle:** it starts the car, then sends *cancel start* at the time you chose.
- **Longer than one cycle:** it sends a second start 90 seconds before the first cycle ends. It then cancels at your time, or lets the car shut itself off at the limit.
- **Maximum** ≈ 2 × cycle − 1.5 minutes (18.5 minutes for a 10-minute vehicle). Longer requests are capped.

Set your vehicle's cycle length under **Configure** (most cars are 10 minutes, some newer ones are 15 or 20). You can also turn off the extension there.

Commands go through GM's cloud, so the stop can land 10–60 seconds off from your chosen time. If Home Assistant restarts mid-run, the pending stop is lost, and the car shuts off at the end of its normal cycle.

### In automations

```yaml
action: onstar.remote_start
data:
  minutes: 15          # optional, defaults to the run-time slider
```

```yaml
action: onstar.cancel_remote_start
```

If you have more than one OnStar vehicle, add `config_entry_id`.

## Options

- **Update interval** (default 30 min, minimum 10). GM rate-limits, and polling too often can get commands throttled.
- **Engine run time per remote start**: your vehicle's cycle length.
- **Allow a second start to extend the run time**

## Troubleshooting

- Add this to `configuration.yaml` to get debug logs:
  ```yaml
  logger:
    logs:
      custom_components.onstar: debug
  ```
- *Rate limit hit (429):* wait several minutes, and raise the update interval.
- *Sign-in code rejected:* the code was used already or took too long. The form gives you a new link, so sign in again and paste right away.
- Lock or start fails with HTTP 400 on every attempt: your vehicle may only support the legacy API. The integration falls back to it automatically. If it still fails, open an issue with debug logs (remove your VIN and tokens first).

## License

MIT. Portions are ported from OnStarJS (BigThunderSR, samrum, metheos).
