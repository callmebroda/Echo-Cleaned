# Stream Clean

Build recipes for lean, arm64 Android music players.

This repository holds no copy of any app. Every build clones upstream, applies a set of removal
rules, verifies the result, and compiles. Upstream changes are picked up automatically — there is
nothing to keep in sync by hand.

| Build | Upstream | Pipeline | Trigger | Package |
|---|---|---|---|---|
| Echo Cleaned | [Echo Music](https://github.com/EchoMusicApp/Echo-Music) | `tools/echolite` | `v*` tags | `com.broda.echo` |
| Laya Cleaned | [Laya](https://github.com/impin2rex/Laya) | `tools/layalite` | `laya-v*` tags | `com.broda.laya` |

Each has its own workflow and its own tag prefix, so one never starts the other. Both also run
manually from the Actions tab.

## How a build works

```
upstream clone  →  strip  →  verify  →  gradle assembleRelease  →  APK
```

1. The pipeline clones upstream at the requested ref.
2. Each rule edits the tree. Every rule asserts its anchor first, so a moved function aborts the
   run with the file and pattern instead of producing a half-stripped tree.
3. `verify` runs its checks over the result.
4. Gradle builds the APK, arm64-v8a only.

Both builds are release variants — R8 shrinking on, not debuggable. They are signed with a debug
key generated per run, which makes the artifact installable but means each build carries a
different signature; re-sign before installing an update over an earlier build.

---

## Echo Cleaned

A stripped build of Echo Music, scoped to music streaming and playback. Currently 28 MB.

**Removed:** the AI hub, AI settings and playlist generation · ONNX runtime, beat/VAD models, stem
separation and "best part" · Listen Together (client, protocol, screens, dialog, deep link — now a
no-op stub) · Firebase, Crashlytics, Play Services, Cast · 58 non-English locales · three of four
ABIs · unreferenced icons · Japanese and Chinese lyric dictionaries · store-listing art.

**Kept:** the content-module engine with QuickJS, hi-res and FLAC playback, audio export, Audio Lab,
signal path, equalizer, USB audio and the DSP chain.

Cronet remains the media data source; it is Google's networking stack, not analytics.

## Laya Cleaned

A stripped build of Laya, scoped to phone playback. Currently 28 MB, against 61 MB for upstream's
arm64 build.

**Removed:** the TV, Wear OS and desktop modules from the build · the `dev`/`prod` flavour dimension ·
two of three ABIs · non-English resources and the ldpi/mdpi buckets · 31 MB of font data, subset to
Latin · store-listing art.

**Changed:** the Dolby Atmos switch is available on every device rather than only where the codec
list reports an E-AC-3 decoder, and defaults to off — so a FLAC copy is served until it is turned on.

**Untouched:** Tidal, Qobuz and the addon path are byte-identical to upstream. Automix and karaoke
are as upstream.

---

## Running a build

Actions → pick a workflow → Run workflow. Both accept an optional `upstream_ref` (tag, branch or
commit; blank builds the latest `main`). Artifacts: the APK, plus a report of what that run removed.

Pushing a commit never starts a build.

## Building locally

JDK 21, Android SDK 37, Python 3 with `fonttools` and `pillow`. Laya additionally needs the NDK and
CMake 3.22.1.

```bash
git clone https://github.com/callmebroda/Stream-Clean.git
cd Stream-Clean

# Echo
python3 tools/echolite/echolite.py all --dest ../echo-work
cd ../echo-work && ./gradlew :app:assembleRelease

# Laya
python3 tools/layalite/layalite.py all --dest ../laya-work
cd ../laya-work && ./gradlew :app:assembleRelease
```

## Changing a rule

Rules live in the pipeline for each build and are ordered. When upstream moves something, the run
stops at the first rule whose anchor no longer matches:

```
RuleError: anchor not found (AI hub): onAiHubClick = {
```

Update that pattern and run again. `verify --dest <tree>` checks an existing tree without
rebuilding it.

## Licence

Both upstreams are GPL-3.0, so anything these produce is too. See [LICENSE](LICENSE).
