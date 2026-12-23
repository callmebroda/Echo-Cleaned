# Echo Cleaned

A stripped build of [Echo Music](https://github.com/EchoMusicApp/Echo-Music), scoped to music
streaming and playback.

Generated from upstream `{{UPSTREAM_SHA}}` by `tools/echolite`. The tree is produced by a pipeline,
not edited by hand — see that directory for the rules and for how to regenerate it.

## Build

```bash
./gradlew :app:assembleRelease
```

Requires JDK 21 and Android SDK 37. Output: `app/build/outputs/apk/release/`, arm64-v8a only.

## What this build contains

**Package.** `com.broda.echo`.

**Removed**

- AI hub, AI settings, AI playlist generation, weather artwork, Flow Neuroengine endpoints
- ONNX runtime, beat/VAD models, stem separation, "best part"
- Listen Together: client, protocol, screens, dialog, menu entries, deep link
- Firebase, Crashlytics, Google Play Services, Cast
- 58 non-English locales, `ldpi`/`mdpi`/`tvdpi` densities, non-arm64 native libraries
- `kuromoji` and `tinypinyin` lyric romanisation

**Kept**

- Content-module engine with QuickJS
- Hi-res and FLAC playback
- Audio export (ffmpeg), Audio Lab, signal path, equalizer, USB audio, DSP chain

## Licence

GPL-3.0. See [LICENSE](LICENSE).
