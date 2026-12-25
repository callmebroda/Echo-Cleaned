# yumalite

A strip pipeline for [YumaPlayer](https://github.com/MuwMx/YumaPlayer). Clones upstream, applies
the removal rules, verifies, leaves a tree ready to build.

## Commands

```bash
python3 yumalite.py all              # fetch latest + strip + verify
python3 yumalite.py all --ref v1.3.0
python3 yumalite.py strip --dest ./x
python3 yumalite.py verify --dest ./x
```

## Rules

| Group | Effect |
|---|---|
| `gradle` | three flavour dimensions collapse to one variant, `arm64-v8a` only, `applicationId` set |
| `flavours` | the `foss` cast files are promoted into `main`; `gms`, `foss` and `tv` source sets deleted |
| `abi` | non-arm64 `jniLibs` deleted |
| `res` | non-English `values-*` removed; `ldpi`/`mdpi`/`tvdpi` removed with orphan relocation |
| `images` | PNGs over 100 KB re-encoded as WebP |
| `fonts` | variable axes pinned except weight, glyphs subset to Latin |
| `ai/together` | the AI and Together settings screens, their routes and their UI entries removed |
| `delete` | the AI translation service deleted; its two call sites become no-ops |
| `recognition` | music recognition removed: package, screens, `:shazamkit`, Quick Settings tile, launcher shortcut, deep link, microphone permission |
| `play lag` | songs only: no music video is matched, resolved or drawn — the resolver answers nothing, no stream is resolved for a track, the video session builds no player and video mode never opens; the animated cover is forced off and its cache is never opened |
| `launch` | the launch path is checked to do no WebView or network work, to open no canvas cache and to wait on no thread |
| `ci` | `build-yuma.yml`, triggered by `yuma-v*` tags, a daily upstream check, or manually |

## Requirements

Python 3, `fonttools` and `pillow` for the font and image rules. Building needs JDK 21, Android
SDK 37, the NDK and CMake 3.22.1.
