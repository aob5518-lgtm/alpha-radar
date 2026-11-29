# Alpha Radar Android Executor V1

The macOS companion receives production Event Contract intents through the existing authenticated
GET observation route. It uses the same device pairing and Keychain item as Mac Executor. The API
returns every currently reviewable intent, ordered by newest creation time and then ascending
intent UUID. The legacy `intent` field remains available to deployed Mac clients. Android
requires the additive `intents` array before presenting a batch. Risk eligibility, expiry,
kill switch, reconciliation and the Real Bet Ledger continue to be owned by the existing service.

## Local operation

```sh
bash tools/android-executor/package-app.sh "$HOME/Applications"
open "$HOME/Applications/Alpha Radar Android Executor.app"
```

Run the existing Android virtual device and add the approved Alpha Radar HTTPS origin in the
companion. The default ADB binding is `emulator-5554` and `AlphaRadar-Android`. Configure both
for a different slot. The companion verifies the ADB transport ID and AVD name. Window activation
also verifies the process listening on the emulator's loopback console and matches the SDK binary
and AVD argument. The ADB server connection is limited to the local loopback address.

Use the existing Keychain pairing for the same origin. For an unpaired deployment, the existing
pairing setup uses the displayed fingerprint as `MAC_EXECUTOR_DEVICE_TOKEN_SHA256`.
The route is enabled by `MAC_EXECUTOR_OBSERVE_ENABLED`. An installation uses one shared
read-only credential. See [Mac Executor V1](MAC_EXECUTOR_V1.md) for provisioning and revocation.

- **OBSERVE** shows frozen market, duration, direction, premium, payout floor and deadline.
  It alerts once per intent UUID during the companion session and requests emulator window
  activation. The inbox clears after loss of the observation response, server stop, local stop
  or deadline. The browser is optional for receiving alerts.
- **ASSISTED** shows the same frozen terms and supports local OCR of an operator-selected,
  sanitized screenshot. The companion labels absent or conflicting values as unknown. The
  separately authenticated Real Bet Ledger remains the place for human execution review,
  price-drift verification, actual fill reporting and reconciliation.
- **AUTO** is unavailable. The path to enable it requires explicit Event Contracts authorization,
  verified order terms and exchange evidence, and a reviewed adapter using the durable claim
  and reconciliation lifecycle.

## Evidence

The form description distinguishes chart candle interval, contract duration, offered directions,
USDT amount field and displayed payout percentage. A displayed 80% remains a percentage. The
total payout multiple requires a separate explicit field. A form cannot prove submitted terms
or an execution result. The screenshot timestamp shown by the companion is local import time.
Screenshots and raw OCR text stay local and are discarded after extraction. Opening, executing
and reconciling financial orders remains operator-controlled.

The ADB input verification opens Android Settings, validates the foreground, finds the Settings
search control and reads back focus after the tap. It reports whether a fixed harmless test
string was read back and validates a local screenshot in memory. Allow that check to use the
device while it runs.

```sh
swift run --package-path tools/mac-companion AndroidExecutorChecks
swift run --package-path tools/mac-companion AndroidExecutorChecks \
  --settings-test emulator-5554 AlphaRadar-Android
```

Production intent-to-device timing is logged only for actually received intents, with a private
hashed UUID. A natural eligible signal is required to measure production latency.

## Platform capability

The published [Event Contracts FAQ](https://www.binance.com/en/support/faq/detail/172247f1c4b8401ab106fb63900f3825)
is the reference for the app product. The official
[Binance Skills Hub](https://github.com/binance/binance-skills-hub/tree/main/skills) separates
centralized Spot and Futures from Web3 prediction tools. A documented execution capability
for these centralized app 10/30-minute Event Contracts and an account-specific grant remain
unverified. Dedicated execution remains gated on that evidence.
