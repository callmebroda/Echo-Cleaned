# layalite

A strip pipeline for [Laya](https://github.com/impin2rex/Laya). Clones upstream, applies the
removal rules, verifies, leaves a tree ready to build.

## Commands

```bash
python3 layalite.py all              # fetch latest + strip + verify
python3 layalite.py all --ref v1.10.1
python3 layalite.py strip --dest ./x
python3 layalite.py verify --dest ./x
```

## Rules

| Group | Effect |
|---|---|
| `modules` | `:tv`, `:wearos`, `:desktopApp`, `:desktopUi` dropped from the build — phone APK only |
| `gradle` | single variant, `arm64-v8a` only, `applicationId` set, release signed with the debug key |
| `glass` | liquid glass is off for good, the way the animated cover is: `AppSettings.liquidGlass` defaults to false, the stored value is ignored when the preferences load, and `setLiquidGlass` cannot turn it on. The key, the settings row, its strings and the composables stay, so the settings screen still opens and the row shows as unavailable |
| `reads` | the two files `LayaApplication.onCreate` opened on the main thread at every launch, for data nothing at launch reads, are opened on first use instead: `YouTubeOriginals.init` (a SharedPreferences file parsed and copied entry by entry, up to 2,000 of them, on a `startup-records` thread that `onCreate` joined) and `LyricsPicks.install` (a text file read and split into a map, up to 2,000 lines). The remembered uploads are read when a source row is matched to one, the picks when a track's lyrics are looked up |
| `abi` | non-arm64 `jniLibs` deleted |
| `res` | non-English `values-*` removed, in `res` and in the Compose resources; `ldpi`/`mdpi`/`tvdpi` removed with orphan relocation |
| `recognition` | music recognition removed: Shazam package, screen, tile, launcher shortcut, routes, manifest components |
| `gms` | Google Play Services removed: the Cast and wearable dependencies, the cast package, the Cast dialog, the wear package, the Wear OS settings page, the Cast options provider and watch command service in the manifest, and every call site in the player, service and UI |
| `ui` | Listen Together and Best Part routes, settings rows and player entries removed, and the two `show_best_part` strings only that row used dropped with them |
| `aifilter`/`models`/`karaoke`/`together`/`bestpart` | the feature objects are inert: no network, no model downloads, no party sockets, no most-replayed fetch |
| `launch` | no network or model work at launch, and the first frame no longer waits on the startup thread (it opens the keystore-backed stores, the source registry and the lossless sessions) |
| `video` | songs only: the music video is never resolved, drawn or offered — the video engine wants no picture, resolves no stream and claims no surface; the player host reports no video support; the video choice is forced to audio-only; no video version is looked up; the unit test that asserted the old behaviour is deleted. The audio-version swap (a video row playing its official audio release) is left alone |
| `canvas` | the animated cover (a looping video clip fetched per track) is forced off and its cache is never opened |
| `alloc` | the cold-start allocation storm: Home's tail (second page, listening history, both supplement browse pages) waits for the core feed and runs staggered, so one Innertube response tree is parsed at a time instead of five at once; Explore waits for its tab, so its category list and the per-category artwork browses no longer fire at launch beside Home; the signed-in library reads one page of each of its six feeds at launch and the rest of each feed when the Library tab is shown, instead of paging every feed to exhaustion at cold start; the lyrics lookup waits for playback or the now-playing sheet instead of racing every provider at launch for the track a restored queue puts in the player; the remembered YouTube originals (`YouTubeOriginals.init`, which opens a SharedPreferences file and copies up to 2000 entries into a map) open on that same `startup-records` thread instead of the main one; the models folder wipe runs on the `startup-init` thread; the Bluetooth A2DP tracker does not bind without the permission it needs, so the SecurityException and its binder round trip at launch are gone |
| `downloads` | the offline-downloads feature is removed: the download manager sheet and top-bar button, the song menu's download row, the release menu's download rows and header button, the download settings group (quality, Wi-Fi only, export), the Library's Downloads folder and On-device shelf, the per-row and selection download buttons, the Android Auto Downloads folder, and `DownloadService` (manifest and file); `Downloads.init` and its three JSON blobs are gone, so the record stays empty and no download storage is touched, and `Downloads.enqueue` is a no-op |
| `deferrals` | the remaining launch work waits for its surface: the account (`onAccountShown` from Settings, Account & scrobbling or the account switcher) and the account's playlists (the Library tab and the playlist picker already ask), the artist-signature health check (`ensureServer` on the first artist header), the redundant `Innertube.ensureSessionScope()` launch call, and InnerTubeX's `warm()` — the unnamed worker that had no BitChord equivalent — which now runs on demand |
| `refresh` | no automatic catalog refresh at launch for a returning listener: a fresh start still loads Home (it would otherwise be empty), a signed-in launch leaves Home for a user action (tab switch, pull to refresh, refresh button), the play observer no longer marks Home stale during the launch composition, and Spotify's Home rows wait for the pull gesture |
| `cache` | the audio cache limit goes down to 256 MB (default stays 512 MB): `MIN_CACHE_LIMIT_BYTES` is the floor in `clampCacheLimit` and the settings slider, and `AudioCache`'s evictor follows the setting and evicts down to it at once |
| `images` | PNGs over 100 KB re-encoded as WebP |
| `fonts` | variable axes pinned except weight, glyphs subset to Latin |
| `presence` | the public "apps open right now" heartbeat no longer runs at launch. `AndroidPresence.install` only records the application; the prefs read, the lifecycle observer and the first POST wait for `AndroidPresence.start()`, which the first gesture on the window (`MainActivity.onUserInteraction`) or the first track that plays calls. A cold start sends nothing. The count itself is untouched: a listener who is using Laya still counts, and the close POST still goes when the app leaves the screen |
| `ci` | `build-laya.yml`, triggered by `laya-v*` tags or manually |

## Notes

Every anchor a rule depends on is asserted. A rule that no longer finds what it
was written against raises `RuleError` and the run stops with
`STRIP FAILED: <what>` and exit status 2 — it never leaves a patch silently
unapplied, because a build that quietly kept a feature is worse than a build
that did not happen. `verify` holds the other half: every check asserts the
post-condition the rule wrote (and that the file it is about is still there,
`REQUIRED_FILES`), so a check cannot pass merely because its target moved.

The rules are audited against the upstream tag named in the build; when a new
upstream release arrives, the workflow's `check` job picks it up and the first
thing that moved fails loudly.

The baseline profile is narrow: `app/src/main/baseline-prof.txt` holds one rule,
`HLcom/music/laya/**->**(**)**`, the app's own package and nothing else, hot
only. Build 16 wrote that rule with the `S` (startup) and `P` (post-startup)
flags on it (`HSPL`), and a trace of build 16 showed no gain over build 15
(total app CPU 23.91 s against 19.02 s, Jit thread pool 10.60 s against
10.43 s, main thread 6.80 s against 5.74 s). The decode of build 16 also showed
that the `S` flag is what makes AGP derive the startup-class set (the class rule
barely mattered), and that set is preloaded before the first frame. So build 17
— the last profile experiment — drops `S`: `H` only, no startup-class preload.
If it does not measure better than build 15, the profile stays at whichever of
the two the user prefers.
Builds 10 and 11 rewrote the file into wildcard rules over two dozen packages
(Compose, Media3, coroutines, Ktor/OkHttp, the Kotlin stdlib, Coil ...), and
build 11 — the first build whose rules matched a method — measured worse than
build 9 on the same trace (app CPU 30.49 s against 26.90 s, Jit thread pool
9.16 s against 8.91 s, main thread 7.88 s against 6.82 s), so build 12 reverted
it. Build 16 is the narrow retry: the app's package only, in the correct
`[flags]Lclass;->name(params)return` form (the trailing `**` is the return
type). Two of upstream's three lines are dropped on purpose: Kizzy (Discord
RPC, built only when a Discord token is configured in the player) and the
`Lcom/music/laya/**;` startup class rule (which preloads all 2,340 of the
app's own classes at startup). InnerTubeX is not on the launch path either.
Libraries ship their own profiles and AGP merges them, so nothing here
wildcards a library. Five verify checks hold the file to that.

Laya compiles C++ through `externalNativeBuild`, so the workflow installs the NDK and CMake —
something the Echo pipeline never needed.

Without a `keystore.properties` and keystore, upstream produces `app-release-unsigned.apk`, which
cannot be installed. The `gradle` rule points the release build at the debug signing config so the
artifact is installable.

## Requirements

Python 3, `fonttools` and `pillow` for the font and image rules. Building needs JDK 21, Android
SDK 37, NDK and CMake 3.22.1.
