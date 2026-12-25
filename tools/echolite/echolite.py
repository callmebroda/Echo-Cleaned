#!/usr/bin/env python3
"""
echolite - realtime strip pipeline for Echo Music.

Clones upstream, removes the features/libs you don't want, and leaves a
buildable tree. Nothing is forked: every run re-fetches and re-applies.

    python3 echolite.py all      # fetch + strip + verify
    python3 echolite.py strip    # strip an existing checkout in place
    python3 echolite.py verify   # static checks only
    python3 echolite.py build    # gradle assembleRelease (needs Android SDK)

Rules are ordered and each one either applies cleanly or aborts with the
exact file/anchor that moved upstream.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

UPSTREAM = "https://github.com/EchoMusicApp/Echo-Music.git"

# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

CHANGES = []  # (rule, detail)
MODIFIED = []  # absolute paths written by a rule
UPSTREAM_SHA = ''


def log(rule, detail):
    CHANGES.append((rule, detail))
    print(f"  [{rule}] {detail}")


class RuleError(Exception):
    pass


def read(p):
    with open(p, encoding="utf-8") as f:
        return f.read()


def write(p, s):
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(s)
    if p not in MODIFIED:
        MODIFIED.append(p)


def _skip_literal(s, i):
    """i points at a quote; return index just past the closing quote."""
    q = s[i]
    i += 1
    while i < len(s):
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if q == '"' and s.startswith("${", i):
            j = match_brace(s, i + 1)
            i = j + 1
            continue
        if c == q:
            return i + 1
        i += 1
    return i


def match_brace(s, i):
    """s[i] == '{' -> index of the matching '}'."""
    depth = 0
    n = len(s)
    while i < n:
        c = s[i]
        if c in "\"'":
            i = _skip_literal(s, i)
            continue
        if s.startswith("//", i):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if s.startswith("/*", i):
            j = s.find("*/", i)
            i = n if j < 0 else j + 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise RuleError("unbalanced braces")


def find_block(s, pattern, what, occurrence=1):
    """Return (start, end_exclusive) of the block opened by `pattern`.

    `pattern` must end at the opening '{'. Trailing spaces/commas after the
    closing brace are swallowed, plus one newline.
    """
    hits = [m for m in re.finditer(pattern, s)]
    if len(hits) < occurrence:
        raise RuleError(f"anchor not found ({what}): /{pattern}/")
    m = hits[occurrence - 1]
    brace = s.index("{", m.start())
    end = match_brace(s, brace) + 1
    # swallow trailing comma / spaces and one newline
    j = end
    while j < len(s) and s[j] in " \t,":
        j += 1
    if j < len(s) and s[j] == "\n":
        j += 1
    # start at the beginning of the line so no stray indentation is left behind
    start = m.start()
    k = start
    while k > 0 and s[k - 1] in " \t":
        k -= 1
    if k == 0 or s[k - 1] == "\n":
        start = k
    return start, j


def drop_block(s, pattern, what, occurrence=1, count=None):
    start, end = find_block(s, pattern, what, occurrence)
    removed = s[start:end]
    if count is not None and removed.count("{") != count:
        pass  # informational only
    return s[:start] + s[end:], removed


def sub_once(s, pattern, repl, what, flags=0):
    out, n = re.subn(pattern, repl, s, flags=flags)
    if n != 1:
        raise RuleError(f"expected exactly 1 match for {what}, got {n}")
    return out


def delete_path(root, rel):
    p = os.path.join(root, rel)
    if not os.path.exists(p):
        return False
    if os.path.isdir(p):
        shutil.rmtree(p)
    else:
        os.remove(p)
    return True


# --------------------------------------------------------------------------
# rule groups
# --------------------------------------------------------------------------


def filter_locales(root):
    """Keep only English in resources.arsc.

    Deleting values-* folders only removes our own strings; the merged
    resource table still carries every language from the libraries. The AGP
    locale filter strips those too.
    """
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    if "localeFilters" in s:
        return
    s2 = re.sub(r"(\n *compileSdk = \d+\n)",
                r'\1    androidResources { localeFilters += listOf("en") }\n', s, count=1)
    if s2 == s:
        raise RuleError("compileSdk anchor not found for locale filter")
    write(p, s2)
    log("res", "locale filter: en only in resources.arsc")


def strip_gradle_app(root):
    """Single flavor, arm64 only, no Firebase/GMS/Cast/ONNX/JP-CN tokenizers."""
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    orig = s

    # 1. google-services / crashlytics plugin application
    s = drop_block(s, r"if \(hasGoogleServicesConfig\)\s*\{", "firebase plugin apply")[0]
    s = sub_once(s, r"\n *val hasGoogleServicesConfig =[^\n]*\n", "\n",
                 "hasGoogleServicesConfig val")
    s = re.sub(r"\n *// google-services\.json only matches[^\n]*", "", s)

    # 2. flavour dimensions + productFlavors (abi + variant)
    s = drop_block(s, r"flavorDimensions \+=.*\n *productFlavors\s*\{", "productFlavors")[0]

    # 3. gms-only dependencies
    s = re.sub(r'\n *"gmsImplementation"\([^\n]*\)[^\n]*', "", s)
    s = re.sub(r'\n *// Firebase - GMS flavor only[^\n]*', "", s)
    s = re.sub(r'\n *// GMS Location Services[^\n]*', "", s)
    s = re.sub(r'\n *// Google Cast - only included[^\n]*', "", s)

    # 4. heavy / unwanted libraries
    for pat in (
        r'\n *implementation\("com\.microsoft\.onnxruntime:onnxruntime-android[^\n]*\)[^\n]*',
        r'\n *implementation\(libs\.kuromoji\.ipadic\)[^\n]*',
        r'\n *implementation\(libs\.tinypinyin\)[^\n]*',
    ):
        s = re.sub(pat, "", s)

    # 5. arm64 only + Cast constant that code still reads
    s = sub_once(
        s,
        r"(\n *minSdk = \d+\n)",
        '\\1    ndk { abiFilters += listOf("arm64-v8a") }\n'
        '    buildConfigField("Boolean", "CAST_AVAILABLE", "false")\n',
        "minSdk anchor",
    )

    # 6. no externalNativeBuild in this project -> no NDK toolchain needed
    s = re.sub(r"\n *ndkVersion = \"[^\"]*\"", "", s)

    # 7. png crunching on
    s = s.replace("isCrunchPngs = false", "isCrunchPngs = true")

    if s != orig:
        write(p, s)
        log("gradle:app", "single flavour, arm64-v8a only, no firebase/gms/cast/onnx/ja-zh libs")

    # lyrics module: drop the CJK tokenizers
    lp = os.path.join(root, "lyrics/build.gradle.kts")
    if os.path.exists(lp):
        t = read(lp)
        t2 = re.sub(r'\n *implementation\(libs\.kuromoji\.ipadic\)[^\n]*', "", t)
        t2 = re.sub(r'\n *implementation\(libs\.tinypinyin\)[^\n]*', "", t2)
        if t2 != t:
            write(lp, t2)
            log("gradle:lyrics", "dropped kuromoji + tinypinyin")

    # root: no google-services / crashlytics classpath
    rp = os.path.join(root, "build.gradle.kts")
    t = read(rp)
    t2 = re.sub(r'\n *classpath\("com\.google\.gms:google-services[^\n]*', "", t)
    t2 = re.sub(r'\n *classpath\("com\.google\.firebase:firebase-crashlytics[^\n]*', "", t2)
    if t2 != t:
        write(rp, t2)
        log("gradle:root", "removed google-services + crashlytics classpath")

    delete_path(root, "app/google-services.json")
    log("firebase", "deleted app/google-services.json")

    gp = os.path.join(root, "gradle.properties")
    if os.path.exists(gp):
        t = read(gp)
        t2 = re.sub(r"\n# Flow Neuroengine\nFLOW_NEURO_BASE_URL=[^\n]*\nFLOW_NEURO_API_KEY=[^\n]*", "", t)
        if t2 != t:
            write(gp, t2)
            log("gradle:properties", "removed AI service endpoint keys")


# density buckets that stay: 240dpi(hdpi) .. 640dpi(xxxhdpi)
KEEP_DENSITY = ("hdpi", "xhdpi", "xxhdpi", "xxxhdpi")
DROP_DENSITY = ("ldpi", "mdpi", "tvdpi")

LOCALE_OK = re.compile(
    r"^(en($|-)|night|notnight|v\d+|w\d+dp|h\d+dp|sw\d+dp|land|port|car|watch|round|"
    r"mcc\d+|mnc\d+|ldrtl|small|normal|large|xlarge|long|notlong|finger|keysexposed|"
    r"keyshidden|nokeys|qwerty|12key|dpad|trackball|wheel|navexposed|navhidden|"
    r"anydpi|nodpi|tvdpi|ldpi|mdpi|hdpi|xhdpi|xxhdpi|xxxhdpi)$"
)


def promote_foss_sourceset(root):
    """With the gms/foss flavours gone, main needs the FOSS cast stubs.

    app/src/main is typed against CastButton / CastConnectionHandler, which only
    the `foss` source set defines. Promote those into main, then drop both sets.
    """
    foss = os.path.join(root, "app/src/foss/kotlin")
    main = os.path.join(root, "app/src/main/kotlin")
    promoted, kept = 0, 0
    if os.path.isdir(foss):
        for base, _, fs in os.walk(foss):
            for f in fs:
                src = os.path.join(base, f)
                rel = os.path.relpath(src, foss)
                dst = os.path.join(main, rel)
                if os.path.exists(dst):
                    kept += 1
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                promoted += 1
    if promoted or kept:
        log("flavours", f"promoted {promoted} FOSS cast stub(s) into main ({kept} already there)")

    for d in ("app/src/gms", "app/src/foss"):
        if delete_path(root, d):
            log("flavours", f"deleted {d} source set")

    # the foss manifest removed this meta-data; do it in main now
    mp = os.path.join(root, "app/src/main/AndroidManifest.xml")
    if os.path.exists(mp):
        t = read(mp)
        t2 = re.sub(
            r"\n *<meta-data[^>]*OPTIONS_PROVIDER_CLASS_NAME[^>]*?/>",
            "", t, flags=re.S)
        if t2 != t:
            write(mp, t2)
            log("flavours", "dropped the Cast options-provider meta-data")


def strip_resources(root):
    """English only; drop ldpi/mdpi buckets, relocating orphans."""
    removed_locales, removed_buckets, moved = [], [], 0
    for mod in sorted(os.listdir(root)):
        res = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(res):
            continue
        for d in sorted(os.listdir(res)):
            full = os.path.join(res, d)
            if not os.path.isdir(full):
                continue
            # --- locales: values-xx[-rYY] / values-b+xx
            if d.startswith("values-"):
                quals = d[len("values-"):].split("-")
                first = quals[0]
                if first.startswith("b+"):
                    removed_locales.append((mod, d))
                    shutil.rmtree(full)
                elif not LOCALE_OK.match(first):
                    removed_locales.append((mod, d))
                    shutil.rmtree(full)
            # --- density buckets
            m = re.match(r"^(drawable|mipmap|raw|anim|color|xml|layout)-(\w+)$", d)
            if m and m.group(2) in DROP_DENSITY:
                kept_siblings = [
                    f"{m.group(1)}-{k}" for k in KEEP_DENSITY
                    if os.path.isdir(os.path.join(res, f"{m.group(1)}-{k}"))
                ]
                for f in sorted(os.listdir(full)):
                    src = os.path.join(full, f)
                    if os.path.isdir(src):
                        continue
                    target = os.path.join(res, f"{m.group(1)}-hdpi", f)
                    orphan = True
                    for sib in kept_siblings:
                        if os.path.exists(os.path.join(res, sib, f)):
                            orphan = False
                            break
                    if orphan and m.group(1) in ("drawable", "mipmap"):
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        shutil.move(src, target)
                        moved += 1
                shutil.rmtree(full)
                removed_buckets.append((mod, d))

    if removed_locales:
        log("res:locale", f"removed {len(removed_locales)} non-English resource dirs")
    if removed_buckets:
        log("res:density", f"removed {len(removed_buckets)} ldpi/mdpi/tvdpi dirs, "
                           f"relocated {moved} orphan files into -hdpi")


MANIFEST_PERMS = [
    "android.permission.ACCESS_COARSE_LOCATION",
    "android.permission.ACCESS_FINE_LOCATION",
    "android.permission.RECORD_AUDIO",
    "android.permission.FOREGROUND_SERVICE_MICROPHONE",
    "android.permission.CHANGE_WIFI_MULTICAST_STATE",
]

MANIFEST_COMPONENT_RE = re.compile(
    r"(?i)(recognition|listentogether|listen_together|discord|chromecast|"
    r"\.ai\.|/\.ai|mediarouter|cast)")
PERMISSION_RE = re.compile(r"android\.permission\.(ACCESS_COARSE_LOCATION|ACCESS_FINE_LOCATION|RECORD_AUDIO|FOREGROUND_SERVICE_MICROPHONE|CHANGE_WIFI_MULTICAST_STATE)")


def strip_manifest(root):
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    orig = s

    # permissions
    s = re.sub(
        r'\n *<uses-permission[^>]*android:name="android\.permission\.'
        r'(ACCESS_COARSE_LOCATION|ACCESS_FINE_LOCATION|RECORD_AUDIO|'
        r'FOREGROUND_SERVICE_MICROPHONE|CHANGE_WIFI_MULTICAST_STATE)"[^>]*/>',
        "", s)
    # a couple of features ride on these
    s = re.sub(r'\n *<uses-feature[^>]*android:name="android\.hardware\.microphone"[^>]*/>', "", s)

    # components belonging to removed features
    dropped = []
    for tag in ("activity", "service", "receiver", "provider", "activity-alias"):
        out, pos = [], 0
        for m in re.finditer(rf"<{tag}\b[^>]*?/>|<{tag}\b[^>]*?>.*?</{tag}>", s, re.S):
            if m.start() < pos:
                continue
            block = m.group(0)
            name = re.search(r'android:name="([^"]+)"', block)
            if name and MANIFEST_COMPONENT_RE.search(name.group(1)):
                dropped.append(name.group(1))
                out.append(s[pos:m.start()])
                pos = m.end()
                # swallow following whitespace/newline
                while pos < len(s) and s[pos] in " \t\n":
                    pos += 1
                pos -= 1 if pos and s[pos] == "\n" else 0
        out.append(s[pos:])
        if dropped:
            s = "".join(out)

    if s != orig:
        write(p, s)
        log("manifest", f"dropped {len(MANIFEST_PERMS)} permissions, "
                        f"{len(dropped)} components: {', '.join(sorted(set(dropped))[:6])}")


def strip_nav(root):
    """Bottom bar = Home / Search / Library."""
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/Screens.kt")
    s = read(p)
    s2 = sub_once(
        s,
        r"val MainScreens = listOf\([^)]*\)",
        "val MainScreens = listOf(Home, Search, Library)",
        "Screens.MainScreens",
    )
    if s2 != s:
        write(p, s2)
        log("nav", "bottom bar = Home / Search / Library (podcast + together removed)")


def strip_ai_hub(root):
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/MainActivity.kt")
    s = read(p)
    n = 0
    while True:
        m = re.search(r"onAiHubClick = \{", s)
        if not m:
            break
        brace = m.end() - 1
        end = match_brace(s, brace) + 1
        s = s[:m.start()] + "onAiHubClick = null" + s[end:]
        n += 1
    if n == 0:
        raise RuleError("AI hub callback anchor not found in MainActivity.kt")
    write(p, s)
    log("ai", f"AI hub button disabled in {n} nav bar(s)")


def strip_best_part(root):
    for rel, old, new in (
        ("app/src/main/kotlin/com/music/echo/ui/player/Player.kt",
         "rememberPreference(ShowBestPartKey, true)", "rememberPreference(ShowBestPartKey, false)"),
        ("app/src/main/kotlin/com/music/echo/ui/screens/settings/PlayerSettings.kt",
         "rememberPreference(key = ShowBestPartKey, defaultValue = true)",
         "rememberPreference(key = ShowBestPartKey, defaultValue = false)"),
    ):
        p = os.path.join(root, rel)
        s = read(p)
        if old in s:
            write(p, s.replace(old, new, 1))
            log("bestpart", f"off by default in {os.path.basename(rel)}")


def strip_settings_rows(root):
    """Remove the AI / Listen Together / recognition / wrapped rows."""
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/settings/SettingsScreen.kt")
    s = read(p)
    n = 0
    for pat in (
        r"if \(matches\(listenTogetherText, listenTogetherDesc\)\)\s*\{",
        r"if \(matches\(\"echo wrapped\", \"wrapped\", \"replay\"\)\)\s*\{",
    ):
        try:
            s, _ = drop_block(s, pat, "settings row")
            n += 1
        except RuleError:
            pass
    # Removing every entry leaves `buildList { }`, whose type cannot be inferred.
    s = re.sub(r"buildList\s*\{\s*\}",
               "buildList<Material3SettingsItem> { }" if "Material3SettingsItem" in s
               else "buildList { }", s)
    if n:
        write(p, s)
        log("settings", f"removed {n} feature rows (listen together, wrapped)")


def _skip_ws(s, i):
    while i < len(s) and s[i] in " \t\n\r":
        i += 1
    return i


def _match_paren(s, i):
    depth = 0
    while i < len(s):
        c = s[i]
        if c in "\"'":
            i = _skip_literal(s, i)
            continue
        if s.startswith("//", i):
            j = s.find("\n", i)
            i = len(s) if j < 0 else j
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise RuleError("unbalanced parens")


def _swallow(s, i):
    while i < len(s) and s[i] in " \t,":
        i += 1
    if i < len(s) and s[i] == "\n":
        i += 1
    return i


def _drop_call(s, needle, call):
    """Delete the `call(...)` (plus trailing lambda) that contains `needle`."""
    i = s.find(needle)
    if i < 0:
        return s, 0
    start = s.rfind(call, 0, i)
    if start < 0:
        raise RuleError(f"no enclosing {call} for {needle}")
    end = _match_paren(s, start + len(call) - 1) + 1
    j = _skip_ws(s, end)
    if j < len(s) and s[j] == "{":
        end = match_brace(s, j) + 1
    return s[:_swallow_line_start(s, start)] + s[_swallow(s, end):], 1


def _swallow_line_start(s, i):
    # walk back over the indentation of the line we are deleting
    j = i
    while j > 0 and s[j - 1] in " \t":
        j -= 1
    return j


def strip_ai_settings(root):
    """Remove the AI settings screen and every route that leads to it."""
    n = 0

    # 1. the destination itself
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/NavigationBuilder.kt")
    s = read(p)
    s, k = _drop_call(s, 'route = "settings/ai', "composable(")
    if k:
        write(p, s)
        n += 1

    # 2. the row in the settings list
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/settings/SettingsScreen.kt")
    s = read(p)
    s, k = drop_block(s, r"if \(matches\(aiLyricsText, aiLyricsDesc\)\)\s*\{", "ai settings row")
    write(p, s)
    n += 1

    # 3. the quick-settings dialog entry
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/SettingDialoge.kt")
    s = read(p)
    s, k = _drop_call(s, 'onNavigate("settings/ai")', "add(")
    if k:
        write(p, s)
        n += 1

    # 4. the search index entries
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/settings/SearchableSettings.kt")
    s = read(p)
    s2, c = re.subn(
        r"\n *SearchableSetting\((?:[^()]|\([^()]*\))*?\"settings/ai\",\s*\),", "", s)
    if c:
        write(p, s2)
        n += 1
        log("ai", f"removed {c} AI entries from settings search index")

    # 5. AiSettings screen is now unreachable
    for rel in ("app/src/main/kotlin/com/music/echo/ui/screens/settings/AiSettings.kt",):
        if delete_path(root, rel):
            n += 1
            log("ai", "deleted AiSettings.kt")

    log("ai", f"AI settings screen + {n} entry points removed")


def strip_onnx(root):
    """Delete the ONNX models, their impls and the loader call."""
    # 1. dead / AI-only sources
    for rel in (
        "playback/src/main/kotlin/echo/music/iad1tya/playback/audio/StemSeparator.kt",
        "app/src/main/kotlin/echo/music/iad1tya/playback/smart/BeatTracker.kt",
        "app/src/test/kotlin/echo/music/iad1tya/playback/smart/BeatTrackerTest.kt",
        "playback/src/test/kotlin/echo/music/iad1tya/playback/mix/MixBench.kt",
        "playback/src/test/kotlin/echo/music/iad1tya/playback/mix/BlendBench.kt",
        "playback/src/test/kotlin/echo/music/iad1tya/playback/audio/SileroVocalDetectorTest.kt",
        "playback/src/test/kotlin/echo/music/iad1tya/playback/audio/BeatThisTrackerTest.kt",
    ):
        if delete_path(root, rel):
            log("onnx", f"deleted {rel.split('/')[-1]}")

    # 2. keep the interfaces, drop the ONNX implementations
    for rel, cls in (
        ("playback/src/main/kotlin/echo/music/iad1tya/playback/audio/BeatThisTracker.kt",
         r"class BeatThisTracker\("),
        ("playback/src/main/kotlin/echo/music/iad1tya/playback/audio/VocalDetector.kt",
         r"class SileroVocalDetector\("),
    ):
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            continue
        s = read(p)
        s = re.sub(r"\nimport ai\.onnxruntime\.[^\n]*", "", s)
        s = drop_block(s, cls, f"{cls} impl")[0]
        write(p, s)
        log("onnx", f"stripped {cls[:-2].strip()} from {os.path.basename(rel)}")

    # 3. neutralise the model loader in MusicService
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/playback/MusicService.kt")
    s = read(p)
    start_pat = r"\n  private fun ensureBeatModelsLoaded\(\): Job\? ="
    m = re.search(start_pat, s)
    if not m:
        raise RuleError("ensureBeatModelsLoaded anchor not found in MusicService.kt")
    nxt = s.find("\n  private fun releaseBeatModels(", m.end())
    if nxt < 0:
        raise RuleError("releaseBeatModels anchor not found in MusicService.kt")
    s = s[:m.start()] + (
        "\n  // echolite: ONNX beat/VAD models removed. Automix keeps using onset statistics.\n"
        "  private fun ensureBeatModelsLoaded(): Job? = null\n"
    ) + s[nxt:]
    write(p, s)
    log("onnx", "MusicService model loader stubbed (automix falls back to onset stats)")

    # 4. the dependency itself, in every module that declares it. :playback
    #    carried its own copy, which is most of the APK's native payload.
    for mod in sorted(os.listdir(root)):
        f = os.path.join(root, mod, "build.gradle.kts")
        if not os.path.exists(f):
            continue
        t = read(f)
        t2 = re.sub(r'\n *\w*[Ii]mplementation\("com\.microsoft\.onnxruntime[^\n]*', "", t)
        t2 = re.sub(r'\n *exclude\(group = "com\.microsoft\.onnxruntime"[^\n]*', "", t2)
        if t2 != t:
            write(f, t2)
            log("onnx", f"dropped onnxruntime from :{mod}")

    # 5. model assets (dirs and loose .onnx files)
    for d in ("app/src/main/assets/beatthis", "playback/src/main/assets/beatthis",
              "app/src/main/assets/silero", "playback/src/main/assets/silero"):
        full = os.path.join(root, d)
        if os.path.isdir(full):
            shutil.rmtree(full)
            log("onnx", f"deleted model assets {d.split('/src/main/')[-1]}")
    for base, _, fs in os.walk(root):
        if "/.git" in base or "/src/test/" in base:
            continue
        for f in fs:
            if f.endswith(".onnx"):
                os.remove(os.path.join(base, f))
                log("onnx", f"deleted model asset {f}")


def strip_update_check(root):
    """Stop the in-app updater from calling GitHub.

    It fetches releases/latest on start, offers the APK, downloads it and fires
    an install intent. This build is installed by hand, so the check is only an
    outbound request.
    """
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/echomusic/updater/echomusicupdater.kt")
    if not os.path.exists(p):
        return
    s = read(p)
    needle = '"https://api.github.com/repos/EchoMusicApp/Echo-Music/releases/latest"'
    head = "withContext(Dispatchers.IO) {"
    n = 0
    while needle in s:
        i = s.find(needle)
        start = s.rfind(head, 0, i)
        if start < 0:
            raise RuleError("update check: enclosing withContext not found")
        end = match_brace(s, start + len(head) - 1) + 1
        s = s[:start] + "withContext(Dispatchers.IO) { onError() }" + s[end:]
        n += 1
    if n == 0:
        raise RuleError("update check: endpoint not found")
    write(p, s)
    log("updates", f"neutralised {n} release check(s) in the updater")

    # the settings screen fetches the same endpoint to show release notes
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/settings/UpdateSettings.kt")
    if os.path.exists(p):
        s = read(p)
        s, k = re.subn(
            r"val url =\s*\n?\s*java\.net\.URL\(\"https://api\.github\.com[^\"]*\"\)\s*\n"
            r"\s*val json = url\.openStream\(\)[^\n]*\n"
            r"\s*val targetRelease = JSONObject\(json\)\n"
            r"\s*releaseNotes = targetRelease\.getString\(\"body\"\)",
            "releaseNotes = null", s)
        if k:
            write(p, s)
            log("updates", "settings screen no longer fetches release notes")
        elif "releases/latest" in s:
            # newer upstream: the notes fetch moved into
            #   val fetchedNotes = withContext(...) { ... URL(...).openConnection() ... }
            # Replace the whole expression so the request never happens.
            at = s.find("releases/latest")
            start = s.rfind("val fetchedNotes =", 0, at)
            if start < 0:
                raise RuleError("update check: UpdateSettings release-notes fetch anchor not found")
            end = match_brace(s, s.index("{", start)) + 1
            s = s[:start] + "val fetchedNotes: String? = null" + s[end:]
            write(p, s)
            log("updates", "settings screen no longer fetches release notes")


def strip_cjk_romanizer(root):
    """English-only build: no kuromoji / pinyin."""
    p = os.path.join(root, "lyrics/src/main/kotlin/echo/music/iad1tya/lyrics/LyricsUtils.kt")
    if not os.path.exists(p):
        return
    s = read(p)
    orig = s
    s = re.sub(r"\nimport com\.atilika\.kuromoji\.ipadic\.Tokenizer", "", s)
    s = re.sub(r"\nimport com\.github\.promeg\.pinyinhelper\.Pinyin", "", s)
    s = re.sub(r"\n *private val kuromojiTokenizer: Tokenizer by lazy \{ Tokenizer\(\) \}", "", s)

    for fn in ("romanizeJapanese", "romanizeChinese"):
        m = re.search(rf"\n( *)suspend fun {fn}\(text: String\): String =\n", s)
        if not m:
            raise RuleError(f"{fn} anchor not found in LyricsUtils.kt")
        body_start = s.index("{", m.end())
        body_end = match_brace(s, body_start) + 1
        s = s[:m.start()] + f"\n{m.group(1)}suspend fun {fn}(text: String): String = text\n" + s[body_end:]
    if s != orig:
        write(p, s)
        log("lyrics", "romanizeJapanese/Chinese are passthrough (no CJK dictionaries)")


def prune_unused_imports(path):
    """Drop `import a.b.C` lines whose simple name is gone from the file."""
    s = read(path)
    lines = s.splitlines(keepends=True)
    body = "".join(
        l for l in lines if not l.lstrip().startswith("import ")
    )
    out, dropped = [], 0
    for l in lines:
        st = l.strip()
        m = re.match(r"import\s+([\w.]+)$", st)
        if m and "*" not in st and " as " not in st:
            name = m.group(1).rsplit(".", 1)[-1]
            if not re.search(r"\b" + re.escape(name) + r"\b", body):
                dropped += 1
                continue
        out.append(l)
    if dropped:
        write(path, "".join(out))
    return dropped


# --------------------------------------------------------------------------
# verification
# --------------------------------------------------------------------------

def brace_delta(p):
    s = read(p)
    i, depth, n = 0, 0, len(s)
    while i < n:
        if s.startswith("//", i):
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if s.startswith("/*", i):
            j = s.find("*/", i)
            i = n if j < 0 else j + 2
            continue
        c = s[i]
        if c == '"':
            if s.startswith('"""', i):
                j = s.find('"""', i + 3)
                i = n if j < 0 else j + 3
                continue
            i += 1
            while i < n:
                if s[i] == "\\":
                    i += 2
                    continue
                if s[i] == '"':
                    break
                i += 1
            i += 1
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
        i += 1
    return depth


# files whose naive brace count is already off upstream (raw strings / char literals)
KNOWN_UNBALANCED = {
    "LyricsTranslationHelper.kt",
    "MessageCodec.kt",
    "BackupRestoreViewModel.kt",
    "FunctionNameExtractor.kt",
}

# --------------------------------------------------------------------------
# v2 rules: listen together, foreign ABIs, icons, CI workflow
# --------------------------------------------------------------------------

LT_STUB = '''package echo.music.iad1tya.listentogether

import echo.music.iad1tya.playback.PlayerConnection
import javax.inject.Inject
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow

/**
 * echolite: Listen Together is disabled in this build.
 *
 * The socket client, the server list, the chat protocol and the room state machine are gone. What
 * is left is the shape the rest of the app compiles against, wired to constants: nothing connects,
 * nothing is stored, nothing schedules work. Every call site behaves as "not in a room".
 */
enum class RoomRole {
  HOST,
  GUEST,
  NONE,
}

data class RoomState(val roomId: String = "", val hostName: String = "")

data class TrackInfo(
  val id: String,
  val title: String,
  val artist: String,
  val album: String? = null,
  val duration: Long,
  val thumbnail: String? = null,
  val suggestedBy: String? = null,
)

data class SuggestionReceivedPayload(
  val suggestionId: String = "",
  val fromUserId: String = "",
  val fromUsername: String = "",
  val trackInfo: TrackInfo? = null,
)

class ListenTogetherManager
@Inject
constructor() {
  val roomState: StateFlow<RoomState?> = MutableStateFlow(null)
  val role: StateFlow<RoomRole> = MutableStateFlow(RoomRole.NONE)
  val guestPlaybackRestricted: StateFlow<Boolean> = MutableStateFlow(false)
  val pendingSuggestions: StateFlow<List<SuggestionReceivedPayload>> = MutableStateFlow(emptyList())
  val isGuestPlaybackRestricted: Boolean
    get() = false
  val isInRoom: Boolean
    get() = false
  val isHost: Boolean
    get() = false

  fun setPlayerConnection(connection: PlayerConnection?) {}

  fun initialize() {}

  fun joinRoom(code: String, username: String) {}

  fun suggestTrack(track: TrackInfo) {}

  fun requestSync() {}
}
'''


def strip_module_flavours(root):
    """Library modules keep their own gms/foss dimension; that makes :app ambiguous.

    With the app on a single flavour, Gradle cannot choose between the two
    variants of a library that still declares both.
    """
    touched = []
    for mod in sorted(os.listdir(root)):
        f = os.path.join(root, mod, "build.gradle.kts")
        if mod == "app" or not os.path.exists(f):
            continue
        s = read(f)
        if "flavorDimensions" not in s:
            continue
        orig = s
        s = re.sub(r"\n *flavorDimensions \+= [^\n]*", "", s)
        try:
            s = drop_block(s, r"productFlavors\s*\{", f"{mod} productFlavors")[0]
        except RuleError:
            pass
        s = re.sub(r'\n *"?gmsImplementation"?\([^\n]*\)[^\n]*', "", s)
        if s != orig:
            write(f, s)
            touched.append(mod)
    if touched:
        log("flavours", f"dropped the gms/foss dimension from {', '.join(touched)}")


APP_ID = "com.broda.echo"


def set_application_id(root):
    """Install as com.broda.echo.

    Only applicationId moves. The Kotlin namespace stays `echo.music.iad1tya`:
    it is the package of the R class and of ~1000 source files, so renaming it
    would be a tree-wide refactor with no build-time way to check it here.
    AGP resolves relative manifest names (.MainActivity) against the namespace,
    which is why upstream's own `-PvivoIslandPackage` override works the same way.
    """
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    s2, n = re.subn(r'applicationId = vivoIslandPackage \?: "[^"]*"',
                    f'applicationId = vivoIslandPackage ?: "{APP_ID}"', s)
    if n != 1:
        raise RuleError(f"applicationId anchor matched {n} times")
    write(p, s2)
    log("package", f"applicationId = {APP_ID}")

    # The icon switcher names components as <namespace>.MainActivityX. That is not
    # a guess: AGP expands the manifest's relative ".MainActivityAlias" against the
    # namespace, so those are the names the system actually knows. Building them
    # from packageName would point at a component that does not exist.
    # App shortcuts carry the runtime component name, which follows applicationId.
    p = os.path.join(root, "app/src/main/res/xml/shortcuts.xml")
    if os.path.exists(p):
        s = read(p)
        s2 = s.replace('android:targetPackage="echo.music.iad1tya"',
                       f'android:targetPackage="{APP_ID}"')
        # targetPackage is the installed package, targetClass the class itself
        s2 = re.sub(r'android:targetClass="[^"]*MainActivity"',
                    'android:targetClass="echo.music.iad1tya.MainActivity"', s2)
        if s2 != s:
            write(p, s2)
            log("package", "app shortcuts point at the new component name")


def strip_foreign_abis(root):
    """The committed .so files exist for four ABIs; keep only arm64-v8a."""
    removed = 0
    for mod in os.listdir(root):
        base = os.path.join(root, mod, "src", "main", "jniLibs")
        if not os.path.isdir(base):
            continue
        for abi in ("armeabi-v7a", "x86", "x86_64", "mips", "mips64", "riscv64"):
            d = os.path.join(base, abi)
            if os.path.isdir(d):
                shutil.rmtree(d)
                removed += 1
    if removed:
        log("abi", f"deleted {removed} non-arm64 jniLibs dirs")


def _drop_line(s, needle, what):
    out, n = [], 0
    for line in s.splitlines(keepends=True):
        if needle in line and n == 0:
            n = 1
            continue
        out.append(line)
    if n == 0:
        raise RuleError(f"line not found ({what}): {needle}")
    return "".join(out)


def _drop_fun(s, signature, what):
    """Delete a top-level `fun Name(` through the closing brace of its body."""
    i = s.find(signature)
    if i < 0:
        raise RuleError(f"function not found ({what}): {signature}")
    brace = s.index("{", i)
    end = match_brace(s, brace) + 1
    start = s.rfind("\n", 0, i) + 1
    # take any annotations stacked above the declaration, or they end up
    # attached to whatever follows
    while start > 0:
        prev = s.rfind("\n", 0, start - 1) + 1
        if s[prev:start].strip().startswith("@"):
            start = prev
        else:
            break
    return s[:start] + s[_swallow(s, end):]


def strip_listen_together(root):
    """Listen Together becomes a no-op: no sockets, no servers, no room state."""
    pkg_rel = "app/src/main/kotlin/com/music/echo/listentogether"
    delete_path(root, "app/src/test/kotlin/echo/music/iad1tya/listentogether/ListenTogetherServersTest.kt")
    for f in ("ListenTogetherClient.kt", "Protocol.kt", "MessageCodec.kt",
              "ListenTogetherServers.kt", "ListenTogetherActionReceiver.kt"):
        delete_path(root, f"{pkg_rel}/{f}")
    write(os.path.join(root, pkg_rel, "ListenTogetherManager.kt"), LT_STUB)
    log("together", "package reduced to a no-op stub (sockets/servers/protocol deleted)")

    # Hilt: no client to build any more
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/di/AppModule.kt")
    s = read(p)
    s2, n = re.subn(
        r" *@Singleton\n *@Provides\n *fun provideListenTogetherClient\(.*?= ListenTogetherClient\(context\)\n",
        "", s, flags=re.S)
    if n != 1:
        raise RuleError(f"ListenTogetherClient provider anchor matched {n} times")
    s2, n2 = re.subn(
        r" *@Singleton\n *@Provides\n *fun provideListenTogetherManager\(.*?= ListenTogetherManager\(client, context\)\n",
        "  @Singleton\n  @Provides\n"
        "  fun provideListenTogetherManager(): ListenTogetherManager = ListenTogetherManager()\n",
        s2, flags=re.S)
    if n2 != 1:
        raise RuleError(f"ListenTogetherManager provider anchor matched {n2} times")
    s2 = re.sub(r"\nimport echo\.music\.iad1tya\.listentogether\.ListenTogetherClient", "", s2)
    write(p, s2)

    # screens and their routes
    for rel in ("app/src/main/kotlin/com/music/echo/viewmodels/ListenTogetherViewModel.kt",
                "app/src/main/kotlin/com/music/echo/ui/screens/ListenTogetherScreen.kt",
                "app/src/main/kotlin/com/music/echo/ui/screens/CommentTogether.kt",
                "app/src/main/kotlin/com/music/echo/ui/screens/settings/integrations/ListenTogetherSettings.kt"):
        if delete_path(root, rel):
            log("together", f"deleted {rel.split('/')[-1]}")

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/NavigationBuilder.kt")
    s = read(p)
    for needle in ("ListenTogetherScreen(", "CommentTogetherScreen(", "ListenTogetherSettings("):
        while needle in s:
            s, k = _drop_call(s, needle, "composable(")
            if not k:
                break
    write(p, s)
    log("together", "listen-together routes unregistered")

    # menu entries and the room dialog
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/menu/PlayerMenu.kt")
    s = read(p)
    s, _ = _drop_call(s, "showListenTogetherDialog = true", "add(")
    s, _ = _drop_call(s, "onDismiss = { showListenTogetherDialog = false }", "ListenTogetherDialog(")
    s = _drop_fun(s, "fun ListenTogetherDialog(", "ListenTogetherDialog")
    s = _drop_line(s, "var showListenTogetherDialog by rememberSaveable", "PlayerMenu dialog state")
    write(p, s)

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/menu/OldPlayerMenu.kt")
    s = read(p)
    s, _ = _drop_call(s, "showListenTogetherDialog = true", "add(")
    s, _ = _drop_call(s, "onDismiss = { showListenTogetherDialog = false }", "ListenTogetherDialog(")
    s = _drop_line(s, "var showListenTogetherDialog by rememberSaveable", "OldPlayerMenu dialog state")
    write(p, s)
    log("together", "player menu entries and room dialog removed")

    # MainActivity: top-bar button + listen:// deep link
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/MainActivity.kt")
    s = read(p)
    s, _ = drop_block(s, r"if \(listenTogetherInTopBar\)\s*\{", "top-bar button", occurrence=2)
    s, _ = drop_block(s, r"if \(!listenCode\.isNullOrBlank\(\) && isListenLink\)\s*\{", "listen deep link")
    write(p, s)
    log("together", "top-bar button and listen:// deep link removed")

    # account settings still linked to the deleted route -> dead navigation at runtime
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/settings/AccountSettingsScreen.kt")
    if os.path.exists(p):
        s = read(p)
        s, k = _drop_call(s, "navigate(Screens.ListenTogether.route)", "Material3SettingsItem(")
        if k:
            write(p, s)
            log("together", "account-settings row no longer navigates to a dead route")


def prune_unreferenced_icons(root):
    """Delete drawables/mipmaps no code, layout or manifest points at."""
    cand = {}
    for mod in os.listdir(root):
        res = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(res):
            continue
        for d in os.listdir(res):
            if not re.match(r"^(drawable|mipmap)", d):
                continue
            p = os.path.join(res, d)
            if not os.path.isdir(p):
                continue
            for f in os.listdir(p):
                name = os.path.splitext(f)[0]
                if name.startswith("ic_launcher") or name.startswith("ic_stat"):
                    continue  # launcher/notification icons: never touch
                cand.setdefault(name, []).append(os.path.join(p, f))
    if not cand:
        return

    refs, quoted = set(), set()
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith((".kt", ".xml", ".json", ".dsp", ".yaml", ".md")):
                continue
            t = read(os.path.join(base, f))
            for m in re.finditer(r"R\.(?:drawable|mipmap)\.(\w+)", t):
                refs.add(m.group(1))
            for m in re.finditer(r"@(?:drawable|mipmap)/(\w+)", t):
                refs.add(m.group(1))
            quoted.update(re.findall(r'"([A-Za-z0-9_.]+)"', t))

    freed, files = 0, 0
    for name, paths in cand.items():
        if name in refs or name in quoted:
            continue
        for p in paths:
            freed += os.path.getsize(p)
            os.remove(p)
            files += 1
    if files:
        log("icons", f"deleted {files} unreferenced icon file(s), {freed/1024:.0f} KB")


WORKFLOW = '''name: Build APK

# A tag starts a build. A scheduled run looks for a new upstream release first
# and only builds when there is one. Ordinary commits never start anything.
on:
  push:
    tags:
      - "echo-v*"
  schedule:
    - cron: "0 3 * * *"
  workflow_dispatch:
    inputs:
      upstream_ref:
        description: "Upstream tag, branch or SHA (blank = latest main)"
        required: false
        default: ""
      build_type:
        description: "What to build"
        required: true
        default: assembleRelease
        type: choice
        options:
          - assembleRelease
          - assembleDebug

permissions:
  contents: write

env:
  # Must stay inside the workspace: upload-artifact rejects paths with "..".
  UPSTREAM_DIR: ${{ github.workspace }}/upstream
  ANDROID_SDK_ROOT: /usr/local/lib/android/sdk
  ANDROID_HOME: /usr/local/lib/android/sdk

jobs:
  check:
    name: Is there a new upstream release?
    runs-on: ubuntu-latest
    outputs:
      build: ${{ steps.c.outputs.build }}
      ref: ${{ steps.c.outputs.ref }}
      tag: ${{ steps.c.outputs.tag }}
    steps:
      - id: c
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
        run: |
          set -e
          # A tag push always builds, under its own name.
          if [ "${{ github.event_name }}" = "push" ]; then
            # our own tag names the release; the source comes from upstream's main
            if gh release view "${{ github.ref_name }}" > /dev/null 2>&1; then
              echo "already published: ${{ github.ref_name }}"
              echo "build=false" >> "$GITHUB_OUTPUT"
              exit 0
            fi
            echo "build=true" >> "$GITHUB_OUTPUT"
            echo "ref=" >> "$GITHUB_OUTPUT"
            echo "tag=${{ github.ref_name }}" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          # A manual run with a ref builds that ref.
          if [ -n "${{ inputs.upstream_ref }}" ]; then
            echo "build=true" >> "$GITHUB_OUTPUT"
            echo "ref=${{ inputs.upstream_ref }}" >> "$GITHUB_OUTPUT"
            echo "tag=echo-${{ inputs.upstream_ref }}" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          # Scheduled: take the newest upstream release that is an app version.
          TAG=$(gh api repos/EchoMusicApp/Echo-Music/releases --jq \\
            '[.[] | select(.tag_name | test("^v?[0-9]"))][0].tag_name')
          if [ -z "$TAG" ]; then echo "no upstream release found"; exit 1; fi
          VER="${TAG#v}"
          REL="echo-v$VER"
          if gh release view "$REL" > /dev/null 2>&1; then
            echo "upstream $TAG already built as $REL"
            echo "build=false" >> "$GITHUB_OUTPUT"
          else
            echo "new upstream release: $TAG"
            echo "build=true" >> "$GITHUB_OUTPUT"
            echo "ref=$TAG" >> "$GITHUB_OUTPUT"
            echo "tag=$REL" >> "$GITHUB_OUTPUT"
          fi

  apk:
    name: arm64 APK
    needs: check
    if: needs.check.outputs.build == 'true'
    runs-on: ubuntu-latest
    timeout-minutes: 90

    steps:
      - name: Check out the recipe
        uses: actions/checkout@v4

      - name: JDK 21
        uses: actions/setup-java@v4
        with:
          java-version: '21'
          distribution: temurin

      - name: Install SDK packages
        run: |
          SDKMANAGER="$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/sdkmanager"
          [ -x "$SDKMANAGER" ] || SDKMANAGER="$(command -v sdkmanager)"
          echo "using $SDKMANAGER"
          yes | "$SDKMANAGER" --licenses > /dev/null 2>&1 || true
          "$SDKMANAGER" "platform-tools" > /dev/null 2>&1 || true
          "$SDKMANAGER" "platforms;android-37" "build-tools;37.0.0" > /dev/null 2>&1 || true
          "$SDKMANAGER" "platforms;android-36" "build-tools;36.0.0" > /dev/null 2>&1 || true
          echo "installed:"; ls "$ANDROID_SDK_ROOT/platforms" 2>/dev/null || true

      - name: Gradle cache
        uses: actions/cache@v4
        with:
          path: |
            ~/.gradle/caches
            ~/.gradle/wrapper
          key: gradle-linux-${{ hashFiles('tools/echolite/echolite.py') }}
          restore-keys: |
            gradle-linux-

      - name: Python deps for the strip rules
        run: pip install --quiet fonttools pillow

      - name: Fetch upstream, strip it, check it
        # Every rule asserts its anchor here, so an upstream change that breaks a
        # patch fails this step before Gradle ever starts.
        run: |
          python3 tools/echolite/echolite.py all --dest "$UPSTREAM_DIR" --ref "${{ needs.check.outputs.ref }}"

      - name: Make a debug keystore
        run: |
          mkdir -p "$HOME/.android"
          keytool -genkeypair \\
            -keystore "$HOME/.android/debug.keystore" \\
            -storepass android -alias androiddebugkey -keypass android \\
            -dname "CN=Android Debug,O=Android,C=US" -keyalg RSA -validity 10000

      - name: Build
        run: |
          cd "$UPSTREAM_DIR"
          chmod +x gradlew
          ./gradlew :app:${{ inputs.build_type || 'assembleRelease' }} --no-daemon --stacktrace

      - name: Show what came out
        if: always()
        run: |
          find "$UPSTREAM_DIR/app/build/outputs" -name "*.apk" -exec ls -lh {} \\; || true

      - name: Upload the APK
        if: success()
        uses: actions/upload-artifact@v4
        with:
          name: echo-cleaned-arm64
          path: ${{ env.UPSTREAM_DIR }}/app/build/outputs/apk/**/*.apk
          if-no-files-found: warn
          retention-days: 14

      - name: Publish to Releases
        if: success()
        env:
          GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}
        run: |
          set -e
          TAG="${{ needs.check.outputs.tag }}"
          APK=$(find "$UPSTREAM_DIR/app/build/outputs/apk" -name "*.apk" | head -1)
          OUT="echo-cleaned-${TAG}-arm64.apk"
          cp "$APK" "$OUT"
          gh release view "$TAG" > /dev/null 2>&1 || \\
            gh release create "$TAG" --title "Echo Cleaned ${TAG}" \\
              --notes "Built from upstream ${{ needs.check.outputs.ref }}."
          gh release upload "$TAG" "$OUT" --clobber
          gh release edit "$TAG" --draft=false > /dev/null 2>&1 || true

      - name: Upload the strip report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: strip-report
          path: ${{ env.UPSTREAM_DIR }}/ECHOLITE_REPORT.md
          if-no-files-found: ignore
          retention-days: 14
'''


def tidy_whitespace(root):
    """Collapse the blank-line debris that block removal leaves behind."""
    touched = 0
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith((".kt", ".kts", ".xml")):
                continue
            p = os.path.join(base, f)
            t = read(p)
            n = re.sub(r"[ \t]+\n", "\n", t)
            n = re.sub(r"\n{4,}", "\n\n\n", n)
            if n != t:
                write(p, n)
                touched += 1
    if touched:
        log("tidy", f"normalised whitespace in {touched} file(s)")


FONT_UNICODES = ("U+0000-024F,U+02B0-02FF,U+0300-036F,U+1E00-1EFF,U+2000-206F,"
                 "U+20A0-20BF,U+2100-214F,U+2190-21FF,U+25A0-25FF")
FONT_FEATURES = "kern,liga,clig,calt"


# --------------------------------------------------------------------------
# v3 rules: music recognition, the launch-time network warm-ups
# --------------------------------------------------------------------------


def _drop_lines(s, needle, what, count=1):
    """Delete every line holding `needle`, asserting how many there were."""
    lines = s.splitlines(keepends=True)
    keep = [l for l in lines if needle not in l]
    gone = len(lines) - len(keep)
    if gone != count:
        raise RuleError(f"{what}: expected {count} line(s) with {needle!r}, found {gone}")
    return "".join(keep)


def _drop_text(s, text, what):
    """Delete one exact block of text; it has to appear exactly once."""
    n = s.count(text)
    if n != 1:
        raise RuleError(f"{what}: anchor matched {n} times")
    return s.replace(text, "", 1)


def _swap_text(s, text, repl, what):
    """Replace one exact block of text; it has to appear exactly once."""
    n = s.count(text)
    if n != 1:
        raise RuleError(f"{what}: anchor matched {n} times")
    return s.replace(text, repl, 1)


def _drop_region(s, start_pat, end_pat, what):
    """Delete one region: from the start of `start_pat` to the end of `end_pat`.

    Both have to match exactly once, so a moved anchor fails the run.
    """
    if len(re.findall(start_pat, s)) != 1:
        raise RuleError(f"{what}: start anchor matched {len(re.findall(start_pat, s))} times")
    if len(re.findall(end_pat, s)) != 1:
        raise RuleError(f"{what}: end anchor matched {len(re.findall(end_pat, s))} times")
    m = re.search(start_pat, s)
    e = re.search(end_pat, s[m.end():])
    end = m.end() + e.end()
    if s[end:end + 1] == "\n":
        end += 1
    return s[:m.start()] + s[end:]


def _stub_body(s, signature, body, what):
    """Replace the body of one function with `body`.

    `signature` is the exact text of the declaration up to its opening brace,
    or up to and including the '=' of an expression body. The body is taken to
    run to the closing brace of the first braced block after the signature,
    which covers both a `{ ... }` body and a one-liner like
    `= withContext(Dispatchers.IO) { ... }`.
    """
    i = s.find(signature)
    if i < 0:
        raise RuleError(f"{what}: signature not found: {signature!r}")
    if s.count(signature) != 1:
        raise RuleError(f"{what}: signature matched {s.count(signature)} times")
    j = i + len(signature)
    brace = s.index("{", j)
    close = match_brace(s, brace)
    if signature.rstrip().endswith("="):
        # An expression body is taken to be the braced block that follows it, so
        # make sure that block did not run past the function into the next one.
        if re.search(r"\n\s*(?:private |internal |public )?(?:suspend )?fun\s", s[j:close]):
            raise RuleError(f"{what}: the body runs past the function")
        return s[:i] + signature + " " + body + s[close + 1:]
    return s[:i] + signature + " { " + body + " }" + s[close + 1:]


def strip_music_recognition(root):
    """Remove music recognition end to end.

    The recognition package, its screens, its home-screen widget, its Quick
    Settings tile, the `shazamkit` module and the history table all go. The
    navigation bars keep their recognition slot — it is a null callback now, so
    nothing is drawn and there is nothing to tap.
    """
    for rel in (
        "app/src/main/kotlin/com/music/echo/recognition",
        "app/src/main/kotlin/com/music/echo/ui/screens/recognition",
        "app/src/main/kotlin/com/music/echo/widget/MusicRecognizerWidgetService.kt",
        "app/src/main/kotlin/com/music/echo/widget/MusicRecognizerWidgetReceiver.kt",
        "app/src/main/kotlin/com/music/echo/quicksettings/MusicRecognizerTileService.kt",
        "shazamkit",
        "core/src/main/kotlin/echo/music/iad1tya/db/entities/RecognitionHistory.kt",
    ):
        if delete_path(root, rel):
            log("recognition", f"deleted {rel.split('/')[-1]}")
    log("recognition", "recognition package, screens, widget, tile and the shazamkit module deleted")

    # the module leaves the build
    p = os.path.join(root, "settings.gradle.kts")
    s = read(p)
    s2, n = re.subn(r'\n *":shazamkit",', "", s)
    if n != 1:
        raise RuleError(f"settings.gradle.kts: :shazamkit include matched {n} times")
    write(p, s2)
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    s2, n = re.subn(r'\n *implementation\(project\(":shazamkit"\)\)', "", s)
    if n != 1:
        raise RuleError(f"app/build.gradle.kts: shazamkit dependency matched {n} times")
    write(p, s2)
    log("recognition", ":shazamkit removed from the build")

    # the two destinations and the search that opened one of them
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/NavigationBuilder.kt")
    s = read(p)
    s = _drop_lines(s, "import echo.music.iad1tya.ui.screens.recognition.RecognitionScreen",
                   "RecognitionScreen import")
    s = _drop_lines(s, "import echo.music.iad1tya.ui.screens.recognition.RecognitionHistoryScreen",
                   "RecognitionHistoryScreen import")
    s = _drop_lines(s, 'composable("recognition") { RecognitionScreen(navController) }',
                   "recognition route")
    s = _drop_lines(s, 'composable("recognition_history") { RecognitionHistoryScreen(navController) }',
                   "recognition history route")
    write(p, s)
    log("recognition", "recognition and recognition_history routes unregistered")

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/search/SearchScreen.kt")
    s = read(p)
    s = _drop_lines(s, 'navController.navigate("recognition")', "search recognition fallback")
    write(p, s)
    log("recognition", "the search screen no longer falls back to the recognition page")

    # MainActivity: the deep link, the entry point, the destination
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/MainActivity.kt")
    s = read(p)
    s = _drop_fun(s, "private fun handleRecognitionIntent(", "handleRecognitionIntent")
    s = _drop_lines(s, "handleRecognitionIntent(", "handleRecognitionIntent call", count=4)
    s = _drop_lines(s, "ACTION_RECOGNITION", "ACTION_RECOGNITION", count=3)
    s = _drop_lines(s, "EXTRA_AUTO_START_RECOGNITION", "EXTRA_AUTO_START_RECOGNITION")
    s = _drop_region(s, r'        val onMusicRecognitionClick: \(\(\) -> Unit\) =',
                     r'navController\.navigate\("recognition"\) \{ launchSingleTop = true \}\n'
                     r'            \}\n          \}',
                     "onMusicRecognitionClick")
    s = _drop_lines(s, "onMusicRecognitionClick = onMusicRecognitionClick,",
                   "onMusicRecognitionClick argument", count=3)
    s = _drop_lines(s, "musicRecognitionContentDescription = stringResource(R.string.recognition),",
                   "musicRecognitionContentDescription argument", count=3)
    write(p, s)
    log("recognition", "deep link, intent handler and the nav-bar entry point removed "
                       "(the bars' recognition slot is a null callback)")

    # the manifest components
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    s = _drop_text(s, (
        "\n        <!-- Music Recognizer Widget -->\n"
        "        <receiver\n"
        '            android:name=".widget.MusicRecognizerWidgetReceiver"\n'
        '            android:exported="true"\n'
        '            android:label="@string/widget_recognizer_name">\n'
        "            <intent-filter>\n"
        '                <action android:name="android.appwidget.action.APPWIDGET_UPDATE" />\n'
        '                <action android:name="echo.music.iad1tya.widget.recognizer.TAP_MIC" />\n'
        '                <action android:name="echo.music.iad1tya.widget.recognizer.UPDATE" />\n'
        '                <action android:name="echo.music.iad1tya.widget.recognizer.RESET" />\n'
        "            </intent-filter>\n"
        "\n"
        "            <meta-data\n"
        '                android:name="android.appwidget.provider"\n'
        '                android:resource="@xml/recognizer_widget_info" />\n'
        "        </receiver>\n"
        "\n"
        "        <service\n"
        '            android:name=".widget.MusicRecognizerWidgetService"\n'
        '            android:exported="false"\n'
        '            android:foregroundServiceType="microphone" />\n'
        "\n"
        "        <!-- Music Recognizer Quick Settings Tile -->\n"
        "        <service\n"
        '            android:name=".quicksettings.MusicRecognizerTileService"\n'
        '            android:label="@string/qs_tile_music_recognizer"\n'
        '            android:icon="@drawable/ic_qs_echo_logo"\n'
        '            android:exported="true"\n'
        '            android:permission="android.permission.BIND_QUICK_SETTINGS_TILE">\n'
        "            <intent-filter>\n"
        '                <action android:name="android.service.quicksettings.action.QS_TILE" />\n'
        "            </intent-filter>\n"
        "        </service>\n"), "recognition widget, service and tile")
    s = _drop_lines(s, "<!-- Microphone feature for music recognition (not required) -->",
                   "microphone feature comment")
    write(p, s)
    log("recognition", "manifest: widget receiver, widget service and Quick Settings tile removed")

    # the history table
    p = os.path.join(root, "core/src/main/kotlin/echo/music/iad1tya/db/MusicDatabase.kt")
    s = read(p)
    s = _drop_lines(s, "import echo.music.iad1tya.db.entities.RecognitionHistory",
                   "RecognitionHistory import")
    s = _drop_lines(s, "RecognitionHistory::class,", "RecognitionHistory entity")
    # Room will not drop a table from the newest auto-migration on its own: the
    # 51 -> 52 step needs a spec that names it.
    s = _swap_text(s, "      AutoMigration(from = 51, to = 52),",
                   "      AutoMigration(from = 51, to = 52, spec = Migration51To52Spec::class),",
                   "51 -> 52 auto migration")
    s = s.rstrip("\n") + (
        "\n\n// The recognition history table is gone: the 51 -> 52 auto-migration drops it.\n"
        "@DeleteTable.Entries(\n"
        '  DeleteTable(tableName = "recognition_history"),\n'
        ")\n"
        "class Migration51To52Spec : AutoMigrationSpec\n")
    write(p, s)

    p = os.path.join(root, "core/src/main/kotlin/echo/music/iad1tya/db/DatabaseDao.kt")
    s = read(p)
    s = _drop_lines(s, "import echo.music.iad1tya.db.entities.RecognitionHistory",
                   "RecognitionHistory import")
    s = _drop_region(s,
                     r'  @Transaction\n  @Query\("SELECT \* FROM recognition_history '
                     r'ORDER BY recognizedAt DESC"\)',
                     r'  @Delete fun delete\(recognitionHistory: RecognitionHistory\)',
                     "recognition history queries")
    write(p, s)
    log("recognition", "recognition history table, entity and queries removed")


def strip_launch_warmups(root):
    """Take the launch-time network warm-ups out of Application.onCreate.

    YouTube.searchSuggestions("a") opened a connection and loaded the parsers
    while the first screen was still coming up, and three InetAddress lookups
    resolved YouTube's hosts before anything asked for them. Both only paid a
    cold cost early; nothing at launch needs either. What is left — the settings
    read, the worker schedule, the resolver's own init — is local work.
    """
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/App.kt")
    s = read(p)

    s = _drop_region(s, r'    applicationScope\.launch\(Dispatchers\.IO\) \{\n      try \{\n'
                        r'        java\.net\.InetAddress\.getByName\("music\.youtube\.com"\)',
                     r'      \} catch \(e: Exception\) \{\n        // Ignore\n      \}\n    \}',
                     "InetAddress prefetch block")

    s = _drop_region(s, r'      // The first search of a session opened the connection and loaded its parsers '
                        r'while the user\n',
                     r'launch\(Dispatchers\.IO\) \{ YouTube\.searchSuggestions\("a"\) \}',
                     "searchSuggestions warm-up")

    # InnerTubeXResolver.init stays — it sets up the cipher config the player
    # reads — but it no longer starts the network warm-up two seconds later.
    write(p, s)
    log("launch", "searchSuggestions warm-up and the InetAddress prefetch removed from App.onCreate")

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/utils/InnerTubeXResolver.kt")
    s = read(p)
    s2, n = re.subn(r'\n *scope\.launch \{ warm\(WARM_DELAY_MS\) \}', "", s)
    if n != 1:
        raise RuleError(f"InnerTubeXResolver: warm-up launch matched {n} times")
    write(p, s2)
    log("launch", "InnerTubeXResolver.init no longer starts its player-config warm-up at launch")


def strip_play_lag(root):
    """Songs only: no video loaded or drawn at play, and a lighter first frame.

    Echo plays a track through one audio player. Everything here is a *second*
    player that sat on top of it:

    * **The video.** The player's Video pill opened [PodcastVideoScreen], which
      searched YouTube Music for an official music video of the track
      (`findOfficialMusicVideoId`), resolved its video streams through InnerTube
      and NewPipe (`resolveVideoTracks`) and played them on a second, silent
      ExoPlayer. The provider answers nothing now, the screen builds no player
      and closes itself, the pill says the video is unavailable, and the
      unused background-video composable is gone. Audio playback and the
      audio-version swap never went through any of this and are untouched.
    * **The animated cover (Spotify Canvas).** A looping clip looked up over the
      network for every track, fetched, decoded and drawn on another ExoPlayer
      with a TextureView. Both preference keys that turn it on are forced off at
      the source — the switches cannot turn it back on — and the composable that
      drew the clip builds nothing.
    * **The launch join.** Echo has none: `App.onCreate` reads the settings and
      schedules local work, and no thread is waited on. The check in `verify`
      pins that, so if upstream ever joins a startup thread the run stops here.

    Read-ahead, the lossless/source probe and the sources are deliberately left
    alone.
    """
    # ── the music video: never looked up, never resolved ────────────────
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/podcast/PodcastVideoProvider.kt")
    s = read(p)
    s = _stub_body(s, "  suspend fun findOfficialMusicVideoId(title: String, artist: String): "
                     "String? =", "null", "PodcastVideoProvider.findOfficialMusicVideoId")
    s = _stub_body(s, "  suspend fun resolveVideoTracks(videoId: String): "
                     "List<VideoTrackOption> =", "emptyList()",
                   "PodcastVideoProvider.resolveVideoTracks")
    write(p, s)
    prune_unused_imports(p)
    log("video", "PodcastVideoProvider answers nothing: no music video is searched for and no "
                 "video stream is resolved, so nothing can open a second player")

    p = os.path.join(root,
                     "app/src/main/kotlin/com/music/echo/ui/screens/podcast/PodcastVideoScreen.kt")
    s = read(p)
    s = _drop_fun(s, "private fun buildMediaSource(", "PodcastVideoScreen.buildMediaSource")
    s = _stub_body(s, "fun PodcastVideoScreen(navController: NavController)",
                   "navController.popBackStack()", "PodcastVideoScreen")
    write(p, s)
    prune_unused_imports(p)
    log("video", "the video screen builds no ExoPlayer and no media source: it closes itself and "
                 "playback stays with the audio player")

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/player/Player.kt")
    s = read(p)
    s = _swap_text(s, (
        "                PlayerPillOption.VIDEO -> {\n"
        "                  if (isLocalMedia) {\n"
        "                    Toast.makeText(\n"
        "                        context,\n"
        '                        "Video unavailable for local tracks",\n'
        "                        Toast.LENGTH_SHORT,\n"
        "                      )\n"
        "                      .show()\n"
        "                  } else {\n"
        '                    navController.navigate("podcast_video") { launchSingleTop = true }\n'
        "                  }\n"
        "                }\n"), (
        "                PlayerPillOption.VIDEO -> {\n"
        "                  // Songs only: no video stream is resolved, so there is nothing to\n"
        "                  // play. The audio keeps going.\n"
        '                  Toast.makeText(context, "Video unavailable", Toast.LENGTH_SHORT).show()\n'
        "                }\n"), "the player's Video pill")
    s = _drop_fun(s, "private fun BackgroundVideoView(", "BackgroundVideoView")
    write(p, s)
    log("video", "the Video pill no longer opens the video screen, and the unused background "
                 "video player is deleted")

    # ── the animated cover: off, and the player that drew it is inert ────
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/utils/DataStoreCompose.kt")
    s = read(p)
    s = _swap_text(s, (
        "fun <T> rememberPreference(\n"
        "  key: Preferences.Key<T>,\n"
        "  defaultValue: T,\n"
        "): MutableState<T> {\n"
        "  val context = LocalContext.current\n"), (
        "fun <T> rememberPreference(\n"
        "  key: Preferences.Key<T>,\n"
        "  defaultValue: T,\n"
        "): MutableState<T> {\n"
        "  // The animated cover (Spotify Canvas) is a looping video: looked up over the\n"
        "  // network for every track, fetched, decoded and drawn on a second ExoPlayer.\n"
        "  // It is off for good — the two keys that turn it on read false, and a write is\n"
        "  // dropped, so no switch can turn it back on.\n"
        "  if (key.name == echo.music.iad1tya.constants.CanvasThumbnailAnimationKey.name ||\n"
        "    key.name == echo.music.iad1tya.constants.AlbumCanvasEnabledKey.name\n"
        "  ) {\n"
        "    return remember(key) {\n"
        "      object : MutableState<T> {\n"
        "        override var value: T\n"
        "          get() = false as T\n"
        "          set(_) {}\n"
        "\n"
        "        override fun component1() = value\n"
        "\n"
        "        override fun component2(): (T) -> Unit = { value = it }\n"
        "      }\n"
        "    }\n"
        "  }\n"
        "  val context = LocalContext.current\n"), "rememberPreference canvas keys")
    write(p, s)
    log("canvas", "animated canvas forced off at the source: both keys read false and cannot be "
                  "written, so no clip is looked up and the switch cannot turn it on")

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/player/CanvasArtworkPlayer.kt")
    s = read(p)
    s = _drop_fun(s, "private fun updateTextureTransform(", "updateTextureTransform")
    s = _stub_body(s, (
        "fun CanvasArtworkPlayer(\n"
        "  primaryUrl: String?,\n"
        "  fallbackUrl: String?,\n"
        "  isPlaying: Boolean,\n"
        "  clipStartMs: Long? = null,\n"
        "  clipEndMs: Long? = null,\n"
        "  modifier: Modifier = Modifier,\n"
        ")"), "", "CanvasArtworkPlayer")
    write(p, s)
    prune_unused_imports(p)
    log("canvas", "CanvasArtworkPlayer is empty: no clip is fetched and no second ExoPlayer or "
                  "TextureView is built")


def strip_ai_artwork(root):
    """Drop the last two AI entry points, which carry the biggest images."""
    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/screens/library/LibraryScreen.kt")
    if os.path.exists(p):
        s = read(p)
        n = 0
        for needle, call in (('"Create from Taste"', "Material3SettingsItem("),
                             ("R.drawable.ai_pfp", "androidx.compose.material3.Surface(")):
            s2, k = _drop_call(s, needle, call)
            if k:
                s = s2
                n += 1
        if n:
            write(p, s)
            log("ai", f"removed {n} AI card(s) from the library screen")

    p = os.path.join(root, "app/src/main/kotlin/com/music/echo/MainActivity.kt")
    if os.path.exists(p):
        s = read(p)
        s2, n = re.subn(r"\n *aiHubIconRes = R\.drawable\.ai_pfp,", "", s)
        if n:
            write(p, s2)
            log("ai", f"dropped the AI hub icon from {n} nav bar(s)")


def optimise_images(root):
    """Re-encode heavy PNGs as WebP. Resource names do not change."""
    try:
        from PIL import Image
    except ImportError:
        log("images", "Pillow missing - images left as they are")
        return
    before = after = 0
    for mod in sorted(os.listdir(root)):
        base = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(base):
            continue
        for name in os.listdir(base):
            # loose files at the res root are store-listing art, not resources
            if name.endswith("-web.png") and os.path.isfile(os.path.join(base, name)):
                os.remove(os.path.join(base, name))
        for d in os.listdir(base):
            if not re.match(r"^(drawable|mipmap)", d):
                continue
            folder = os.path.join(base, d)
            if not os.path.isdir(folder):
                continue
            for name in sorted(os.listdir(folder)):
                if not name.lower().endswith(".png"):
                    continue
                src = os.path.join(folder, name)
                size = os.path.getsize(src)
                if size < 100_000:
                    continue
                dst = os.path.splitext(src)[0] + ".webp"
                try:
                    im = Image.open(src)
                    has_alpha = im.mode in ("RGBA", "LA") or \
                        (im.mode == "P" and "transparency" in im.info)
                    im = im.convert("RGBA" if has_alpha else "RGB")
                    if has_alpha and size > 300_000:
                        # big artwork with an alpha channel: lossy keeps the
                        # transparency and cuts far more than lossless does
                        im.save(dst, "WEBP", quality=90, method=6)
                    elif has_alpha:
                        im.save(dst, "WEBP", lossless=True, method=6)
                    else:
                        im.save(dst, "WEBP", quality=92, method=6)
                    if os.path.getsize(dst) < size * 0.9:
                        os.remove(src)
                        before += size
                        after += os.path.getsize(dst)
                    else:
                        os.remove(dst)
                except Exception as e:
                    if os.path.exists(dst):
                        os.remove(dst)
                    log("images", f"left {name} alone ({e.__class__.__name__})")
    if before:
        log("images", f"re-encoded {before/1048576:.1f} MB of PNG as WebP "
                      f"({after/1048576:.1f} MB)")


def subset_fonts(root):
    """Shrink the bundled fonts.

    Two things make them large: thousands of glyphs for scripts this build does
    not ship, and variable-font axes nothing here drives. Pin every axis except
    weight to its own default, then keep the Latin set. Missing glyphs fall back
    to the system font per glyph, so other scripts still render.
    """
    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib import instancer
        from fontTools import subset as ftsubset
    except ImportError:
        log("fonts", "fontTools missing - fonts left at full size")
        return

    before = after = 0
    for mod in sorted(os.listdir(root)):
        d = os.path.join(root, mod, "src", "main", "res", "font")
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not name.lower().endswith((".ttf", ".otf")):
                continue
            src = os.path.join(d, name)
            size = os.path.getsize(src)
            tmp = src + ".tmp"
            try:
                f = TTFont(src)
                if "fvar" in f:
                    pins = {a.axisTag: a.defaultValue
                            for a in f["fvar"].axes if a.axisTag != "wght"}
                    if pins:
                        instancer.instantiateVariableFont(f, pins, inplace=True)
                f.save(tmp)
                ftsubset.main([tmp, "--unicodes=" + FONT_UNICODES,
                               "--layout-features=" + FONT_FEATURES,
                               "--glyph-names", "--output-file=" + tmp + ".sub"])
                os.replace(tmp + ".sub", tmp)
                if os.path.getsize(tmp) < size:
                    os.replace(tmp, src)
                    before += size
                    after += os.path.getsize(src)
                else:
                    os.remove(tmp)
            except Exception as e:  # a font we cannot read stays as it is
                for leftover in (tmp, tmp + ".sub"):
                    if os.path.exists(leftover):
                        os.remove(leftover)
                log("fonts", f"left {name} alone ({e.__class__.__name__})")
    if before:
        log("fonts", f"subset {before/1048576:.1f} MB of fonts down to {after/1024:.0f} KB")


def install_workflow(root):
    """One workflow: build.yml, manual only. Upstream's push/issue/release automation goes."""
    wf = os.path.join(root, ".github/workflows")
    os.makedirs(wf, exist_ok=True)
    dropped = []
    for f in sorted(os.listdir(wf)):
        if f == "build.yml":
            continue
        if f.endswith((".yml", ".yaml")):
            os.remove(os.path.join(wf, f))
            dropped.append(f)
    write(os.path.join(wf, "build.yml"), WORKFLOW)
    log("ci", f"build.yml installed (workflow_dispatch only); removed {len(dropped)} upstream "
              f"workflow(s): {', '.join(dropped) if dropped else 'none'}")


def write_readme(root):
    """Swap upstream's marketing README for the one that describes this build."""
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "README.project.md")
    if not os.path.exists(src):
        raise RuleError("README.project.md is missing next to echolite.py")
    dst = os.path.join(root, "README.md")
    if os.path.exists(dst):
        shutil.move(dst, os.path.join(root, "UPSTREAM-README.md"))
    text = read(src)
    sha = UPSTREAM_SHA
    if not sha:
        try:
            sha = subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                                 capture_output=True, text=True, check=True).stdout.strip()
        except Exception:
            sha = "unknown"
    write(dst, text.replace("{{UPSTREAM_SHA}}", sha))
    delete_path(root, "ECHO-CLEANED.md")
    log("docs", "README.md rewritten for this build (upstream kept as UPSTREAM-README.md)")


def prune_dangling_imports(root):
    """Remove imports whose symbol no longer exists anywhere in the tree.

    Kotlin fails the build on an unresolved import, so deleting a file without
    deleting the imports that pointed at it breaks compilation silently until CI.
    """
    ours = ("echo.music.iad1tya", "com.music.echo")
    kt = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if f.endswith(".kt"):
                kt.append(os.path.join(base, f))

    texts = {p: read(p) for p in kt}
    bodies = {}
    for p, t in texts.items():
        bodies[p] = "\n".join(l for l in t.splitlines() if not l.lstrip().startswith("import "))

    removed = 0
    for p, t in texts.items():
        lines = t.splitlines(keepends=True)
        out, changed = [], False
        for line in lines:
            st = line.strip()
            m = re.match(r"import\s+([\w.]+)$", st)
            if m and m.group(1).startswith(ours) and " as " not in st and "*" not in st:
                name = m.group(1).rsplit(".", 1)[-1]
                # does the name survive anywhere outside import lines?
                if not any(re.search(r"\b" + re.escape(name) + r"\b", b) for b in bodies.values()):
                    removed += 1
                    changed = True
                    continue
            out.append(line)
        if changed:
            write(p, "".join(out))
    if removed:
        log("imports", f"removed {removed} import(s) pointing at deleted code")


def verify(root):
    ok, bad = [], []

    def check(name, cond, detail=""):
        (ok if cond else bad).append(name + (f" - {detail}" if detail and not cond else ""))

    # gradle
    g = read(os.path.join(root, "app/build.gradle.kts"))
    for token in ("gmsImplementation", "onnxruntime", "kuromoji", "tinypinyin",
                  "google-services", "crashlytics", "flavorDimensions", "play-services-cast"):
        check(f"gradle has no '{token}'", token not in g)
    leftover_flavours = []
    for mod in os.listdir(root):
        f = os.path.join(root, mod, "build.gradle.kts")
        if mod != "app" and os.path.exists(f) and "flavorDimensions" in read(f):
            leftover_flavours.append(mod)
    check("no module keeps a flavour dimension", not leftover_flavours,
          str(leftover_flavours))
    check("single arm64 abi filter", 'abiFilters += listOf("arm64-v8a")' in g)
    check("no other abi filter", not re.search(r'abiFilters\.add\("(x86|armeabi|x86_64)', g))
    check("CAST_AVAILABLE constant kept", 'CAST_AVAILABLE' in g)
    check("png crunching on", "isCrunchPngs = true" in g)
    check("applicationId is com.broda.echo", 'applicationId = vivoIslandPackage ?: "com.broda.echo"' in g)

    sc = os.path.join(root, "app/src/main/res/xml/shortcuts.xml")
    if os.path.exists(sc):
        t = read(sc)
        check("shortcuts target the installed package",
              'android:targetPackage="com.broda.echo"' in t)
        check("shortcuts target the real activity class",
              'android:targetClass="echo.music.iad1tya.MainActivity"' in t)
    icon_utils = os.path.join(root, "app/src/main/kotlin/com/music/echo/utils/IconUtils.kt")
    if os.path.exists(icon_utils):
        t = read(icon_utils)
        check("icon switcher uses namespace component names",
              '"echo.music.iad1tya.MainActivityAlias"' in t)

    # resources
    lang_left = []
    dens_left = []
    for mod in os.listdir(root):
        res = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(res):
            continue
        for d in os.listdir(res):
            if d.startswith("values-"):
                first = d[7:].split("-")[0]
                if first.startswith("b+") or not LOCALE_OK.match(first):
                    lang_left.append(f"{mod}/{d}")
            m = re.match(r"^(drawable|mipmap)-(\w+)$", d)
            if m and m.group(2) in DROP_DENSITY:
                dens_left.append(f"{mod}/{d}")
    check("english-only resources", not lang_left, str(lang_left[:5]))
    check("no ldpi/mdpi buckets", not dens_left, str(dens_left[:5]))

    # source
    src = os.path.join(root, "app/src/main/kotlin")
    onnx_imports, leftover = [], []
    for base, _, files in os.walk(root):
        for f in files:
            if not f.endswith(".kt"):
                continue
            p = os.path.join(base, f)
            t = read(p)
            if "ai.onnxruntime" in t:
                onnx_imports.append(os.path.relpath(p, root))
            for sym in ("SileroVocalDetector", "BeatThisTracker(", "StemSeparator"):
                if sym in t:
                    leftover.append(f"{os.path.relpath(p, root)}:{sym}")
    check("no onnxruntime imports", not onnx_imports, str(onnx_imports[:5]))
    onnx_gradle = [m for m in os.listdir(root)
                   if os.path.exists(os.path.join(root, m, "build.gradle.kts"))
                   and re.search(r'[Ii]mplementation\("com\.microsoft\.onnxruntime',
                                 read(os.path.join(root, m, "build.gradle.kts")))]
    check("no module depends on onnxruntime", not onnx_gradle, str(onnx_gradle))
    check("no removed onnx symbols left", not leftover, str(leftover[:5]))

    scr = read(os.path.join(src, "com/music/echo/ui/screens/Screens.kt"))
    check("bottom bar trimmed",
          "listOf(Home, Search, Library)" in scr)

    ma = read(os.path.join(src, "com/music/echo/MainActivity.kt"))
    check("AI hub entry removed", "settings/ai" not in ma)
    nav = read(os.path.join(src, "com/music/echo/ui/screens/NavigationBuilder.kt"))
    check("AI settings route gone", "settings/ai" not in nav)

    man = read(os.path.join(root, "app/src/main/AndroidManifest.xml"))
    for perm in ("RECORD_AUDIO", "ACCESS_FINE_LOCATION", "ACCESS_COARSE_LOCATION"):
        check(f"manifest has no {perm}", perm not in man)
    check("no recognition/listen-together components",
          not re.search(r"(?i)android:name=\"[^\"]*(recognition|listentogether)", man))

    check("flavour source sets gone",
          not os.path.isdir(os.path.join(root, "app/src/gms"))
          and not os.path.isdir(os.path.join(root, "app/src/foss")))
    castbtn = os.path.join(root, "app/src/main/kotlin/com/music/echo/ui/component/CastButton.kt")
    check("CastButton available in main", os.path.exists(castbtn))
    # v2 checks
    foreign = []
    for mod in os.listdir(root):
        base = os.path.join(root, mod, "src", "main", "jniLibs")
        if os.path.isdir(base):
            foreign += [f"{mod}/{a}" for a in os.listdir(base)
                        if a not in ("arm64-v8a",)]
    check("only arm64 native libs", not foreign, str(foreign[:4]))

    lt = os.path.join(root, "app/src/main/kotlin/com/music/echo/listentogether")
    lt_files = sorted(os.listdir(lt)) if os.path.isdir(lt) else []
    check("listen together reduced to stub", lt_files == ["ListenTogetherManager.kt"], str(lt_files))

    hits = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith(".kt"):
                continue
            t = read(os.path.join(base, f))
            for sym in ("ListenTogetherClient", "ListenTogetherServers",
                        "ListenTogetherDialog(", "ListenTogetherScreen("):
                if sym in t:
                    hits.append(f"{f}:{sym}")
    check("no listen-together implementation left", not hits, str(hits[:4]))

    # every member the app reads off the manager must exist on the stub
    stub_path = os.path.join(lt, "ListenTogetherManager.kt")
    if os.path.exists(stub_path):
        stub = read(stub_path)
        members = set(re.findall(r"\b(?:val|var|fun)\s+(\w+)", stub))
        used, missing_members = set(), set()
        for base, _, fs in os.walk(root):
            if "/.git" in base:
                continue
            for f in fs:
                if not f.endswith(".kt"):
                    continue
                for line in read(os.path.join(base, f)).splitlines():
                    if "listenTogetherManager" not in line and "LocalListenTogetherManager" not in line:
                        continue
                    for m in re.finditer(
                            r"(?:listenTogetherManager|LocalListenTogetherManager\.current)\??\.(\w+)",
                            line):
                        used.add(m.group(1))
                    if "let {" in line:
                        for m in re.finditer(r"\bit\.(\w+)", line):
                            used.add(m.group(1))
        used.discard("current")
        # stdlib / flow helpers, not manager members
        used -= {"let", "run", "also", "apply", "takeIf", "takeUnless",
                 "collectAsState", "value", "first", "map", "size", "isNotEmpty"}
        missing_members = {u for u in used if u not in members}
        check("stub covers every manager member used", not missing_members,
              str(sorted(missing_members)))

    dead = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith(".kt"):
                continue
            t = read(os.path.join(base, f))
            if "navigate(Screens.ListenTogether" in t:
                dead.append(f)
    check("no navigation to the removed route", not dead, str(dead[:4]))

    leftovers = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith(".kt"):
                continue
            t = read(os.path.join(base, f))
            if "ListenTogetherViewModel" in t:
                leftovers.append(f"{f}:ViewModel")
            if re.search(r"buildList\s*\{\s*\}", t):
                leftovers.append(f"{f}:empty buildList")
            if re.search(r"@Composable\s*\n\s*@Composable", t):
                leftovers.append(f"{f}:doubled annotation")
    check("no dangling annotations or empty buildList", not leftovers, str(leftovers[:4]))

    wf = os.path.join(root, ".github/workflows")
    wf_files = sorted(os.listdir(wf)) if os.path.isdir(wf) else []
    check("no push-triggered build workflow",
          "android-build.yml" not in wf_files, str(wf_files))
    check("only one workflow file", wf_files == ["build.yml"], str(wf_files))
    bp = os.path.join(wf, "build.yml")
    if os.path.exists(bp):
        w = read(bp)
        check("build.yml never builds on a branch push",
              "workflow_dispatch" in w
              and not re.search(r"push:\s*\n\s*branches:", w, re.M))
    else:
        check("build.yml present", False)

    gh_calls = []
    for rel in ("app/src/main/kotlin/com/music/echo/echomusic/updater/echomusicupdater.kt",
                "app/src/main/kotlin/com/music/echo/ui/screens/settings/UpdateSettings.kt"):
        pth = os.path.join(root, rel)
        if os.path.exists(pth) and "releases/latest" in read(pth):
            gh_calls.append(os.path.basename(rel))
    check("no automatic GitHub release check", not gh_calls, str(gh_calls))
    check("no .onnx assets", not any(
        f.endswith(".onnx") for b, _, fs in os.walk(root) for f in fs))
    check("google-services.json gone",
          not os.path.exists(os.path.join(root, "app/google-services.json")))

    # structural: every Kotlin file still has balanced braces
    unbalanced = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if f.endswith(".kt") and f not in KNOWN_UNBALANCED:
                p = os.path.join(base, f)
                if brace_delta(p) != 0:
                    unbalanced.append(os.path.relpath(p, root))
    check("all kotlin files brace-balanced", not unbalanced, str(unbalanced[:5]))

    # every app resource reference must still resolve (guards icon pruning)
    avail = set()
    for mod in os.listdir(root):
        base = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(base):
            continue
        for d in os.listdir(base):
            p = os.path.join(base, d)
            if os.path.isdir(p) and re.match(r"^(drawable|mipmap|raw|font|xml|anim|color|layout)", d):
                avail.update(os.path.splitext(f)[0] for f in os.listdir(p))
    missing = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith((".kt", ".xml")):
                continue
            t = read(os.path.join(base, f))
            for m in re.finditer(r"(?<!android\.)R\.(drawable|mipmap|raw|font|xml)\.(\w+)", t):
                if m.group(2) not in avail:
                    missing.append(f"{f}:{m.group(2)}")
            for m in re.finditer(r"@(drawable|mipmap|raw|font|xml)/(\w+)", t):
                if m.group(2) not in avail:
                    missing.append(f"{f}:@{m.group(1)}/{m.group(2)}")
    check("every resource reference resolves", not missing, str(missing[:5]))

    font_bytes = 0
    fat_images = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            pth = os.path.join(base, f)
            if "/res/font/" in pth and f.endswith((".ttf", ".otf")):
                font_bytes += os.path.getsize(pth)
            if "/res/" in pth and f.endswith(".png") and os.path.getsize(pth) > 300_000:
                fat_images.append(f"{f}:{os.path.getsize(pth)//1024}K")
    check("fonts subset", font_bytes < 2 * 1024 * 1024, f"{font_bytes//1024}K")
    check("no oversized PNG left", not fat_images, str(fat_images[:4]))

    dangling = []
    all_bodies = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if f.endswith(".kt"):
                t = read(os.path.join(base, f))
                all_bodies.append("\n".join(l for l in t.splitlines()
                                            if not l.lstrip().startswith("import ")))
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith(".kt"):
                continue
            for line in read(os.path.join(base, f)).splitlines():
                st = line.strip()
                m = re.match(r"import\s+([\w.]+)$", st)
                if not m:
                    continue
                full = m.group(1)
                if not full.startswith(("echo.music.iad1tya", "com.music.echo")):
                    continue
                name = full.rsplit(".", 1)[-1]
                if not any(re.search(r"\b" + re.escape(name) + r"\b", b) for b in all_bodies):
                    dangling.append(f"{f}:{name}")
    check("no dangling imports", not dangling, str(dangling[:5]))

    # music recognition: package, screens, widget, tile, module, history table
    rec_hits = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith(".kt"):
                continue
            p2 = os.path.join(base, f)
            t = read(p2)
            for sym in ("com.music.echo.recognition", "echo.music.iad1tya.recognition",
                        "RecognitionScreen", "RecognitionHistory", "MusicRecognitionService",
                        "MusicRecognizerWidget", "MusicRecognizerTileService",
                        "RecognitionLaunchActivity", "RecognitionForegroundService",
                        "ACTION_RECOGNITION", 'navigate("recognition")',
                        'composable("recognition', "shazamkit"):
                if sym in t:
                    rec_hits.append(f"{os.path.relpath(p2, root)}:{sym}")
    check("no recognition screen, route or package left", not rec_hits, str(rec_hits[:4]))
    check("recognition package deleted",
          not os.path.isdir(os.path.join(src, "com/music/echo/recognition"))
          and not os.path.isdir(os.path.join(src, "com/music/echo/ui/screens/recognition")))
    check("no shazamkit module",
          not os.path.isdir(os.path.join(root, "shazamkit"))
          and "shazamkit" not in read(os.path.join(root, "settings.gradle.kts")))
    check("no recognition entry in the nav bars",
          "onMusicRecognitionClick = onMusicRecognitionClick" not in ma)

    # nothing warms the network up at launch
    app_kt = read(os.path.join(src, "com/music/echo/App.kt"))
    warmups = [c for c in ("YouTube.searchSuggestions(", "InetAddress.getByName(") if c in app_kt]
    check("no network work at launch", not warmups, str(warmups))
    itx = os.path.join(src, "com/music/echo/utils/InnerTubeXResolver.kt")
    if os.path.exists(itx):
        check("no launch warm-up in InnerTubeXResolver",
              "warm(WARM_DELAY_MS)" not in read(itx))

    # songs only: no music video is looked up, resolved, drawn or offered
    pvp = os.path.join(src, "com/music/echo/podcast/PodcastVideoProvider.kt")
    if os.path.exists(pvp):
        t = read(pvp)
        check("no music video is looked up for a song",
              "suspend fun findOfficialMusicVideoId(title: String, artist: String): "
              "String? = null" in t)
        check("no video stream is resolved",
              "suspend fun resolveVideoTracks(videoId: String): List<VideoTrackOption> = "
              "emptyList()" in t)
    pvs = os.path.join(src, "com/music/echo/ui/screens/podcast/PodcastVideoScreen.kt")
    if os.path.exists(pvs):
        t = read(pvs)
        check("the video screen builds no player",
              "fun PodcastVideoScreen(navController: NavController) { "
              "navController.popBackStack() }" in t
              and "ExoPlayer" not in t and "MediaItem" not in t)
    plr = os.path.join(src, "com/music/echo/ui/player/Player.kt")
    if os.path.exists(plr):
        t = read(plr)
        check("the Video pill opens no video",
              '"podcast_video"' not in t and "BackgroundVideoView" not in t)

    # the animated cover is a looping video: off, and nothing draws it
    dsc = os.path.join(src, "com/music/echo/utils/DataStoreCompose.kt")
    if os.path.exists(dsc):
        t = read(dsc)
        check("the animated canvas is forced off",
              "key.name == echo.music.iad1tya.constants.CanvasThumbnailAnimationKey.name ||" in t
              and "key.name == echo.music.iad1tya.constants.AlbumCanvasEnabledKey.name" in t
              and "get() = false as T" in t and "set(_) {}" in t)
    cap = os.path.join(src, "com/music/echo/ui/player/CanvasArtworkPlayer.kt")
    if os.path.exists(cap):
        t = read(cap)
        check("no animated cover player is built",
              "ExoPlayer" not in t and "TextureView" not in t
              and "fun CanvasArtworkPlayer(" in t)

    # launch: nothing is waited on before the first frame
    on_create = app_kt.split("override fun onCreate()")[-1].split("private suspend fun")[0]
    waited = [c for c in (".join()", "CountDownLatch", "runBlocking", ".await()")
              if c in on_create]
    check("launch does not wait on a startup thread", not waited, str(waited))

    print()
    for c in ok:
        print(f"  PASS  {c}")
    for c in bad:
        print(f"  FAIL  {c}")
    print(f"\n  {len(ok)} passed, {len(bad)} failed")
    return not bad


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------

def fetch(dest, ref):
    if os.path.isdir(dest):
        shutil.rmtree(dest)
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    cmd = ["git", "clone", "--depth", "1"]
    if ref:
        cmd += ["--branch", ref]
    cmd += [UPSTREAM, dest]
    subprocess.run(cmd, check=True)
    sha = subprocess.run(["git", "-C", dest, "rev-parse", "--short", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    global UPSTREAM_SHA
    UPSTREAM_SHA = sha
    return sha


def strip(root):
    for fn in (strip_gradle_app, strip_module_flavours, set_application_id,
               promote_foss_sourceset,
               strip_foreign_abis, strip_resources, filter_locales,
               strip_manifest, strip_nav, strip_ai_hub, strip_ai_settings, strip_best_part,
               strip_settings_rows, strip_listen_together, strip_music_recognition,
               strip_launch_warmups, strip_onnx, strip_update_check, strip_cjk_romanizer,
               strip_ai_artwork, strip_play_lag,
               prune_unreferenced_icons, optimise_images, subset_fonts, install_workflow, write_readme,
               prune_dangling_imports,
               tidy_whitespace):
        fn(root)


def write_report(root, sha, started):
    lines = ["# Echo Lite - strip report", "",
             f"- upstream commit: `{sha}`",
             f"- generated: {time.strftime('%Y-%m-%d %H:%M:%S')}",
             f"- rules applied: {len(CHANGES)}", "", "## What was removed", ""]
    for rule, detail in CHANGES:
        lines.append(f"- **{rule}** - {detail}")
    lines += ["", "## Build", "",
              "```bash",
              "./gradlew :app:assembleRelease",
              "```", "",
              "Output: `app/build/outputs/apk/release/app-release.apk` (arm64-v8a).",
              "", f"_pipeline runtime: {time.time()-started:.1f}s_"]
    write(os.path.join(root, "ECHOLITE_REPORT.md"), "\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["all", "fetch", "strip", "verify", "build"])
    ap.add_argument("--ref", default=None)
    ap.add_argument("--dest", default="echo-lite")
    a = ap.parse_args()
    started = time.time()
    root = os.path.abspath(a.dest)

    if a.cmd in ("all", "fetch"):
        print(f"fetching {UPSTREAM} ...")
        sha = fetch(root, a.ref)
        print(f"  at {sha}")
    else:
        sha = "local"

    if a.cmd in ("all", "strip"):
        print("stripping ...")
        strip(root)
        write_report(root, sha, started)

    if a.cmd in ("all", "verify"):
        print("verifying ...")
        if not verify(root):
            sys.exit(1)

    if a.cmd == "build":
        subprocess.run(["./gradlew", ":app:assembleRelease"], cwd=root, check=True)


if __name__ == "__main__":
    main()
