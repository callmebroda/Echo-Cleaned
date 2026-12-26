# bitchordlite

A strip pipeline for [BitChord](https://github.com/TeamBitChord/BitChord). Clones upstream, applies
the removal rules, verifies, leaves a tree ready to build.

BitChord is the project Laya is forked from — Laya's README says so, and
`github.com/kushagrasinghx/BitChord` redirects to `TeamBitChord/BitChord` — so this follows
`tools/layalite` rule for rule. Where BitChord has no such feature, the rule says so in the report
rather than pretending to have removed it.

## Commands

```bash
python3 bitchordlite.py all              # fetch latest + strip + verify
python3 bitchordlite.py all --ref v1.12
python3 bitchordlite.py strip --dest ./x
python3 bitchordlite.py verify --dest ./x
```

## Rules

| Group | Effect |
|---|---|
| `modules` | `:tv` and `:wearos` dropped from the build — phone APK only |
| `gradle` | single variant, `arm64-v8a` only, `applicationId` set, release signed with the debug key, the watch-APK bundling task gone |
| `res` | non-English `values-*` removed, in `res` and in the Compose resources; low-density buckets removed; `localeFilters` set to `en` |
| `gms` | Google Play Services removed: the Cast framework, the watch Data Layer, the Drive sign-in client and the ADB client the phone used to install the watch app all leave the dependency list; Cast, the watch bridge and Drive sign-in become inert stand-ins that answer "no receiver, no watch, no grant"; the Cast options provider and the watch command service leave the manifest; the Cast dialog, the Wear OS page and the watch installer are deleted, and so are their settings rows, routes and callbacks |
| `onnx` | the ONNX Runtime AAR and its dependency are dropped and the three files that called it are made inert: `BeatTracker`, `VocalTracker`, `StemSeparator` |
| `launch` | no canvas cache, no model downloads and no karaoke stem wipe at launch, the main thread no longer joins the startup thread; no BotGuard WebView prewarm; `BluetoothAudioTracker.start` does nothing without the Bluetooth permission; Home's tail (listening history and both supplement browses) waits for the core feed and is staggered; the signed-in library reads one page of each feed at launch and the rest when its tab is shown; Liked Music's continuation walk is cut; lyrics wait for playback or the now-playing sheet; Explore stays on its tab; `Downloads.init` decodes on the startup-records thread |
| `video` | songs only: the music video is never wanted, the player host reports no video support and no video version is looked up |
| `canvas` | the animated cover is forced off and its cache is never opened |
| `ui` | Listen Together's route, page, sheets, settings row, player callback and top-bar actions removed; the party server editor goes with them; the Best Part switch and its two strings removed |
| `bestpart` | Best Part is off for good and fetches nothing |
| `nightly` | the build-time nightly source baked in, wired as Laya wires its own: `NIGHTLY_URL` / `NIGHTLY_TOKEN` / `NIGHTLY_UA` are BuildConfig fields read from the build environment (the workflow passes the three repo secrets as env, as `build-laya.yml` does), `SourceRegistry` seeds it as an `ADDON` row keyed by YouTube video id, and `AddonClient` sends its key and streams by `?id=` |
| `sources` | the playback walk: the user's addons (rank 0, draggable), then the nightly, then JioSaavn (rank 2), then YouTube (rank 3) — `SourceRegistry.active()` sorts stably on `SourceKind.rank` |
| `realtime` | the order is a preference, not a gate, as in Laya: `SourceResolver.resolve` starts the pinned source at once and hands the lossless search ranked above it to a `CompletableDeferred` (`late`), `bestAcross` hands its still-running searches to the same deferred, and `PlaybackService` gives it to `QualityUpgrade.settledForLess(inFlight = …)` so a better copy found later is swapped in mid-track with no restart |
| `jiosaavn` | a JioSaavn row's duration is formatted without the device locale, as Laya's is, so the matcher can read it; the search and details requests are pinned to Laya's |
| `ci` | `build-bitchord.yml`, triggered by `bitchord-v*` tags or manually |
| `recognition`, `aifilter` | nothing to remove — BitChord ships neither a music recognizer nor the AI blocklist |

## Notes

BitChord compiles C++ through `externalNativeBuild`, so the workflow installs the NDK and CMake.

Without a `keystore.properties` and keystore, upstream produces `app-release-unsigned.apk`, which
cannot be installed. The `gradle` rule points the release build at the debug signing config so the
artifact is installable.

Google Drive backup stays in the tree: its REST calls are plain OkHttp. What went is the Play
services authorization client it signed in with, so the screen reports itself unavailable.

## Requirements

Python 3. Building needs JDK 21, Android SDK 37, NDK and CMake 3.22.1.
