# Echo Lite - strip report

- upstream commit: `f29b2dd`
- generated: 2026-12-23 10:25:48
- rules applied: 48

## What was removed

- **gradle:app** - single flavour, arm64-v8a only, no firebase/gms/cast/onnx/ja-zh libs
- **gradle:lyrics** - dropped kuromoji + tinypinyin
- **gradle:root** - removed google-services + crashlytics classpath
- **firebase** - deleted app/google-services.json
- **gradle:properties** - removed AI service endpoint keys
- **flavours** - promoted 3 FOSS cast stub(s) into main (0 already there)
- **flavours** - deleted app/src/gms source set
- **flavours** - deleted app/src/foss source set
- **flavours** - dropped the Cast options-provider meta-data
- **abi** - deleted 9 non-arm64 jniLibs dirs
- **res:locale** - removed 58 non-English resource dirs
- **res:density** - removed 3 ldpi/mdpi/tvdpi dirs, relocated 0 orphan files into -hdpi
- **manifest** - dropped 5 permissions, 4 components: .listentogether.ListenTogetherActionReceiver, .recognition.RecognitionForegroundService, .recognition.RecognitionLaunchActivity, com.google.android.gms.cast.framework.ReconnectionService
- **nav** - bottom bar = Home / Search / Library (podcast + together removed)
- **ai** - AI hub button disabled in 2 nav bar(s)
- **ai** - removed 32 AI entries from settings search index
- **ai** - deleted AiSettings.kt
- **ai** - AI settings screen + 5 entry points removed
- **bestpart** - off by default in Player.kt
- **bestpart** - off by default in PlayerSettings.kt
- **settings** - removed 2 feature rows (listen together, wrapped)
- **together** - package reduced to a no-op stub (sockets/servers/protocol deleted)
- **together** - deleted ListenTogetherScreen.kt
- **together** - deleted CommentTogether.kt
- **together** - deleted ListenTogetherSettings.kt
- **together** - listen-together routes unregistered
- **together** - player menu entries and room dialog removed
- **together** - top-bar button and listen:// deep link removed
- **together** - account-settings row no longer navigates to a dead route
- **onnx** - deleted StemSeparator.kt
- **onnx** - deleted BeatTracker.kt
- **onnx** - deleted BeatTrackerTest.kt
- **onnx** - deleted MixBench.kt
- **onnx** - deleted BlendBench.kt
- **onnx** - deleted SileroVocalDetectorTest.kt
- **onnx** - deleted BeatThisTrackerTest.kt
- **onnx** - stripped class BeatThisTracker from BeatThisTracker.kt
- **onnx** - stripped class SileroVocalDetector from VocalDetector.kt
- **onnx** - MusicService model loader stubbed (automix falls back to onset stats)
- **onnx** - deleted model assets assets/beatthis
- **onnx** - deleted model assets assets/silero
- **onnx** - deleted model asset beat_this_final0_q8.onnx
- **onnx** - deleted model asset vocals_umxhq_int8.onnx
- **lyrics** - romanizeJapanese/Chinese are passthrough (no CJK dictionaries)
- **icons** - deleted 102 unreferenced icon file(s), 1501 KB
- **ci** - build.yml installed (workflow_dispatch only); removed 7 upstream workflow(s): android-build.yml, contributors.yml, discord-release.yml, issue-responder.yml, labeler.yml, stale-issues.yml, template-check.yml
- **docs** - README.md rewritten for this build (upstream kept as UPSTREAM-README.md)
- **tidy** - normalised whitespace in 11 file(s)

## Build

```bash
./gradlew :app:assembleRelease
```

Output: `app/build/outputs/apk/release/app-release.apk` (arm64-v8a).

_pipeline runtime: 9.1s_
