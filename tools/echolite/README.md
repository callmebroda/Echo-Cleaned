# echolite

A strip pipeline for [Echo Music](https://github.com/EchoMusicApp/Echo-Music). It clones upstream,
applies a set of removal rules, verifies the result, and leaves a tree ready to build.

The repository does not vendor the app. Each run starts from a fresh clone, so upstream changes are
picked up automatically.

## Commands

```bash
python3 echolite.py all              # fetch latest + strip + verify
python3 echolite.py all --ref v1.4.12   # pin a tag, branch or commit
python3 echolite.py strip --dest ./x    # strip an existing checkout in place
python3 echolite.py verify --dest ./x   # checks only, no edits
python3 echolite.py build --dest ./x    # gradle assembleRelease
```

The output tree defaults to `./echo-lite` and receives `ECHOLITE_REPORT.md`, listing what that run
changed.

## Rule groups

| Group | Effect |
|---|---|
| `gradle:app` | single flavour, `arm64-v8a` only, no Firebase/GMS/Cast/ONNX/CJK libs, PNG crunching, `ndkVersion` dropped |
| `package` | `applicationId` set, icon-switcher component names resolved from `packageName`, shortcuts updated |
| `flavours` | `foss` cast stubs promoted into `main`, then both flavour source sets deleted |
| `abi` | non-arm64 `jniLibs` deleted |
| `res:locale` | every `values-<locale>` except English deleted |
| `res:density` | `ldpi`/`mdpi`/`tvdpi` deleted, orphaned files relocated to `-hdpi` |
| `manifest` | location, microphone and multicast permissions dropped; components of removed features dropped |
| `nav` | bottom bar reduced to Home, Search and Library |
| `ai` | hub button, settings destination, settings rows, search index entries, `AiSettings.kt` |
| `together` | Listen Together reduced to a no-op stub; screens, routes, dialog, deep link, menu entries removed |
| `bestpart` | off by default |
| `play lag` | songs only: the video screen is never offered — no music video is searched for, no video stream is resolved and no second ExoPlayer is built; the animated cover is forced off and the composable that drew its clip builds nothing; launch waits on no thread |
| `recognition` | music recognition removed: package, screens, widget, Quick Settings tile, `:shazamkit`, history table, routes, deep link and the nav-bar entry point |
| `launch` | no network warm-up at launch: search-suggestion preload, DNS prefetch and the resolver's player-config warm-up removed |
| `onnx` | ONNX dependency, implementations, model assets and the model loader removed |
| `lyrics` | `kuromoji`/`tinypinyin` removed, romanisation becomes passthrough |
| `icons` | drawable and mipmap files with no reference anywhere deleted |
| `ci` | one `workflow_dispatch`-only workflow; upstream automation removed |
| `docs` | `README.md` replaced, upstream copy kept as `UPSTREAM-README.md` |
| `imports` | imports whose symbol no longer exists removed |
| `tidy` | whitespace normalised after block removal |

## Verification

`verify` runs 61 checks. The ones that matter most:

- no forbidden gradle token (firebase, onnx, kuromoji, cast)
- exactly one abi filter, `arm64-v8a`
- no non-English `values-*`, no `ldpi`/`mdpi` bucket
- no `ai.onnxruntime` import and no surviving ONNX implementation symbol
- Listen Together reduced to a single stub file, and **every member read off the manager exists on
  the stub**
- no navigation to a removed route
- no dangling imports
- every `R.drawable`/`@drawable` reference resolves to a real resource
- every Kotlin file still brace-balanced
- no video stream is resolved, no video player is built, and the animated cover is forced off
- launch waits on no startup thread

The last three exist because deleting a file or a block is otherwise invisible until the compiler
sees it: an unresolved import, a missing member and a pruned-but-still-referenced resource are all
hard build failures.

## When upstream moves

Every rule asserts its anchor and aborts with the file and pattern if it cannot find it, so a drift
never produces a silently half-stripped tree:

```
RuleError: anchor not found (AI hub): onAiHubClick = {
```

Fix that one pattern and re-run. Rules pointing at a file or directory upstream deleted are no-ops,
not errors.

## Requirements

Python 3, standard library only. Building needs JDK 21 and Android SDK 37.
