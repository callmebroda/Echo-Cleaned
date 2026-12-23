# Stripped music builds

Build recipes for lean, arm64 Android music players. This repository holds no copy of any app:
every build clones upstream, applies a set of removal rules, verifies the result, and compiles.
Upstream changes are picked up automatically — there is nothing to keep in sync by hand.

| Build | Upstream | Pipeline | Trigger |
|---|---|---|---|
| Echo Cleaned | [Echo Music](https://github.com/EchoMusicApp/Echo-Music) | `tools/echolite` | `v*` tags |
| Laya Cleaned | [Laya](https://github.com/impin2rex/Laya) | `tools/layalite` | `laya-v*` tags |

Each has its own workflow and its own tag prefix, so one never starts the other. Both are manual
too, from the Actions tab.

## Echo Cleaned — how a build works

```
upstream clone  →  strip  →  verify  →  gradle assembleRelease  →  APK
```

1. `tools/echolite/echolite.py` clones `EchoMusicApp/Echo-Music` at the requested ref.
2. Each rule edits the tree. Every rule asserts its anchor first, so a moved function aborts the
   run with the file and pattern instead of producing a half-stripped tree.
3. `verify` runs 40 checks over the result.
4. Gradle builds the APK.

## What it changes

**Package.** Installs as `com.broda.echo`. The Kotlin namespace stays `echo.music.iad1tya`; the
icon switcher and app shortcuts resolve component names from the real package at runtime.

**AI.** The AI hub button, the AI settings screen and its route, the search index entries, the
quick-settings entry, the playlist generators, the weather artwork, and the Flow Neuroengine
endpoints.

**Neural audio models.** `onnxruntime-android`, the beat tracker, the voice activity detector, the
stem separator, and the `.onnx` model files. Auto-mix keeps working through its existing
onset-statistics path. "Best part" is off by default and its backend is gone.

**Listen Together.** The socket client, server list, chat protocol, message codec, broadcast
receiver and room state machine are deleted. `ListenTogetherManager` is a no-op stub that keeps the
API the rest of the app compiles against: no connection, no polling, no coroutines, no state.
Screens, routes, menu entries, the room dialog, the top-bar button, the deep link and the settings
rows are removed.

**Analytics and Google.** Firebase, Crashlytics, Google Play Services and Cast. `google-services.json`
is deleted, and the Cast stubs that upstream keeps in a separate flavour source set are promoted
into `main`.

**Build dimensions.** `arm64-v8a` only. The abi and variant product flavours are removed and
`CAST_AVAILABLE` is pinned to `false`.

**Resources.** English only — 58 non-English `values-*` directories removed. Densities kept from
`hdpi` to `xxxhdpi`; `ldpi`, `mdpi` and `tvdpi` removed, with orphaned files relocated into `-hdpi`.

**Dead weight.** Non-arm64 `jniLibs` (7.4 MB of prebuilt `.so`), unreferenced icon files (1.5 MB),
the `kuromoji-ipadic` Japanese dictionary and `tinypinyin`. `romanizeJapanese` and `romanizeChinese`
become passthrough.

**CI.** One workflow, `workflow_dispatch` only. Upstream's push, issue, label and release automation
is removed, so a commit never starts a build.

## What it keeps

The content-module engine and its QuickJS runtime, hi-res and FLAC playback, audio export, the
Audio Lab and signal path view, the equalizer, USB audio, and the DSP chain. `ffmpeg-kit-audio`
stays because audio export depends on it.

## Running a build

**Actions → Build APK → Run workflow.**

| Input | Meaning |
|---|---|
| `upstream_ref` | Tag, branch or commit. Blank builds the latest `main`. |
| `build_type` | `assembleRelease` or `assembleDebug`. |

Artifacts: `echo-cleaned-arm64` (the APK) and `strip-report` (what that run removed).

## Building locally

JDK 21, Android SDK 37, Python 3 with no extra packages.

```bash
git clone https://github.com/callmebroda/Echo-Cleaned.git
cd Echo-Cleaned

python3 tools/echolite/echolite.py all --dest ../echo-work
cd ../echo-work
./gradlew :app:assembleRelease
```

The APK lands in `app/build/outputs/apk/release/`. With no `keystore.jks` present, the release build
signs with the debug key.

## Changing a rule

Rules live in `tools/echolite/echolite.py` and are ordered. When upstream moves something, the run
stops at the first rule whose anchor no longer matches:

```
RuleError: anchor not found (AI hub): onAiHubClick = {
```

Update that pattern and run again. `python3 tools/echolite/echolite.py verify --dest <tree>` checks
an existing tree without rebuilding it.

## Licence

Upstream is GPL-3.0. Anything this produces is too. See [LICENSE](LICENSE).
