# Echo Cleaned

I use this app for one thing: playing music. Upstream [Echo Music](https://github.com/EchoMusicApp/Echo-Music)
is genuinely good, but it carries a lot of weight I never touch — AI playlist makers, shared
listening rooms, neural beat detection, crash reporting, forty-odd translations, four CPU
architectures. This is the same player with all of that taken out, tuned for one phone.

It's a personal build. If it's useful to you, take it, but you're on your own with it.

Generated from upstream commit `{{UPSTREAM_SHA}}`.

## What I took out, and why

**The AI corner.** The AI hub button, the AI settings page behind it, the search entries, the
playlist generators, the weather-driven artwork, the Flow Neuroengine endpoints. None of it is
about playing a file.

**The neural models.** `onnxruntime` was in there for three things: a beat tracker, a voice
activity detector and a stem separator. Together they're the biggest single chunk of native code
in the app, and they only ever fed "best part" and the auto-mix. Both are gone, along with the
`.onnx` files. Auto-mix doesn't break — upstream already had a documented fallback to plain onset
statistics, and that's what it uses now.

**Listen Together.** This one I wanted gone completely. The socket client, the server list, the
chat protocol, the room state machine, the screen, the dialog, the menu entries, the top-bar
button, the `listen://` link handler. What's left is a stub that keeps the shape the rest of the
app compiles against and does nothing: no connection, no polling, no coroutines, nothing held in
memory. Every screen behaves as if you're not in a room, which you never are.

I didn't delete the type outright because about twenty-five files read it — every song, album and
artist menu, the lyrics view, the mix controls, the playback service. Deleting it drags the player
and the main activity down with it. The stub gets the same result without the rubble.

**Analytics and Google.** No Firebase, no Crashlytics, no Play Services, no Cast. This is a FOSS
build; the Cast stubs that upstream keeps in a separate flavour source set are folded into `main`
so it still compiles.

**Translations.** English only. Fifty-eight `values-*` folders gone.

**Densities.** Kept `hdpi` through `xxxhdpi`. `ldpi`, `mdpi` and `tvdpi` deleted, and anything that
only existed in a removed bucket was moved into `-hdpi` first so nothing went missing. I kept
`hdpi` deliberately — 240 dpi is the `hdpi` bucket, and my screen sits right at the bottom of that
range.

**Other architectures.** `arm64-v8a` only. The prebuilt `.so` files ship for four ABIs; three of
them are now deleted, which is 7.4 MB.

**Dead weight.** A hundred and one icon files nothing referenced, the Japanese dictionary that
only existed for lyric romanisation, and the Chinese pinyin library. About 1.5 MB of icons and
15 MB of dictionary.

## What I left alone

The content-module (extension) engine and its QuickJS runtime, hi-res and FLAC playback, audio
export, the Audio Lab and signal path view, the equalizer, USB audio, and the whole DSP chain.
Those are the parts that make it a player rather than a browser for a playlist.

ffmpeg stays because audio export needs it.

## About Dolby and Dirac

There's no Dolby or Dirac engine in this codebase, and there never was. The only places those
words appear are two headings in the Axion equalizer — "Dolby Atmos" and "Dirac Audio" — each
with three presets under it. They're plain parametric EQ curves, ten gain values each. They
already work on every device, because there's no capability check to pass. So there's nothing to
unlock; they're in there and they behave.

If you're seeing an actual Dolby toggle somewhere in the running app, I'd like to know where,
because I couldn't find one.

## Building it

A push never starts a build. Go to **Actions → Build APK → Run workflow**, pick
`assembleRelease` or `assembleDebug`, and download the artifact when it finishes.

Locally you need JDK 21 and Android SDK 37:

```bash
./gradlew :app:assembleRelease
```

Without a `keystore.jks` the release build signs itself with the debug key. Fine for sideloading,
not for a store.

## Keeping up with upstream

The tree is generated, not hand-edited. Everything above is a rule in
[`tools/echolite/echolite.py`](tools/echolite/), which clones upstream fresh and re-applies the
whole set:

```bash
python3 tools/echolite/echolite.py all --dest ../echo-cleaned
```

Each rule asserts its anchor before touching anything. When upstream moves something, the run
stops and tells you which file and which pattern broke, rather than quietly producing a
half-stripped tree. Then you fix that one pattern and run it again.

`verify` runs thirty-five checks afterwards, including one that confirms every `R.drawable`
reference still resolves — that's the one that catches an over-eager icon prune.

## Licence

Upstream is GPL-3.0, so this is too. See [LICENSE](LICENSE).
