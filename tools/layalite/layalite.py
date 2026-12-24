#!/usr/bin/env python3
"""
layalite - realtime strip pipeline for Laya.

Clones upstream, applies the removal rules, verifies, leaves a tree to build.

    python3 layalite.py all            # fetch + strip + verify
    python3 layalite.py all --ref v1.10.1
    python3 layalite.py verify --dest ./x
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

UPSTREAM = "https://github.com/impin2rex/Laya.git"
APP_ID = "com.broda.laya"

CHANGES = []
UPSTREAM_SHA = ""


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


def _skip_literal(s, i):
    q = s[i]
    i += 1
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if q == '"' and s.startswith("${", i):
            i = match_brace(s, i + 1) + 1
            continue
        if s[i] == q:
            return i + 1
        i += 1
    return i


def match_brace(s, i):
    depth, n = 0, len(s)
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


def drop_block(s, pattern, what, occurrence=1):
    hits = list(re.finditer(pattern, s))
    if len(hits) < occurrence:
        raise RuleError(f"anchor not found ({what}): /{pattern}/")
    m = hits[occurrence - 1]
    brace = s.index("{", m.start())
    end = match_brace(s, brace) + 1
    j = end
    while j < len(s) and s[j] in " \t,":
        j += 1
    if j < len(s) and s[j] == "\n":
        j += 1
    start = m.start()
    k = start
    while k > 0 and s[k - 1] in " \t":
        k -= 1
    if k == 0 or s[k - 1] == "\n":
        start = k
    return s[:start] + s[j:]


def sub_once(s, pattern, repl, what, flags=0):
    out, n = re.subn(pattern, repl, s, flags=flags)
    if n != 1:
        raise RuleError(f"expected 1 match for {what}, got {n}")
    return out


def delete_path(root, rel):
    p = os.path.join(root, rel)
    if not os.path.exists(p):
        return False
    shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
    return True


# --------------------------------------------------------------------------
# rules
# --------------------------------------------------------------------------

def strip_settings(root):
    """Phone only: drop the TV, Wear OS and desktop modules from the build."""
    p = os.path.join(root, "settings.gradle.kts")
    s = read(p)
    dropped = []
    for mod in (":desktopUi", ":desktopApp", ":tv", ":wearos"):
        pat = re.compile(r'\n *include\("%s"\)' % re.escape(mod))
        if pat.search(s):
            s = pat.sub("", s)
            dropped.append(mod)
    if dropped:
        write(p, s)
        log("modules", f"removed from the build: {', '.join(dropped)}")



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


def strip_app_gradle(root):
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    orig = s

    # install as com.broda.laya
    s, n = re.subn(r'applicationId = "com\.music\.laya"',
                   f'applicationId = "{APP_ID}"', s)
    if n != 1:
        raise RuleError(f"applicationId anchor matched {n} times")
    s = re.sub(r'\n *applicationId = "com\.dev\.laya"', "", s)

    # one variant: drop the dev/prod dimension
    s = re.sub(r"\n *// applicationId can only be overridden per flavor[^\n]*\n"
               r"(?: *//[^\n]*\n)*", "\n", s)
    s = re.sub(r"\n *flavorDimensions \+= [^\n]*", "", s)
    s = drop_block(s, r"productFlavors\s*\{", "productFlavors")

    # arm64 only: replace the split block with a filter
    s = drop_block(s, r"splits\s*\{", "splits")
    s = sub_once(s, r"(\n *minSdk = \d+\n)",
                 "\\1    ndk { abiFilters += listOf(\"arm64-v8a\") }\n",
                 "minSdk anchor")

    # no keystore in CI: sign the release with the debug key so the APK installs.
    # The line it replaces resolves to null without a keystore, which produces an
    # unsigned APK that cannot be installed.
    s = sub_once(s, r'signingConfig = signingConfigs\.findByName\("release"\)',
                 'signingConfig = signingConfigs.getByName("debug")',
                 "release signing")

    if s != orig:
        write(p, s)
        log("gradle", f"single variant, arm64-v8a only, applicationId {APP_ID}, debug-signed release")


def unlock_dolby(root):
    """Let the Dolby Atmos switch exist on any device, off until the listener turns it on.

    Upstream gates Atmos on a MediaCodecList walk: the source is only offered an
    Atmos rendition when the phone reports an E-AC-3 decoder, and the settings
    row is hidden when it does not. Both go; the listener's own switch stays.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/data/sources/DeviceCodecs.kt")
    s = read(p)
    s = sub_once(
        s,
        r"val playsDolbyAtmos: Boolean\s*\n\s*get\(\) = forced \?: probed \?: "
        r"probe\(\)\.also \{ probed = it \}",
        "val playsDolbyAtmos: Boolean\n        get() = true",
        "playsDolbyAtmos gate")
    write(p, s)
    log("dolby", "device codec probe bypassed - Atmos offered on any device")

    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    s = read(p)
    s = sub_once(s, r"val dolbyAtmosSupported = host\.playsDolbyAtmos",
                 "val dolbyAtmosSupported = true", "settings visibility")
    write(p, s)
    log("dolby", "Atmos switch shown on every device")

    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/AppSettings.kt")
    s = read(p)
    s = sub_once(s, r"val dolbyAtmos = MutableStateFlow\(true\)",
                 "val dolbyAtmos = MutableStateFlow(false)", "atmos default")
    s = sub_once(s, r"prefs\.getBoolean\(KEY_DOLBY_ATMOS, true\)",
                 "prefs.getBoolean(KEY_DOLBY_ATMOS, false)", "atmos persisted default")
    write(p, s)
    log("dolby", "Atmos off by default; the switch is the only thing that turns it on")


def strip_update_check(root):
    """Stop the in-app updater from calling GitHub releases."""
    p = os.path.join(root, "app/src/main/java/com/music/laya/data/AppUpdateChecker.kt")
    if not os.path.exists(p):
        return
    s = read(p)
    head = "suspend fun check() = withContext(Dispatchers.IO) {"
    start = s.find(head)
    if start < 0:
        raise RuleError("update check: check() not found")
    brace = start + len(head) - 1
    end = match_brace(s, brace) + 1
    s = s[:start] + head + " runCatching { } }" + s[end:]
    # the endpoint constant goes with it
    s = re.sub(r"\n *private const val LATEST_RELEASE_URL =\s*\n?\s*"
               r'"https://api\.github\.com[^"]*"\n', "\n", s)
    write(p, s)
    log("updates", "GitHub release check neutralised (no outbound request)")


def _drop_call(s, pattern, what, above_comments=False):
    """Remove one call statement, balanced to its closing paren, with its line.

    The pattern must end at the call's opening paren.
    """
    m = re.search(pattern, s)
    if not m:
        raise RuleError(f"anchor not found ({what}): /{pattern}/")
    if s[m.end() - 1] != "(":
        raise RuleError(f"{what}: pattern must end at the call's (")
    depth, j = 0, m.end() - 1
    while j < len(s):
        c = s[j]
        if c in "\"'":
            j = _skip_literal(s, j)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                break
        j += 1
    else:
        raise RuleError(f"{what}: unbalanced parens")
    end = j + 1
    if end < len(s) and s[end] == "\n":
        end += 1
    start = s.rfind("\n", 0, m.start()) + 1
    if s[start:m.start()].strip() != "":
        start = m.start()
    elif above_comments:
        parts = s[:start].split("\n")
        k = len(parts) - 2
        keep = k
        while keep >= 0 and parts[keep].lstrip().startswith("//"):
            keep -= 1
        if keep < k:
            start = 0 if keep < 0 else len("\n".join(parts[:keep + 1])) + 1
    return s[:start] + s[end:]


def neutralise_launch_work(root):
    """Stop the work that ran on the main thread at every cold start.

    Nothing is deleted: the AI filter, the model downloads, Listen Together, the
    party queue and karaoke's stems all stay in the tree and in the build. Only
    the calls that started them while the first screen was coming up go, so
    launch does no network or disk work.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)

    # The AI blocklist: a network fetch and parse of it on every cold start.
    s = sub_once(s, r"[ \t]*com\.music\.laya\.data\.aifilter\.AiSongs\.warmUp\(\)\n", "",
                 "AiSongs.warmUp call")
    # Karaoke's stem cache: a cache directory wiped at launch.
    s = _drop_call(s, r"com\.music\.laya\.playback\.karaoke\.KaraokeStems\.install\(",
                   "KaraokeStems.install call", above_comments=True)
    # The launcher shortcuts are rewritten on every launch.
    s = sub_once(s, r"(?m)^[ \t]*registerShortcuts\(\)\n", "", "registerShortcuts call")
    # Automix's and karaoke's model downloads, registered at launch.
    s = _drop_call(s, r"com\.music\.laya\.playback\.ModelDownloads\.install\(",
                   "ModelDownloads.install call", above_comments=True)
    # The party queue stash.
    s = sub_once(s, r"[ \t]*com\.music\.laya\.playback\.PartyPersonalQueueStash\.init\(this\)\n", "",
                 "PartyPersonalQueueStash.init call")
    write(p, s)
    log("launch", "startup no longer runs AiSongs.warmUp, ModelDownloads.install, "
                  "KaraokeStems.install, ListenTogether.init, PartyPersonalQueueStash.init or registerShortcuts")

    # Listen Together's init stays: it sets the host the rest of the object reads,
    # so dropping the call made every later use throw. Its network work goes instead.
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/listentogether/ListenTogether.kt")
    if os.path.exists(p):
        t = read(p)
        t = sub_once(t, r"\n[ \t]*startHealthMonitor\(\)", "", "ListenTogether.startHealthMonitor")
        t = sub_once(t, r"\n[ \t]*refreshServerHealth\(showChecking = true\)", "", "ListenTogether.refreshServerHealth")
        t = sub_once(t, r"\n[ \t]*releaseStaleSlot\(code, saved\)", "", "ListenTogether.releaseStaleSlot")
        write(p, t)
        log("launch", "ListenTogether.init no longer probes or releases a slot at launch")

    # And the AI blocklist's warm-up is a no-op for any caller that still asks for it.
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/aifilter/AiSongs.kt")
    if os.path.exists(p):
        s = read(p)
        s = sub_once(s, r"fun warmUp\(\) \{\n[ \t]*scope\.launch \{ runCatching \{ load\(\) \} \}\n[ \t]*\}",
                     "fun warmUp() {\n    }", "AiSongs.warmUp body")
        write(p, s)
        log("launch", "AiSongs.warmUp() is a no-op")


ONNX_BEAT_STUB = '''package com.music.laya.playback.smart

/**
 * Placeholder for the Beat This! model: this build ships no ONNX Runtime, so
 * nothing is inferred. [infer] answers null, which is the answer [BeatTracker]
 * already handles for a model that has not been downloaded — the analysis
 * simply finds no grid and the planner falls back to its own evidence.
 */
internal actual class BeatModel actual constructor(
    private val modelPath: () -> String,
    private val inferenceThreads: () -> Int,
) {
    actual fun infer(pcm: FloatArray): BeatLogits? = null

    actual fun release() = Unit
}
'''

ONNX_VOCAL_STUB = '''package com.music.laya.playback.smart

/**
 * Placeholder for the open-unmix front end: this build ships no ONNX Runtime,
 * so no spectrogram is computed. [available] is false and [compute] returns
 * null, which every caller already reads as "no mask available".
 */
object VocalSpectrogram {
    val available: Boolean get() = false
    val bins: Int get() = 2049
    val sampleRate: Double get() = 44_100.0
    val hop: Int get() = 1024
    val fftSize: Int get() = 4096
    val frameRate: Double get() = sampleRate / hop

    fun compute(left: FloatArray, right: FloatArray, rate: Double = sampleRate): Spectrogram? = null

    data class Spectrogram(val values: FloatArray, val frames: Int, val bins: Int) {
        override fun equals(other: Any?): Boolean =
            this === other || (other is Spectrogram && frames == other.frames &&
                bins == other.bins && values.contentEquals(other.values))

        override fun hashCode(): Int = 31 * (31 * values.contentHashCode() + frames) + bins
    }

    const val CHANNELS = 2
}

/**
 * Placeholder for the vocal tracker: this build ships no ONNX Runtime, so
 * [track] measures nothing and answers null. The transition policy treats an
 * unmeasured instant as neutral, exactly as it does without a model.
 */
class VocalTracker(
    private val modelPath: () -> String,
    private val inferenceThreads: () -> Int,
) {
    fun track(left: FloatArray, right: FloatArray, rate: Double): FloatArray? = null

    fun release() = Unit

    companion object {
        /** The weights this tracker needs, named once for every build that ships them. */
        const val MODEL_ASSET = "vocals_umxhq_int8.onnx"
        /** The model's fixed input width, ~22.8 s, chosen upstream to cover a transition overlap. */
        const val FIXED_FRAMES = 960
    }
}
'''

ONNX_MDX_STUB = '''package com.music.laya.playback.karaoke

import java.io.Closeable

/**
 * Placeholder for the MDX-Net separator: this build ships no ONNX Runtime, so
 * no inference runs. [separate] leaves the vocal silent, which a caller reads
 * as a chunk with nothing separated out of it — the mix is left as it is
 * rather than being broken up.
 */
actual class MdxSeparator actual constructor(
    modelPath: String,
    threads: Int,
    actual val model: MdxModel,
) : ChunkSeparator, Closeable {

    /** Thrown out of [separate] when [abort] cut it short. */
    actual class Aborted actual constructor() : Exception()

    /** Cuts the inference under way short, from any thread; [separate] then throws [Aborted]. */
    actual fun abort() = Unit

    override fun separate(
        left: FloatArray,
        right: FloatArray,
        vocalLeft: FloatArray,
        vocalRight: FloatArray,
    ) {
        vocalLeft.fill(0f)
        vocalRight.fill(0f)
    }

    actual override fun close() = Unit

    actual companion object {
        actual const val SAMPLE_RATE = 44_100
        actual const val HOP = 1_024
        actual const val DIM_T = 256
        actual const val CHUNK = HOP * (DIM_T - 1)
    }
}
'''


def strip_onnx_runtime(root):
    """Drop the ONNX Runtime dependency and stub the three files that called it.

    Automix and karaoke keep their packages, their callers and their call sites;
    what goes is the ~27 MB native runtime. The stubs answer "no model" — null
    logits, no mask, a silent vocal — which is the answer each caller already
    handles for a model that has not been downloaded.
    """
    for mod in ("app", "shared", "desktopApp"):
        f = os.path.join(root, mod, "build.gradle.kts")
        if not os.path.exists(f):
            continue
        t = read(f)
        t2 = re.sub(r"\n[ \t]*[A-Za-z]+\(" + r'"com\.microsoft\.onnxruntime[^\n]*', "", t)
        t2 = re.sub(r"\n[ \t]*val onnxRuntimeVersion = [^\n]*", "", t2)
        if t2 != t:
            write(f, t2)
            log("onnx", f"dropped the onnxruntime dependency from :{mod}")

    base = "shared/src/jvmSharedMain/kotlin/com/music/laya/playback"
    for rel, body in (
        (f"{base}/smart/BeatModel.kt", ONNX_BEAT_STUB),
        (f"{base}/smart/VocalTracker.kt", ONNX_VOCAL_STUB),
        (f"{base}/karaoke/MdxSeparator.kt", ONNX_MDX_STUB),
    ):
        f = os.path.join(root, rel)
        if not os.path.exists(f):
            raise RuleError(f"onnx stub: {rel} is missing")
        write(f, body)
        log("onnx", f"stubbed {rel.split('/')[-1]} (no ai.onnxruntime)")

    # The desktop test opened the beat model with ONNX Runtime directly.
    if delete_path(root, "desktopApp/src/test/kotlin/com/music/laya/desktop/DesktopBeatModelTest.kt"):
        log("onnx", "deleted DesktopBeatModelTest.kt")


def strip_ai_stack(root):
    """Drop ONNX and the two features that need it, plus the AI filter."""
    # the dependency, in every module that declares it
    for mod in ("app", "shared", "desktopApp"):
        f = os.path.join(root, mod, "build.gradle.kts")
        if not os.path.exists(f):
            continue
        t = read(f)
        t2 = re.sub(r'\n *[a-z]*[Ii]mplementation\("com\.microsoft\.onnxruntime[^\n]*', "", t)
        if t2 != t:
            write(f, t2)
            log("ai", f"dropped onnxruntime from :{mod}")

    # Google Play Services (Cast + Wear) and what it drags in (firebase-encoders)
    f = os.path.join(root, "app/build.gradle.kts")
    if os.path.exists(f):
        t = read(f)
        t2 = re.sub(r'\n *[a-z]*[Ii]mplementation\("com\.google\.android\.gms:[^\n]*', "", t)
        if t2 != t:
            write(f, t2)
            log("ai", "dropped play-services (cast, wearable) from :app")

    for rel in (
        "app/src/main/java/com/music/laya/playback/cast",
        "app/src/main/java/com/music/laya/ui/components/CastDialog.kt",
        "app/src/main/java/com/music/laya/wear",
        "shared/src/commonMain/kotlin/com/music/laya/playback/smart",
        "shared/src/commonMain/kotlin/com/music/laya/playback/karaoke",
        "shared/src/commonMain/kotlin/com/music/laya/data/aifilter",
        "shared/src/commonMain/kotlin/com/music/laya/data/listentogether",
    ):
        if delete_path(root, rel):
            log("ai", f"deleted {rel.split('/')[-1]}")


def strip_foreign_abis(root):
    removed = 0
    for mod in os.listdir(root):
        base = os.path.join(root, mod, "src", "main", "jniLibs")
        if not os.path.isdir(base):
            continue
        for abi in os.listdir(base):
            if abi != "arm64-v8a":
                shutil.rmtree(os.path.join(base, abi))
                removed += 1
    if removed:
        log("abi", f"deleted {removed} non-arm64 jniLibs dirs")


KEEP_QUAL = re.compile(
    r"^(en($|-)|night|notnight|v\d+|w\d+dp|h\d+dp|sw\d+dp|land|port|car|watch|round|"
    r"mcc\d+|mnc\d+|ldrtl|small|normal|large|xlarge|long|notlong|anydpi|nodpi|"
    r"tvdpi|ldpi|mdpi|hdpi|xhdpi|xxhdpi|xxxhdpi)$")
DROP_DENSITY = ("ldpi", "mdpi", "tvdpi")
KEEP_DENSITY = ("hdpi", "xhdpi", "xxhdpi", "xxxhdpi")


def strip_resources(root):
    locales = buckets = moved = 0
    for mod in os.listdir(root):
        res = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(res):
            continue
        for d in sorted(os.listdir(res)):
            full = os.path.join(res, d)
            if not os.path.isdir(full):
                continue
            if d.startswith("values-"):
                first = d[7:].split("-")[0]
                if first.startswith("b+") or not KEEP_QUAL.match(first):
                    shutil.rmtree(full)
                    locales += 1
            m = re.match(r"^(drawable|mipmap)-(\w+)$", d)
            if m and m.group(2) in DROP_DENSITY:
                siblings = [f"{m.group(1)}-{k}" for k in KEEP_DENSITY
                            if os.path.isdir(os.path.join(res, f"{m.group(1)}-{k}"))]
                for f in os.listdir(full):
                    src = os.path.join(full, f)
                    if os.path.isdir(src):
                        continue
                    if not any(os.path.exists(os.path.join(res, s, f)) for s in siblings):
                        dst = os.path.join(res, f"{m.group(1)}-hdpi", f)
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.move(src, dst)
                        moved += 1
                shutil.rmtree(full)
                buckets += 1
    if locales:
        log("res", f"removed {locales} non-English resource dirs")
    if buckets:
        log("res", f"removed {buckets} ldpi/mdpi/tvdpi dirs, moved {moved} orphan file(s)")


FONT_UNICODES = ("U+0000-024F,U+02B0-02FF,U+0300-036F,U+1E00-1EFF,U+2000-206F,"
                 "U+20A0-20BF,U+2100-214F,U+2190-21FF,U+25A0-25FF")


def subset_fonts(root):
    try:
        from fontTools.ttLib import TTFont
        from fontTools.varLib import instancer
        from fontTools import subset as ftsubset
    except ImportError:
        log("fonts", "fontTools missing - fonts left at full size")
        return
    before = after = 0
    for base, _, fs in os.walk(root):
        if "/.git" in base or not base.endswith(("res/font", "composeResources/font")):
            continue
        for name in sorted(fs):
            if not name.lower().endswith((".ttf", ".otf")):
                continue
            src = os.path.join(base, name)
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
                               "--layout-features=kern,liga,clig,calt",
                               "--glyph-names", "--output-file=" + tmp + ".sub"])
                os.replace(tmp + ".sub", tmp)
                if os.path.getsize(tmp) < size:
                    os.replace(tmp, src)
                    before += size
                    after += os.path.getsize(src)
                else:
                    os.remove(tmp)
            except Exception as e:
                for leftover in (tmp, tmp + ".sub"):
                    if os.path.exists(leftover):
                        os.remove(leftover)
                log("fonts", f"left {name} alone ({e.__class__.__name__})")
    if before:
        log("fonts", f"subset {before/1048576:.1f} MB of fonts down to {after/1024:.0f} KB")


def optimise_images(root):
    try:
        from PIL import Image
    except ImportError:
        log("images", "Pillow missing - images left as they are")
        return
    before = after = 0
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for name in fs:
            if not name.lower().endswith(".png"):
                continue
            src = os.path.join(base, name)
            size = os.path.getsize(src)
            if size < 100_000:
                continue
            dst = os.path.splitext(src)[0] + ".webp"
            try:
                im = Image.open(src)
                alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
                im = im.convert("RGBA" if alpha else "RGB")
                if alpha and size > 300_000:
                    im.save(dst, "WEBP", quality=90, method=6)
                elif alpha:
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


WORKFLOW = '''name: Build Laya APK

# A laya-v* tag starts a build. A scheduled run looks for a new upstream release
# first and only builds when there is one. Ordinary commits never start anything.
on:
  push:
    tags:
      - "laya-v*"
  schedule:
    - cron: "0 4 * * *"
  workflow_dispatch:
    inputs:
      upstream_ref:
        description: "Upstream tag, branch or SHA (blank = latest main)"
        required: false
        default: ""

permissions:
  contents: write

env:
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
          if [ -n "${{ inputs.upstream_ref }}" ]; then
            echo "build=true" >> "$GITHUB_OUTPUT"
            echo "ref=${{ inputs.upstream_ref }}" >> "$GITHUB_OUTPUT"
            echo "tag=laya-${{ inputs.upstream_ref }}" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          # Newest upstream release that is an app version (skips tags like models-v1).
          TAG=$(gh api repos/impin2rex/Laya/releases --jq \\
            '[.[] | select(.tag_name | test("^v?[0-9]"))][0].tag_name')
          if [ -z "$TAG" ]; then echo "no upstream release found"; exit 1; fi
          VER="${TAG#v}"
          REL="laya-v$VER"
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
    timeout-minutes: 120

    steps:
      - name: Check out the recipe
        uses: actions/checkout@v4

      - name: JDK 21
        uses: actions/setup-java@v4
        with:
          java-version: '21'
          distribution: temurin

      - name: Install SDK, NDK and CMake
        # Laya compiles C++ through externalNativeBuild, so the NDK is required.
        run: |
          SDKMANAGER="$ANDROID_SDK_ROOT/cmdline-tools/latest/bin/sdkmanager"
          [ -x "$SDKMANAGER" ] || SDKMANAGER="$(command -v sdkmanager)"
          yes | "$SDKMANAGER" --licenses > /dev/null 2>&1 || true
          "$SDKMANAGER" "platform-tools" "platforms;android-37" "build-tools;37.0.0" > /dev/null 2>&1 || true
          "$SDKMANAGER" "ndk;28.2.13676358" "cmake;3.22.1" > /dev/null 2>&1 || true
          echo "ndk:"; ls "$ANDROID_SDK_ROOT/ndk" 2>/dev/null || true

      - name: Gradle cache
        uses: actions/cache@v4
        with:
          path: |
            ~/.gradle/caches
            ~/.gradle/wrapper
          key: laya-gradle-${{ hashFiles('tools/layalite/layalite.py') }}
          restore-keys: laya-gradle-

      - name: Python deps for the strip rules
        run: pip install --quiet fonttools pillow

      - name: Fetch upstream, strip it, check it
        run: |
          python3 tools/layalite/layalite.py all --dest "$UPSTREAM_DIR" --ref "${{ needs.check.outputs.ref }}"

      - name: Make a debug keystore
        run: |
          mkdir -p "$HOME/.android"
          keytool -genkeypair \\
            -keystore "$HOME/.android/debug.keystore" \\
            -storepass android -alias androiddebugkey -keypass android \\
            -dname "CN=Android Debug,O=Android,C=US" -keyalg RSA -validity 10000

      - name: Build
        env:
          # the build-time addon that upstream's own CI seeds from repo secrets
          NIGHTLY_URL: ${{ secrets.NIGHTLY_URL }}
          NIGHTLY_TOKEN: ${{ secrets.NIGHTLY_TOKEN }}
          NIGHTLY_UA: ${{ secrets.NIGHTLY_UA }}
        run: |
          cd "$UPSTREAM_DIR"
          chmod +x gradlew
          ./gradlew :app:assembleRelease --no-daemon --stacktrace

      - name: Show what came out
        if: always()
        run: |
          find "$UPSTREAM_DIR/app/build/outputs" -name "*.apk" -exec ls -lh {} \\; || true

      - name: Upload the APK
        if: success()
        uses: actions/upload-artifact@v4
        with:
          name: laya-cleaned-arm64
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
          OUT="laya-cleaned-${TAG}-arm64.apk"
          cp "$APK" "$OUT"
          gh release view "$TAG" > /dev/null 2>&1 || \\
            gh release create "$TAG" --title "Laya Cleaned ${TAG}" \\
              --notes "Built from upstream ${{ needs.check.outputs.ref }}."
          gh release upload "$TAG" "$OUT" --clobber
          gh release edit "$TAG" --draft=false > /dev/null 2>&1 || true

      - name: Upload the strip report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: laya-strip-report
          path: ${{ env.UPSTREAM_DIR }}/LAYALITE_REPORT.md
          if-no-files-found: ignore
          retention-days: 14
'''


def install_workflow(root):
    wf = os.path.join(root, ".github/workflows")
    os.makedirs(wf, exist_ok=True)
    write(os.path.join(wf, "build-laya.yml"), WORKFLOW)
    log("ci", "build-laya.yml installed (laya-v* tags or manual)")


def write_report(root, sha, started):
    lines = ["# Laya Lite - strip report", "",
             f"- upstream commit: `{sha}`",
             f"- generated: {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
    for rule, detail in CHANGES:
        lines.append(f"- **{rule}** - {detail}")
    write(os.path.join(root, "LAYALITE_REPORT.md"), "\n".join(lines) + "\n")


# --------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------

def verify(root):
    ok, bad = [], []

    def check(name, cond, detail=""):
        (ok if cond else bad).append(name + (f" - {detail}" if detail and not cond else ""))

    g = read(os.path.join(root, "app/build.gradle.kts"))
    check("applicationId is com.broda.laya", f'applicationId = "{APP_ID}"' in g)
    check("no flavour dimension",
          "flavorDimensions" not in g and not re.search(r"productFlavors\s*\{", g))
    check("single arm64 abi filter", 'abiFilters += listOf("arm64-v8a")' in g)
    check("no abi splits", "isUniversalApk" not in g)
    check("release is signed", 'signingConfig = signingConfigs.getByName("debug")' in g)

    st = read(os.path.join(root, "settings.gradle.kts"))
    gone = [m for m in (":tv", ":wearos", ":desktopApp", ":desktopUi") if f'include("{m}")' in st]
    check("phone modules only", not gone, str(gone))

    abis, locales, buckets = set(), [], []
    for mod in os.listdir(root):
        jl = os.path.join(root, mod, "src", "main", "jniLibs")
        if os.path.isdir(jl):
            abis.update(os.listdir(jl))
        res = os.path.join(root, mod, "src", "main", "res")
        if not os.path.isdir(res):
            continue
        for d in os.listdir(res):
            if d.startswith("values-"):
                first = d[7:].split("-")[0]
                if first.startswith("b+") or not KEEP_QUAL.match(first):
                    locales.append(f"{mod}/{d}")
            m = re.match(r"^(drawable|mipmap)-(\w+)$", d)
            if m and m.group(2) in DROP_DENSITY:
                buckets.append(f"{mod}/{d}")
    check("only arm64 native libs", abis == {"arm64-v8a"}, str(sorted(abis)))
    check("english-only resources", not locales, str(locales[:4]))
    check("no ldpi/mdpi buckets", not buckets, str(buckets[:4]))

    wf = os.path.join(root, ".github/workflows")
    check("build-laya.yml present", os.path.exists(os.path.join(wf, "build-laya.yml")))

    gh_calls = []
    for sub in ("app/src", "shared/src", "sharedUi/src"):
        base = os.path.join(root, sub)
        for b, _, fs in os.walk(base):
            for f in fs:
                if f.endswith(".kt") and "api.github.com/repos/impin2rex" in read(os.path.join(b, f)):
                    gh_calls.append(f)
    check("no GitHub release check", not gh_calls, str(gh_calls[:4]))

    dc = os.path.join(root, "app/src/main/java/com/music/laya/data/sources/DeviceCodecs.kt")
    if os.path.exists(dc):
        t = read(dc)
        check("dolby not gated on the device", "get() = true" in t and "probe()" not in t.split("playsDolbyAtmos")[1][:200])
    ss = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    if os.path.exists(ss):
        check("dolby switch always shown", "val dolbyAtmosSupported = true" in read(ss))

    onnx_deps = [mod for mod in ("app", "shared", "desktopApp")
                 if os.path.exists(os.path.join(root, mod, "build.gradle.kts"))
                 and "com.microsoft.onnxruntime" in read(os.path.join(root, mod, "build.gradle.kts"))]
    check("no onnxruntime dependency", not onnx_deps, str(onnx_deps))

    onnx_imports = []
    for sub in ("app/src", "shared/src", "sharedUi/src", "desktopApp/src"):
        for b, _, fs in os.walk(os.path.join(root, sub)):
            for f in fs:
                if f.endswith(".kt") and b"ai.onnxruntime" in open(os.path.join(b, f), "rb").read():
                    onnx_imports.append(f)
    check("nothing imports ai.onnxruntime", not onnx_imports, str(onnx_imports[:4]))

    for rel in ("shared/src/jvmSharedMain/kotlin/com/music/laya/playback/smart/BeatModel.kt",
                "shared/src/jvmSharedMain/kotlin/com/music/laya/playback/smart/VocalTracker.kt",
                "shared/src/jvmSharedMain/kotlin/com/music/laya/playback/karaoke/MdxSeparator.kt"):
        f = os.path.join(root, rel)
        check(f"{os.path.basename(rel)} stubbed", os.path.exists(f) and "ai.onnxruntime" not in read(f))

    la = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    if os.path.exists(la):
        t = read(la)
        launch = [c for c in ("AiSongs.warmUp()", "ModelDownloads.install(", "KaraokeStems.install(",
                              "PartyPersonalQueueStash.init(this)")
                  if c in t]
        if re.search(r"(?m)^[ \t]*registerShortcuts\(\)[ \t]*$", t):
            launch.append("registerShortcuts()")
        check("no network or model work at launch", not launch, str(launch))

    ai = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/aifilter/AiSongs.kt")
    if os.path.exists(ai):
        check("AiSongs.warmUp is a no-op", "fun warmUp() {\n    }" in read(ai))

    lt = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/listentogether/ListenTogether.kt")
    if os.path.exists(lt):
        t = read(lt)
        check("ListenTogether.init is inert", "startHealthMonitor()" not in t.split("fun init(")[1][:1200]
              and "refreshServerHealth(showChecking = true)" not in t.split("fun init(")[1][:1200])

    print()
    for c in ok:
        print(f"  PASS  {c}")
    for c in bad:
        print(f"  FAIL  {c}")
    print(f"\n  {len(ok)} passed, {len(bad)} failed")
    return not bad


def fetch(dest, ref):
    if os.path.isdir(dest):
        shutil.rmtree(dest)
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
    for fn in (strip_settings, strip_app_gradle, unlock_dolby, strip_update_check,
               neutralise_launch_work, strip_onnx_runtime,
               strip_foreign_abis, strip_resources, filter_locales,
               optimise_images, subset_fonts, install_workflow):
        fn(root)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["all", "fetch", "strip", "verify"])
    ap.add_argument("--ref", default=None)
    ap.add_argument("--dest", default="laya-lite")
    a = ap.parse_args()
    started = time.time()
    root = os.path.abspath(a.dest)

    sha = "local"
    if a.cmd in ("all", "fetch"):
        print(f"fetching {UPSTREAM} ...")
        sha = fetch(root, a.ref)
        print(f"  at {sha}")

    if a.cmd in ("all", "strip"):
        print("stripping ...")
        strip(root)
        write_report(root, sha, started)

    if a.cmd in ("all", "verify"):
        print("verifying ...")
        if not verify(root):
            sys.exit(1)


if __name__ == "__main__":
    main()
