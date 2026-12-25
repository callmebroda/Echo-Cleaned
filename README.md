# Stream Clean

Build recipes for three Android music players, each stripped down to what I actually use.

Nothing from any of the apps lives in this repository. A build clones upstream, applies the removal
rules, checks the result, and compiles. When upstream changes, the next build picks it up — there
is nothing to sync by hand.

| Build | Upstream | Pipeline | Tag | Package |
|---|---|---|---|---|
| Echo Cleaned | [Echo Music](https://github.com/EchoMusicApp/Echo-Music) | `tools/echolite` | `echo-v*` | `com.broda.echo` |
| Laya Cleaned | [Laya](https://github.com/impin2rex/Laya) | `tools/layalite` | `laya-v*` | `com.broda.laya` |
| Yuma Cleaned | [YumaPlayer](https://github.com/MuwMx/YumaPlayer) | `tools/yumalite` | `yuma-v*` | `com.broda.yuma` |

Each has its own workflow and its own tag prefix. One never starts another, and none of them run
on a plain commit.

## How a build works

```
clone upstream  →  strip  →  verify  →  assembleRelease  →  APK
```

The pipeline clones upstream at the ref you ask for, applies the rules, runs its checks, and hands
the tree to Gradle. Rules are anchored: if upstream moves a function, the run stops and names the
file and the pattern rather than producing a half-stripped tree.

All three outputs are release builds — R8 shrinking on, not debuggable — for arm64 only. They are signed
with a debug key generated fresh on each run, so every build carries a different signature. Re-sign
before installing one over another.

## Echo Cleaned

Echo Music, cut back to streaming and playback.

**Removed:** the AI hub, its settings screen and playlist generation · the ONNX runtime and the
beat, voice and stem models · "best part" · Listen Together, left as a stub that does nothing ·
Firebase, Crashlytics, Play Services and Cast · non-English locales · extra CPU architectures ·
icons nothing references · the Japanese and Chinese lyric dictionaries.

**Kept:** the content-module engine, hi-res and FLAC playback, audio export, Audio Lab, the signal
path view, the equalizer, USB audio and the DSP chain.

## Laya Cleaned

Laya, built for the phone alone.

**Removed:** the TV, Wear OS and desktop modules · the dev/prod flavour split · extra CPU
architectures · non-English resources and the low-density buckets · most of the bundled font data,
subset to Latin · Google Play Services, and with it Cast and the watch bridge (the APK carried
`firebase-encoders*.properties` and `play-services*.properties` for them) · music recognition.

**Changed:** the Dolby Atmos switch is available on any device instead of only where the codec list
reports an E-AC-3 decoder, and starts off.

**Songs only, no lag:** the music video never loads — the video engine is inert, the player reports no
video support and the video choice is forced to audio-only, so no video stream is fetched and no second
player is built for a track's picture. The animated cover (a looping video clip looked up per track)
is forced off and its cache is never opened. Read-ahead still fetches the next track's opening
megabyte, but no longer downloads the whole file behind it. At launch the first frame no longer waits
on the startup thread, which opens the keystore-backed stores, the source registry and the lossless
sessions off the main thread.

**Left alone:** Tidal, Qobuz, the addon sources, automix and karaoke.

## Yuma Cleaned

YumaPlayer, built for the phone alone.

**Removed:** the gms and tv source sets · the distribution, device and ABI flavour dimensions ·
non-English resources and the low-density buckets · unreferenced icons · most of the bundled font
data, subset to Latin · the AI settings screen, its routes and its rows · the AI translation
service · the Together settings screen, its routes and its rows.

**Changed:** the app installs as `com.broda.yuma` and reports itself as the foss, mobile, arm64
variant — the fields its code reads for those values are still set.

**Left alone:** the Together playback code, the AI-content filter, Spotify, Last.fm, ListenBrainz,
Discord presence and the addon sources.

---

## Running a build

Actions → choose a workflow → Run workflow. All three take an optional `upstream_ref`: a tag, branch
or commit. Leave it empty for the latest `main`.

Two artifacts come out: the APK, and a report of what that run removed. A successful build is also
published to Releases, named after the upstream version — `echo-v1.4.12`, `laya-v1.10.1`,
`yuma-v1.3.0`. Rebuilding the same version replaces the asset rather than adding a second one.

Each workflow also runs on a daily schedule. It looks for a new upstream release, and builds that
tag only if no release for it exists yet.

## Building locally

JDK 21, Android SDK 37, and Python 3 with `fonttools` and `pillow`. Laya also needs the NDK and
CMake 3.22.1.

```bash
git clone https://github.com/callmebroda/Stream-Clean.git
cd Stream-Clean

python3 tools/echolite/echolite.py all --dest ../echo-work
cd ../echo-work && ./gradlew :app:assembleRelease

python3 tools/layalite/layalite.py all --dest ../laya-work
cd ../laya-work && ./gradlew :app:assembleRelease

python3 tools/yumalite/yumalite.py all --dest ../yuma-work
cd ../yuma-work && ./gradlew :app:assembleRelease
```

## Changing a rule

Rules live in the pipeline for each build and run in order. When upstream moves something the run
stops at the first anchor that no longer matches:

```
RuleError: anchor not found (AI hub): onAiHubClick = {
```

Fix that pattern and run it again. `verify --dest <tree>` checks an existing tree without
rebuilding.

## Licence

All three upstreams are GPL-3.0, so these builds are too. See [LICENSE](LICENSE).
