# echolite

A realtime strip pipeline for [Echo Music](https://github.com/EchoMusicApp/Echo-Music).

You don't fork the repo. Every run pulls upstream, applies the removals, and
leaves you a tree to build. When upstream moves, you re-run it.

```bash
python3 echolite.py all              # fetch latest + strip + verify
python3 echolite.py all --ref v1.4.12   # pin a tag/branch
python3 echolite.py strip --dest ./x    # strip an existing checkout in place
python3 echolite.py verify --dest ./x   # static checks only
python3 echolite.py build  --dest ./x   # gradle assembleRelease (needs SDK)
```

Output tree defaults to `./echo-lite`, with `ECHOLITE_REPORT.md` listing
everything that run removed.

---

## What it removes

### Build config
| Rule | Effect |
|---|---|
| single flavour | `variant` (foss/gms) and `abi` (universal/arm64/armeabi/x86/x86_64) dimensions deleted — one APK, no matrix |
| 64-bit only | `ndk { abiFilters += listOf("arm64-v8a") }` in `defaultConfig` |
| no Firebase | google-services + crashlytics plugins, `google-services.json`, gms analytics/crashlytics |
| no Cast | mediarouter, cast-framework, `CAST_AVAILABLE` forced to `false` (the constant is kept — code reads it) |
| png crunching | `isCrunchPngs = true` |
| flavour source sets | `app/src/foss` cast stubs promoted into `main` (main is typed against `CastButton` / `CastConnectionHandler`, which only `foss` defined), then `gms` + `foss` deleted |

### Resources
- **English only** — every `values-<locale>` except `en*` is deleted (58 dirs at v1.4.12).
  `values-night`, `values-v31`, `values-en-rCA` etc. are kept.
- **Densities** — `ldpi`, `mdpi`, `tvdpi` buckets deleted. `hdpi` (240dpi),
  `xhdpi` (320), `xxhdpi` (480), `xxxhdpi` (640) kept. Any drawable/mipmap that
  existed *only* in a removed bucket is moved into `-hdpi` first, so nothing
  goes missing.

> You asked for xhdpi..xxxhdpi. 240 dpi **is** the `hdpi` bucket, so `hdpi` is
> kept — dropping it would make 240 dpi devices upscale from xhdpi.

### Manifest
Permissions dropped: `ACCESS_COARSE_LOCATION`, `ACCESS_FINE_LOCATION`,
`RECORD_AUDIO`, `FOREGROUND_SERVICE_MICROPHONE`, `CHANGE_WIFI_MULTICAST_STATE`,
plus the microphone `<uses-feature>`.

Components dropped: recognition service/activity, Listen Together receiver,
Cast reconnection service, anything under `.ai.` / `discord`.

### AI
- AI hub button in both nav bars → `onAiHubClick = null`
- AI settings destination (`settings/ai`) unregistered
- AI row in the settings list, quick-settings dialog, and 32 entries in the
  settings search index removed
- `AiSettings.kt` deleted
- `FLOW_NEURO_*` endpoint keys removed from `gradle.properties`

### ONNX / "best part"
`onnxruntime-android` is a ~20 MB native dependency that existed only for the
beat/VAD neural models and stem separation.

- dependency removed
- `StemSeparator.kt` (dead code — no non-test caller), `smart/BeatTracker.kt`,
  and their tests/benches deleted
- `BeatThisTracker` and `SileroVocalDetector` classes deleted; the `BeatTracker`
  and `VocalDetector` **interfaces** stay (the rest of the playback module is
  typed against them)
- `MusicService.ensureBeatModelsLoaded()` returns `null` — automix already had a
  documented fallback to onset statistics, so this is the path it takes now
- `beat_this_final0_q8.onnx`, `vocals_umxhq_int8.onnx`, `assets/beatthis/`,
  `assets/silero/` deleted
- "best part" pill off by default (`ShowBestPartKey = false`)

### Lyrics
- `kuromoji-ipadic` (~15 MB Japanese dictionary) and `tinypinyin` removed
- `romanizeJapanese` / `romanizeChinese` become passthrough (English-only build)

---

## What it does NOT remove, and why

These are wired into `MusicService`, `MainActivity` or `Player.kt` and cannot be
excised without compiling. Removing them blind produces a tree that looks
stripped and doesn't build.

| Feature | State |
|---|---|
| Listen Together | bottom-bar tab gone, settings row gone; still reachable from song/player menus (`ui/menu/*Menu.kt`, `ui/player/MiniPlayer.kt`) |
| Podcast | tab gone; `podcasts` route still registered |
| Music recognition | manifest component + RECORD_AUDIO gone; widget/tile services still declared |
| Listening stats / Wrapped | Wrapped row removed; screens remain |
| Echo Connect (`lansync`) | present |
| Cloud / Jellyfin / Navidrome, Spotify account | present |
| Equalizer (Axion) | present — Audio Lab and signal path are untouched |
| ffmpeg-kit-audio | kept: it powers audio export, which is a real feature |
| quickjs | kept: it powers the content-module engine |

Everything left in that table is unreachable-or-reachable-but-present in the
*source*. R8 full-mode shrinking will drop a good part of it from the APK, but
that is not the same as deleting it. If you want them truly gone, the path is:
run the pipeline, build, and let the compiler tell you the exact call sites.

## Dolby / Dirac

There is no Dolby or Dirac audio capability in this repo to unlock. Searching
`dolby|dirac` across all sources returns only:
- `eq_label_dolby` / `eq_label_dirac` — two preset **groups** in the Axion EQ
  screen (`ui/screens/equalizer/axion/AxionEqScreen.kt:281-297`)
- `SpineModule.isDolbyAtmos` — a tag on content modules, unrelated to playback

So there is no device-support gate to bypass. Nothing was changed for this.

---

## When upstream drifts

Every rule asserts its anchor. If a rule can't find one it aborts with the file
and the pattern, and nothing after it runs:

```
RuleError: anchor not found (AI hub): onAiHubClick = {
```

Fix = look at the new code, update that one pattern in `echolite.py`, re-run.
The fragile anchors, in order of likelihood to break:

1. `Screens.MainScreens = listOf(...)` — `ui/screens/Screens.kt`
2. `onAiHubClick = {` — `MainActivity.kt`
3. `ensureBeatModelsLoaded(): Job? =` / `releaseBeatModels(` — `MusicService.kt`
4. `if (matches(aiLyricsText, aiLyricsDesc))` — `SettingsScreen.kt`
5. `flavorDimensions += ... productFlavors {` — `app/build.gradle.kts`

Rules that reference a file or dir that upstream deleted are no-ops, not errors.

## Verifying

`echolite.py verify` runs 26 checks, including:

- no forbidden gradle token (firebase, onnx, kuromoji, cast, …)
- exactly one abi filter, `arm64-v8a`
- no non-English `values-*`, no ldpi/mdpi bucket
- no `ai.onnxruntime` import, no surviving `BeatThisTracker` / `SileroVocalDetector` / `StemSeparator` symbol
- no `settings/ai` route
- manifest has no location/record-audio permission
- no `.onnx` file anywhere
- **every Kotlin file still brace-balanced** (catches a mis-anchored block deletion)

## Building

Needs JDK 21, Android SDK 37, NDK 28.2.13676358.

```bash
./gradlew :app:assembleRelease
```

APK lands in `app/build/outputs/apk/release/`. It is arm64-v8a only, English
only, hdpi..xxxhdpi.

---

## v2 additions

| Rule | Effect |
|---|---|
| foreign ABIs | `armeabi-v7a`, `x86`, `x86_64` `jniLibs` deleted (7.4 MB of committed `.so`) |
| Listen Together | client/servers/protocol/codec/receiver deleted; `ListenTogetherManager` replaced by a no-op stub; screens, routes, menu entries, room dialog, top-bar button, `listen://` deep link and the account-settings row removed |
| unreferenced icons | 101 drawable/mipmap files (1.5 MB) with no `R.drawable`/`@drawable`/string reference deleted; `ic_launcher*` and `ic_stat*` never touched |
| CI | `.github/workflows/build.yml` is `workflow_dispatch` only; the upstream push-triggered `android-build.yml` is deleted |
| NDK | `ndkVersion` dropped — nothing uses `externalNativeBuild`; the `.so` files are prebuilt |
| tidy | whitespace normalisation so block removals leave no debris |

### Listen Together is a stub, not a deletion

`LocalListenTogetherManager` is read from ~25 files (menus, lyrics, mix controls, MusicService).
Deleting the type would cascade into all of them. The stub keeps the *shape* those files compile
against while removing everything that costs anything at runtime: no socket, no server polling, no
coroutines, no persisted room state. `isGuestPlaybackRestricted` is a constant `false`, `roomState`
is always `null`. Call sites behave as "not in a room".
