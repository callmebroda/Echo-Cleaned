# Echo Cleaned

A build recipe for [Echo Music](https://github.com/EchoMusicApp/Echo-Music), stripped down to
music streaming and playback.

There's no copy of the app in this repo. Every build clones upstream fresh, takes out the parts I
don't want, checks that nothing dangles, and then compiles. So there's nothing to sync: whenever
upstream ships something new, the next build already has it.

I use this for one thing — playing music — so the target is a lean arm64 APK for one phone, and
nothing else. It's a personal build. If it's useful to you, take it, but you're on your own with it.

## Running a build

**Actions → Build APK → Run workflow.**

Two inputs, both optional:

- `upstream_ref` — a tag, branch or commit. Leave it blank for the latest `main`. Pin it if you
  want a reproducible build, or if upstream broke something and you'd rather wait.
- `build_type` — `assembleRelease` or `assembleDebug`.

You get two artifacts: the APK, and a report listing exactly what that run removed.

Pushing a commit never starts a build. That's deliberate — this repo changes rarely, upstream
changes constantly, and runner minutes aren't free.

## Building on your own machine

You need JDK 21 and Android SDK 37. Python 3 for the pipeline, no extra packages.

```bash
git clone https://github.com/callmebroda/Echo-Cleaned.git
cd Echo-Cleaned

# clone upstream, strip it, verify it — all in one go
python3 tools/echolite/echolite.py all --dest ../echo-work

cd ../echo-work
./gradlew :app:assembleRelease
```

The APK lands in `app/build/outputs/apk/release/`. With no `keystore.jks` present the release build
signs itself with the debug key, which is fine for sideloading and not fine for a store.

## What the pipeline takes out

**The AI corner.** The AI hub button, the settings page behind it, the search entries, the playlist
generators, the weather artwork, the Flow Neuroengine endpoints.

**The neural models.** `onnxruntime` was there for a beat tracker, a voice activity detector and a
stem separator — the biggest chunk of native code in the app, feeding only "best part" and the
auto-mix. Gone, along with the `.onnx` files. Auto-mix still works: upstream already had a
documented fallback to plain onset statistics, and that's the path it takes now.

**Listen Together.** The socket client, server list, chat protocol, room state machine, screen,
dialog, menu entries, top-bar button and `listen://` handler are all deleted. What's left is a stub
that keeps the shape the rest of the app compiles against and does nothing — no connection, no
polling, no coroutines, nothing in memory.

The type itself survives because about twenty-five files read it: every song, album and artist
menu, the lyrics view, the mix controls, the playback service. Deleting it drags the player and the
main activity down with it. The stub gets the same result without the rubble.

**Analytics and Google.** No Firebase, no Crashlytics, no Play Services, no Cast. The Cast stubs
upstream keeps in a separate flavour source set get folded into `main` so it still compiles.

**Translations and densities.** English only — fifty-eight `values-*` folders gone. Densities kept
from `hdpi` to `xxxhdpi`; `ldpi`, `mdpi` and `tvdpi` removed, with any file that existed only in a
removed bucket moved into `-hdpi` first. `hdpi` stays on purpose: 240 dpi is that bucket, and my
screen sits at the bottom of the range.

**Everything else that was dead.** Three of four CPU architectures (7.4 MB of prebuilt `.so`), a
hundred and one unreferenced icon files (1.5 MB), the Japanese dictionary used for lyric
romanisation (~15 MB), and the pinyin library.

## What it leaves alone

The content-module engine and its QuickJS runtime, hi-res and FLAC playback, audio export, the
Audio Lab and signal path view, the equalizer, USB audio, and the DSP chain. Those are what make it
a player rather than a browser for a playlist. ffmpeg stays because audio export needs it.

## About Dolby and Dirac

There is no Dolby or Dirac engine in this codebase and there never was. The only places those words
appear are two headings in the Axion equalizer — "Dolby Atmos" and "Dirac Audio" — with three
presets under each. They're plain parametric EQ curves, ten gain values apiece, and they already
work on every device because there's no capability check to pass. Nothing to unlock; they're in
there and they behave.

## When upstream moves something

Every rule asserts its anchor before touching anything. When upstream renames a function or moves a
block, the run stops and names the file and the pattern it couldn't find, instead of quietly
producing a half-stripped tree. You fix that one pattern in
[`tools/echolite/echolite.py`](tools/echolite/echolite.py) and run it again.

After stripping, `verify` runs thirty-six checks. The one that earns its keep confirms every
`R.drawable` reference still resolves to a real resource — that's what catches an over-eager icon
prune before it becomes a build failure.

## Licence

Upstream is GPL-3.0, so anything this produces is too. See [LICENSE](LICENSE).
