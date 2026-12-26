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

# The narrow baseline profile, rule for rule: the app's own package and nothing
# else. See strip_baseline_profile below for why the two other rules upstream
# ships are not here, for what builds 10 and 11 did instead, and for why build
# 17 drops the S (startup) flag build 16 carried: hot only, HL.
NARROW_BASELINE_RULES = [
    "HLcom/music/laya/**->**(**)**",
]

# Upstream's app/src/main/baseline-prof.txt, rule for rule. Kept as the thing
# the narrow profile is measured against: the verify checks assert the shipped
# file is strictly narrower than this, not equal to it.
UPSTREAM_BASELINE_RULES = [
    "HSPLcom/music/laya/**->**(**)**",
    "HSPLcom/my/kizzy/**->**(**)**",
    "Lcom/music/laya/**;",
]

CHANGES = []
UPSTREAM_SHA = ""


def log(rule, detail):
    CHANGES.append((rule, detail))
    print(f"  [{rule}] {detail}")


class RuleError(Exception):
    pass


def read(p):
    """Read a file a rule expects to be there.

    A rule that reads a file upstream has renamed or moved used to die on a bare
    FileNotFoundError from somewhere in the middle of the pipeline. It is the same
    failure, said plainly: the anchor is gone and the rule has to be re-audited.
    """
    try:
        with open(p, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        raise RuleError(f"expected file not found (upstream moved or renamed it?): {p}")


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


def delete_required(root, rel, what):
    """Delete something a rule has to remove; a missing one means upstream moved it.

    `if delete_path(...)` alone turns a rename upstream into a silent no-op, and
    the verify check that looks for the file is gone with it.
    """
    if not delete_path(root, rel):
        raise RuleError(f"{what}: expected {rel} to exist (upstream moved or renamed it?)")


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
        n = len(pat.findall(s))
        if n != 1:
            raise RuleError(f"settings.gradle.kts: expected 1 include(\"{mod}\"), found {n}")
        s = pat.sub("", s)
        dropped.append(mod)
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
        raise RuleError("app/build.gradle.kts already has a localeFilters entry: upstream "
                        "added one, so this rule has to be re-audited")
    s2, n = re.subn(r"(\n *compileSdk = \d+\n)",
                    r'\1    androidResources { localeFilters += listOf("en") }\n', s)
    if n != 1:
        raise RuleError(f"compileSdk anchor for the locale filter matched {n} times, expected 1")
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
    s = sub_once(s, r'\n *applicationId = "com\.dev\.laya"', "",
                 "the dev flavor's applicationId")

    # one variant: drop the dev/prod dimension
    s = sub_once(s, r"\n *// applicationId can only be overridden per flavor[^\n]*\n"
                    r"(?: *//[^\n]*\n)*", "\n", "the flavor comment block")
    s = sub_once(s, r"\n *flavorDimensions \+= [^\n]*", "", "flavorDimensions")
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


# --------------------------------------------------------------------------
# baseline profile
# --------------------------------------------------------------------------

def strip_baseline_profile(root):
    """Write the narrow baseline profile: the app's own package, and nothing else.

    A baseline profile rule is `[flags][class descriptor]->[method signature]`,
    where the signature carries its return type: `->name(params)return`. The
    class descriptor starts with `L`, so a method rule's flags run straight into
    it — `HLcom/music/laya/**->**(**)**` is the `H` flag, then the descriptor
    `Lcom/music/laya/**;` with its method wildcard `**(**)**`. Upstream's own
    rule is that same line with `S` and `P` on it
    (`HSPLcom/music/laya/**->**(**)**`), and it does match: the profile in the
    build-15 APK carries 13,031 hot methods from `com/music/laya`.

    Build 17 is the last profile experiment, and what it changes is the flags,
    not the classes. Build 16 wrote `HSPLcom/music/laya/**->**(**)**` — hot,
    startup and post-startup over the app's own package — and a trace of it
    showed no gain over build 15: total app CPU 23.91 s against 19.02 s, Jit
    thread pool 10.60 s against 10.43 s, main thread 6.80 s against 5.74 s. The
    decode of that APK also showed where the cost is: the `S` flag is what makes
    AGP derive the startup-class set (the class rule barely mattered), and every
    class in that set is preloaded before the first frame. So build 17 drops
    `S`: `H` only, the app's own package's hot methods and no startup-class
    preload. If it does not measure better than build 15, the profile stays at
    whichever of the two the user prefers.

    What this rule does NOT do is repeat build 11. Build 10 rewrote the file
    into wildcard rules over two dozen packages — Compose, Media3, coroutines,
    serialization, Ktor/OkHttp/okio, the Kotlin stdlib, Coil — and build 11
    fixed the return-type wildcard so those rules actually matched a method.
    Build 11 then measured worse than build 9 on the same trace (total app CPU
    30.49 s against 26.90 s, Jit thread pool 9.16 s against 8.91 s, main thread
    7.88 s against 6.82 s, RenderThread 2.74 s against 1.96 s): AOT compiling
    whole libraries made a bigger, colder code image to fault in than the launch
    itself was hot. Libraries already ship their own profiles and AGP merges
    them, so wildcarding them here bought nothing and cost that. So the narrow
    profile is the app's own package only.

    Two lines of upstream's file are dropped on purpose:

    * `HSPLcom/my/kizzy/**->**(**)**`. Kizzy is the Discord RPC client. It is
      constructed in PlaybackService only when a Discord token is configured
      (DiscordRPC.kt, `DiscordRPC(this@PlaybackService, token)` in the
      PlaybackService token collector), which is a settings screen and a
      playback start, not the cold-launch path. Its 491 methods stay
      JIT-compiled until the listener turns Discord presence on.
    * `Lcom/music/laya/**;`. A class rule says "load and pre-allocate this class
      at startup"; as a wildcard over the app's package it asks ART to preload
      all 2,340 of the app's own classes before the first frame, which is the
      opposite of narrow. The method rule above is what makes the launch's own
      code AOT-compiled; the class rule only adds startup work.

    InnerTubeX (`com/metrolist/innertubex`) is not here either: it does not
    warm up at launch (see the verify check "InnerTubeX does not warm up at
    launch"), and its 6,634 methods are in none of the shipped profiles.
    """
    p = os.path.join(root, "app/src/main/baseline-prof.txt")
    if not os.path.exists(p):
        raise RuleError("app/src/main/baseline-prof.txt is missing")
    head = """\
# Laya Cleaned's baseline profile: the app's own code, and nothing else.
#
# One wildcard rule over com/music/laya. A rule is
# `[flags]Lclass;->name(params)return`, and the trailing `**` is the return
# type, so this matches every method of every class in the app's package. The
# flag is H (hot) alone: build 17 drops the S (startup) and P (post-startup)
# flags build 16 carried, because S is what makes AGP derive a startup-class
# set to preload before the first frame.
#
# Only the app's package: Compose, Media3, coroutines, OkHttp/Ktor, Coil and
# the Kotlin stdlib ship their own profiles and AGP merges them in, so a
# wildcard over them here would only add ahead-of-time work — build 11 did
# exactly that and measured slower than the build before it.
#
# Not Kizzy (Discord RPC, built when a token is configured in the player) and
# not InnerTubeX (it does not warm up at launch). No class rule either: a
# class rule preloads at startup, and the whole app's package is not the
# startup path.
"""
    write(p, head + "\n".join(NARROW_BASELINE_RULES) + "\n")
    log("profile", "the baseline profile is the app's own package only: one rule, "
                   "hot only (HL: no S, no startup-class preload), no library "
                   "wildcards, no Kizzy, no startup class rule")


def strip_liquid_glass(root):
    """Liquid glass is off for good, the way the animated cover is.

    `AppSettings.liquidGlass` defaults to true, and on Android 12+ that puts a
    backdrop capture, a blur and a lens pass behind the floating nav bar and
    the top bar on every frame. Nothing here needs the effect, so it is pinned
    off at the source: the flow defaults to false, the stored value is ignored
    when the preferences load, and `setLiquidGlass` cannot turn it on.

    The setting's key, its row in the settings sheet, its strings and the
    composables stay — the row simply shows as unavailable, as it already does
    on Android 11, and the screen still opens.
    """
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/"
                           "AppSettings.kt")
    s = read(p)
    s = _swap_text(s, "val liquidGlass = MutableStateFlow(true)",
                   "val liquidGlass = MutableStateFlow(false)", "liquidGlass default")
    s = _swap_text(s, "liquidGlass.value = prefs.getBoolean(KEY_LIQUID_GLASS, true)",
                   "liquidGlass.value = false", "liquidGlass load")
    s = _swap_text(s, (
        "    fun setLiquidGlass(value: Boolean) {\n"
        "        liquidGlass.value = value\n"
        "        prefs.edit().putBoolean(KEY_LIQUID_GLASS, value).apply()\n"
        "    }\n"), (
        "    fun setLiquidGlass(value: Boolean) {\n"
        "        // Off for good: the glass is a backdrop capture, a blur and a lens\n"
        "        // pass on every frame the bar is on screen.\n"
        "        liquidGlass.value = false\n"
        "    }\n"), "setLiquidGlass")
    write(p, s)
    log("glass", "liquid glass forced off at the source: no backdrop capture, no blur, "
                 "and the switch cannot turn it back on")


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
    s = read(p)
    head = "suspend fun check() = withContext(Dispatchers.IO) {"
    start = s.find(head)
    if start < 0:
        raise RuleError("update check: check() not found")
    brace = start + len(head) - 1
    end = match_brace(s, brace) + 1
    s = s[:start] + head + " runCatching { } }" + s[end:]
    # the endpoint constant goes with it
    s = sub_once(s, r"\n *private const val LATEST_RELEASE_URL =\s*\n?\s*"
                    r'"https://api\.github\.com[^"]*"\n', "\n", "the releases endpoint constant")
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
    t = read(p)
    t = sub_once(t, r"\n[ \t]*startHealthMonitor\(\)", "", "ListenTogether.startHealthMonitor")
    t = sub_once(t, r"\n[ \t]*refreshServerHealth\(showChecking = true\)", "", "ListenTogether.refreshServerHealth")
    t = sub_once(t, r"\n[ \t]*releaseStaleSlot\(code, saved\)", "", "ListenTogether.releaseStaleSlot")
    write(p, t)
    log("launch", "ListenTogether.init no longer probes or releases a slot at launch")

    # And the AI blocklist's warm-up is a no-op for any caller that still asks for it.
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/aifilter/AiSongs.kt")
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
        t = read(f)
        t2, n = re.subn(r"\n[ \t]*[A-Za-z]+\(" + r'"com\.microsoft\.onnxruntime[^\n]*', "", t)
        if n == 0:
            raise RuleError(f"onnx: no onnxruntime dependency found in :{mod}")
        t2 = sub_once(t2, r"\n[ \t]*val onnxRuntimeVersion = [^\n]*", "",
                      f"onnxRuntimeVersion in :{mod}") \
            if "onnxRuntimeVersion" in t2 else t2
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
    delete_required(root, "desktopApp/src/test/kotlin/com/music/laya/desktop/DesktopBeatModelTest.kt",
                    "onnx")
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


# --------------------------------------------------------------------------
# v3 rules: music recognition, UI entry points of the stripped features,
# the AI blocklist on the play path, Compose resource locales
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
    n = s.count(text)
    if n != 1:
        raise RuleError(f"{what}: anchor matched {n} times")
    return s.replace(text, repl, 1)


def _drop_decl(s, signature, what):
    """Delete one declaration with its KDoc/annotations and its body."""
    i = s.find(signature)
    if i < 0:
        raise RuleError(f"{what}: not found: {signature!r}")
    if s.count(signature) != 1:
        raise RuleError(f"{what}: matched {s.count(signature)} times")
    start = s.rfind("\n", 0, i) + 1
    while start > 0:
        prev = s.rfind("\n", 0, start - 1) + 1
        line = s[prev:start].strip()
        if line.startswith("*/"):
            start = s.rfind("\n", 0, s.rfind("/*", 0, start)) + 1
            continue
        if line.startswith("@") or line.startswith("//"):
            start = prev
            continue
        break
    brace = s.index("{", i)
    end = match_brace(s, brace) + 1
    if s[end:end + 1] == "\n":
        end += 1
    return s[:start] + s[end:]


def _blank_body(s, signature, body, what):
    """Replace the body of one function with `body`.

    `signature` is the exact text of the declaration up to its opening brace,
    or — for an expression body — up to and including the '='.
    """
    i = s.find(signature)
    if i < 0:
        raise RuleError(f"{what}: signature not found: {signature!r}")
    if s.count(signature) != 1:
        raise RuleError(f"{what}: signature matched {s.count(signature)} times")
    j = i + len(signature)
    if signature.rstrip().endswith("="):
        nl = s.find("\n", j)
        nl = len(s) if nl < 0 else nl
        if "{" in s[j:nl]:
            end = match_brace(s, s.index("{", j)) + 1
        else:
            end = nl
        return s[:i] + signature + " " + body + s[end:]
    brace = s.index("{", j)
    close = match_brace(s, brace)
    return s[:i] + signature + " { " + body + " }" + s[close + 1:]


def strip_music_recognition(root):
    """Remove music recognition: the Shazam package, its screen, its tile, its routes.

    Nothing the player needs is touched. The playback source type stays (a queue
    entry can still say where a track came from); only the page behind it goes.
    The watch bridge stays too — it keeps playback and the queue — with its
    recognition side dropped.
    """
    for rel in (
        "shared/src/commonMain/kotlin/com/music/laya/data/recognition",
        "shared/src/androidMain/kotlin/com/music/laya/data/recognition",
        "shared/src/jvmMain/kotlin/com/music/laya/data/recognition",
        "shared/src/jvmTest/kotlin/com/music/laya/data/recognition",
        "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/RecognitionScreen.kt",
        "app/src/main/java/com/music/laya/recognition",
        "app/src/main/res/drawable/ic_shortcut_recognize.xml",
        "app/src/main/res/drawable/ic_shortcut_recognize_foreground.xml",
    ):
        delete_required(root, rel, "recognition")
        log("recognition", f"deleted {rel.split('/')[-1]}")
    log("recognition", "Shazam client, signature generator, microphone capture and screen deleted")

    # The route itself.
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/navigation/AppNavigator.kt")
    s = read(p)
    s = _drop_lines(s, "data object Recognize : AppRoute", "AppRoute.Recognize")
    write(p, s)

    # MainActivity: the deep link, the notification/tile hook, the page, the two buttons.
    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _drop_lines(s, "com.music.laya.recognition.RecognitionLink.consume(intent)",
                    "RecognitionLink.consume", count=2)
    s = _drop_text(s, (
        "    // A recognition notification, or the tile asking for the microphone.\n"
        "    val openRecognitionRequested by com.music.laya.recognition.RecognitionLink.pending"
        ".collectAsStateWithLifecycle()\n"
        "    LaunchedEffect(openRecognitionRequested) {\n"
        "        if (openRecognitionRequested) {\n"
        "            dismissPlayer()\n"
        "            navigator.push(AppRoute.Recognize)\n"
        "            com.music.laya.recognition.RecognitionLink.handled()\n"
        "        }\n"
        "    }\n"), "openRecognitionRequested block")
    s = _drop_lines(s, "val recognitionLabel = stringResource(R.string.recognize_title)",
                    "recognitionLabel")
    s = _drop_lines(s, "val startListening: () -> Unit = { com.music.laya.recognition.listen(",
                    "startListening")
    s = _swap_text(s, "PlaybackSourceType.RECOGNITION -> navigator.push(AppRoute.Recognize)",
                   "PlaybackSourceType.RECOGNITION -> Unit", "PlaybackSourceType.RECOGNITION")
    s = _drop_text(s, (
        "                            } else if (pageRoute == AppRoute.Recognize) {\n"
        "                                com.music.laya.ui.screens.RecognitionScreen(\n"
        "                                    onListen = startListening,\n"
        "                                    onPlay = { song ->\n"
        "                                        playRadio(song, QueueSource(recognitionLabel, "
        "PlaybackSourceType.RECOGNITION, song.videoId))\n"
        "                                    },\n"
        "                                    contentPadding = listPadding,\n"
        "                                    shortcut = com.music.laya.ui.screens.RecognitionShortcut"
        ".QUICK_SETTINGS\n"
        "                                        .takeIf { com.music.laya.recognition.canOfferTile },\n"
        "                                    onAddShortcut = { com.music.laya.recognition.offerTile"
        "(context) },\n"
        "                                )\n"), "RecognitionScreen page branch")
    s = _drop_lines(s, "AppRoute.Recognize -> recognitionLabel", "recognize page title")
    s = _drop_text(s, (
        "                                    IconButton(onClick = { navigator.push(AppRoute"
        ".Recognize) }) {\n"
        "                                        Icon(\n"
        "                                            com.music.laya.ui.screens.RecognitionIcon,\n"
        "                                            contentDescription = recognitionLabel,\n"
        "                                            tint = MaterialTheme.colorScheme"
        ".onSurfaceVariant,\n"
        "                                        )\n"
        "                                    }\n"), "search-bar recognition button")
    write(p, s)
    log("recognition", "route, page, search-bar button, notification hook and deep link removed")

    # The watch bridge keeps playback and the queue; its recognition half goes.
    p = os.path.join(root, "app/src/main/java/com/music/laya/wear/WearBridge.kt")
    s = read(p)
    for imp in (
        "import com.music.laya.data.recognition.MusicRecognizer",
        "import com.music.laya.data.recognition.RECOGNITION_SAMPLE_RATE",
        "import com.music.laya.data.recognition.RecognitionHistory",
        "import com.music.laya.data.recognition.RecognitionState",
        "import com.music.laya.data.recognition.findOnLaya",
    ):
        s = _drop_lines(s, imp, imp)
    s = drop_block(s, r"P\.CMD_PLAY_RECOGNIZED ->\s*\{", "watch play-recognized command")
    s = drop_block(s, r"if \(channel\.path == P\.PATH_RECOGNIZE\)\s*\{",
                   "watch recognition channel")
    s = _drop_decl(s, "internal object WatchRecognition {", "WatchRecognition")
    write(p, s)
    log("recognition", "watch bridge: recognition object, its channel and its command removed")

    # The launcher shortcut that pointed at it.
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.laya.recognition.recognizeShortcutIntents",
                    "recognizeShortcutIntents import")
    s = _swap_text(s, (
        "     * The launcher's long-press entries — Search, as Spotify has, and Recognize\n"
        "     * music, as Shazam has. Dynamic rather than a static shortcuts.xml because\n"),
        ("     * The launcher's long-press entries — Search, as Spotify has. Dynamic\n"
         "     * rather than a static shortcuts.xml because\n"), "registerShortcuts doc comment")
    s = _drop_text(s, (
        "        val recognize = ShortcutInfoCompat.Builder(this, SHORTCUT_RECOGNIZE)\n"
        "            .setShortLabel(getString(R.string.recognize_title))\n"
        "            .setIcon(IconCompat.createWithResource(this, R.drawable"
        ".ic_shortcut_recognize))\n"
        "            .setIntents(recognizeShortcutIntents(this))\n"
        "            .setRank(3)\n"
        "            .build()\n"), "recognize shortcut builder")
    s = _drop_lines(s, "ShortcutManagerCompat.pushDynamicShortcut(this, recognize)",
                    "recognize shortcut push")
    s = _drop_lines(s, 'private const val SHORTCUT_RECOGNIZE = "recognize"', "SHORTCUT_RECOGNIZE")
    write(p, s)
    log("recognition", "launcher Recognize shortcut removed (the uncalled registerShortcuts stays)")

    # The manifest components: microphone service, tile, translucent activity.
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    s = _drop_text(s, (
        "        <!-- Music recognition: the Quick Settings tile, the invisible activity it opens\n"
        "             (a microphone service may only start from the foreground), and the service\n"
        "             that holds the microphone for one session. -->\n"
        "        <service\n"
        '            android:name=".recognition.RecognitionService"\n'
        '            android:exported="false"\n'
        '            android:foregroundServiceType="microphone" />\n'
        "        <service\n"
        '            android:name=".recognition.RecognitionTileService"\n'
        '            android:exported="true"\n'
        '            android:icon="@drawable/ic_notification_logo"\n'
        '            android:label="@string/recognize_title"\n'
        '            android:permission="android.permission.BIND_QUICK_SETTINGS_TILE">\n'
        "            <intent-filter>\n"
        '                <action android:name="android.service.quicksettings.action.QS_TILE" />\n'
        "            </intent-filter>\n"
        "        </service>\n"), "recognition service + tile")
    s = _drop_text(s, (
        "        <activity\n"
        '            android:name=".recognition.RecognizeActivity"\n'
        '            android:exported="false"\n'
        '            android:excludeFromRecents="true"\n'
        '            android:showWhenLocked="true"\n'
        '            android:taskAffinity=""\n'
        '            android:theme="@android:style/Theme.Translucent.NoTitleBar" />\n'
        "\n"), "RecognizeActivity")
    s = _drop_text(s, (
        "            <!-- Long-pressing the recognition tile opens the recognized songs, not App "
        "info. -->\n"
        "            <intent-filter>\n"
        '                <action android:name="android.service.quicksettings.action'
        '.QS_TILE_PREFERENCES" />\n'
        "            </intent-filter>\n"
        "\n"), "QS_TILE_PREFERENCES filter")
    s = _drop_text(s, (
        "            <!-- Music recognition: the watch's microphone, named here "
        "(WatchRecognition). -->\n"
        "            <intent-filter>\n"
        '                <action android:name="com.google.android.gms.wearable.CHANNEL_EVENT" />\n'
        "                <data\n"
        '                    android:host="*"\n'
        '                    android:pathPrefix="/laya/recognize"\n'
        '                    android:scheme="wear" />\n'
        "            </intent-filter>\n"), "watch recognition channel filter")
    write(p, s)
    log("recognition", "manifest: microphone service, tile, translucent activity and both "
                       "intent-filters removed")


def strip_ui_entry_points(root):
    """Take the stripped features out of the UI: routes, settings rows, player menus.

    Listen Together and Best Part keep their packages and their call sites; what
    goes is everything a listener could tap to reach them.
    """
    # The Listen Together route.
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/navigation/AppNavigator.kt")
    s = read(p)
    s = _drop_lines(s, "data object ListenTogether : AppRoute", "AppRoute.ListenTogether")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.laya.ui.screens.ListenTogetherScreen",
                    "ListenTogetherScreen import")
    s = _drop_lines(s, "AppRoute.ListenTogether -> stringResource(R.string.listen_together)",
                    "listen together page title")
    s = drop_block(s, r"if \(route == AppRoute\.ListenTogether\)\s*\{",
                   "listen together top-bar actions")
    # the page itself
    i = s.find("} else if (pageRoute == AppRoute.ListenTogether) {")
    if i < 0:
        raise RuleError("listen together page branch not found")
    brace = s.index("{", i)
    end = match_brace(s, brace) + 1
    if s[end:end + 1] == "\n":
        end += 1
    # keep the leading '}': it closes the branch before this one
    s = s[:i + 1] + s[end:]
    # the two places that navigated there
    s = _drop_text(s, (
        "            onListenTogether = {\n"
        "                // The player is a sheet over the page, so it has to come down\n"
        "                // for the page to be read at all.\n"
        "                dismissPlayer()\n"
        "                navigator.pushAll(AppRoute.Settings, AppRoute.ListenTogether)\n"
        "            },\n"), "player onListenTogether callback")
    s = _drop_lines(s, "onListenTogether = { navigator.push(AppRoute.ListenTogether) },",
                    "settings onListenTogether callback")
    s = _swap_text(s, "navigator.reset(AppRoute.Settings, AppRoute.ListenTogether)",
                   "navigator.reset(AppRoute.Settings)", "the Listen Together reset")
    s = _swap_text(s, "navigator.pushAll(AppRoute.Settings, AppRoute.ListenTogether)",
                   "navigator.pushAll(AppRoute.Settings)", "the Listen Together pushAll")
    if "AppRoute.ListenTogether" in s:
        raise RuleError("AppRoute.ListenTogether still referenced in MainActivity.kt")
    write(p, s)
    log("ui", "Listen Together route, page, player callback and settings callback removed")

    # The callback argument is gone from the call above, so the parameter gets a
    # default instead of being required.
    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/player/NowPlayingScreen.kt")
    t = read(p)
    t = sub_once(t, r"\n    onListenTogether: \(\) -> Unit,", "\n    onListenTogether: () -> Unit = {},",
                 "NowPlayingScreen onListenTogether default")
    write(p, t)

    # The settings rows.
    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    s = read(p)
    s = drop_block(s, r"if \(onListenTogether != null\)\s*\{", "listen together settings row")
    s = _drop_lines(s, "val bestPart by AppSettings.showBestPart.collectAsStateWithLifecycle()",
                    "bestPart state")
    s = _drop_text(s, (
        '            val bestPartTitle = stringResource(Res.string.show_best_part)\n'
        '            row(bestPartTitle, "best part", "chorus", "skip", "replayed", "highlight") {\n'
        "                SettingsRow(\n"
        "                    icon = Icons.Rounded.MusicNote,\n"
        "                    title = bestPartTitle,\n"
        "                    subtitle = stringResource(Res.string.show_best_part_subtitle),\n"
        "                    trailing = {\n"
        "                        Switch(\n"
        "                            checked = bestPart,\n"
        "                            onCheckedChange = AppSettings::setShowBestPart,\n"
        "                            colors = SwitchDefaults.colors(\n"
        "                                checkedTrackColor = MaterialTheme.colorScheme.primary,\n"
        "                                checkedBorderColor = MaterialTheme.colorScheme.primary,\n"
        "                            ),\n"
        "                        )\n"
        "                    },\n"
        "                    onClick = { AppSettings.setShowBestPart(!bestPart) },\n"
        "                )\n"
        "            }\n"), "best part settings row")
    write(p, s)
    log("ui", "Listen Together and Best Part settings rows removed")

    # The two strings only that row used are left over. Nothing reads them, so
    # they go with it — from the Compose resource set and from the app's own
    # strings. (`best_part` and `best_part_description` stay: the inert pill
    # still shows them.)
    for rel in ("sharedUi/src/commonMain/composeResources/values/strings.xml",
                "app/src/main/res/values/strings.xml"):
        p = os.path.join(root, rel)
        t = read(p)
        t = _drop_lines(t, '<string name="show_best_part">', f"{rel} show_best_part")
        t = _drop_lines(t, '<string name="show_best_part_subtitle">',
                        f"{rel} show_best_part_subtitle")
        write(p, t)
    log("res", "dropped the orphaned show_best_part strings from the Compose resources and "
                "from app/src/main/res")

    # Best Part is off for good: the switch that turned it on is gone, and so is
    # the stored value. The pill never appears, so nothing asks YouTube for a
    # most-replayed curve on the play path.
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/AppSettings.kt")
    s = read(p)
    s = _swap_text(s, "showBestPart.value = prefs.getBoolean(KEY_BEST_PART, false)",
                   "showBestPart.value = false", "showBestPart load")
    s = _swap_text(s, "showBestPart.value = value", "showBestPart.value = false",
                   "showBestPart setter")
    write(p, s)
    log("ui", "Best Part forced off: no most-replayed fetch on the play path")


def neutralise_feature_objects(root):
    """Make each stripped feature inert where it lives, not at its call sites.

    The launch calls were already taken out. What is left is the objects
    themselves: the AI blocklist on the radio and queue paths, the Automix and
    karaoke model downloads, Listen Together's party sockets, and Best Part's
    most-replayed fetch. Each one now answers at once and does no work, so a
    caller anywhere — a settings switch, the player, a deep link — gets the
    "nothing to do" answer instead of a network round trip.
    """
    # ── the AI blocklist ────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/aifilter/AiSongs.kt")
    s = read(p)
    s = _swap_text(s, "val hide = MutableStateFlow(true)", "val hide = MutableStateFlow(false)",
                   "AiSongs.hide default")
    s = _blank_body(s, "    suspend fun <T> keep(items: List<T>, waitMs: Long = KEEP_WAIT_MS, "
                       "videoId: (T) -> String?): List<T>",
                    "return items", "AiSongs.keep")
    s = _blank_body(s, "    fun request(videoIds: Collection<String>)", "return", "AiSongs.request")
    s = _blank_body(s, "    suspend fun check(videoIds: Collection<String>)", "", "AiSongs.check")
    s = _blank_body(s, "    private suspend fun load() =", "Unit", "AiSongs.load")
    s = _blank_body(s, "    private fun refreshFlagged()", "", "AiSongs.refreshFlagged")
    write(p, s)
    log("aifilter", "AiSongs inert: keep() returns its items, request/check/load/refreshFlagged "
                    "do nothing, hide is off, nothing is flagged")

    # ── the Automix and karaoke model downloads ─────────────────────────
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/playback/ModelDownloads.kt")
    s = read(p)
    s = _swap_text(s, (
        "    fun install(directory: Path, automixModels: List<Model>, automixOn: Flow<Boolean>) {\n"
        "        synchronized(lock) {\n"
        "            if (this.directory != null) return\n"
        "            this.directory = directory\n"
        "            automix = Pack(automixModels)\n"
        "        }\n"
        "        FileSystem.SYSTEM.createDirectories(directory)\n"
        "        refresh(automix)\n"
        "        refresh(karaoke)\n"
        "        scope.launch { automixOn.collect { if (it) download(automix) } }\n"
        "        scope.launch { Karaoke.enabled.collect { if (it) download(karaoke) } }\n"
        "    }\n"), (
        "    fun install(directory: Path, automixModels: List<Model>, automixOn: Flow<Boolean>) {\n"
        "        // Where the models would live, and which ones Automix asks for. Nothing is\n"
        "        // created, read or fetched: this build downloads no models.\n"
        "        synchronized(lock) {\n"
        "            if (this.directory != null) return\n"
        "            this.directory = directory\n"
        "            automix = Pack(automixModels)\n"
        "        }\n"
        "    }\n"), "ModelDownloads.install")
    s = _blank_body(s, "    fun download(pack: Pack)", "return", "ModelDownloads.download")
    s = _drop_decl(s, "    private suspend fun fetchMissing(pack: Pack)", "ModelDownloads.fetchMissing")
    s = _drop_decl(s, "    private suspend fun fetch(model: Model, progress: (Long) -> Unit)",
                   "ModelDownloads.fetch")
    s = _drop_decl(s, "    private suspend fun fetch(model: Model, source: String, progress: (Long) -> Unit)",
                   "ModelDownloads.fetch(source)")
    # the HTTP client went with the fetch
    s = _drop_lines(s, "private val client by lazy { ktorClient {} }", "ModelDownloads client")
    for imp in ("import io.ktor.client.request.prepareGet",
                "import io.ktor.client.statement.bodyAsChannel",
                "import io.ktor.http.isSuccess",
                "import io.ktor.utils.io.readAvailable",
                "import com.music.laya.platform.ktorClient"):
        s = _drop_lines(s, imp, imp)
    write(p, s)
    log("models", "ModelDownloads inert: install() only records where models would be, download() "
                  "and the HTTP fetch are gone")

    # ── karaoke's stems ─────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/playback/karaoke/KaraokeStems.kt")
    s = read(p)
    s = _swap_text(s, (
        "    fun install(directory: Path) {\n"
        "        FileSystem.SYSTEM.createDirectories(directory)\n"
        "        FileSystem.SYSTEM.listOrNull(directory)?.forEach { runCatching { "
        "FileSystem.SYSTEM.delete(it) } }\n"
        "        this.directory = directory\n"
        "    }\n"), (
        "    fun install(directory: Path) {\n"
        "        // No cache directory is made or wiped: no stems are produced in this build.\n"
        "        this.directory = directory\n"
        "    }\n"), "KaraokeStems.install")
    s = _blank_body(s, "    fun retainOnly(track: String?)", "", "KaraokeStems.retainOnly")
    s = _blank_body(s, "    fun wake()", "", "KaraokeStems.wake")
    write(p, s)
    log("karaoke", "KaraokeStems inert: install() only records the path, retainOnly() and wake() "
                   "do nothing")

    # ── Listen Together ─────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/listentogether/"
                           "ListenTogether.kt")
    s = read(p)
    s = _blank_body(s, "    private fun startHealthMonitor()", "", "ListenTogether.startHealthMonitor")
    s = _blank_body(s, "    fun refreshServerHealth(showChecking: Boolean = false)", "",
                    "ListenTogether.refreshServerHealth")
    s = _blank_body(s, "    fun onNetworkAvailable()", "", "ListenTogether.onNetworkAvailable")
    s = _blank_body(s, "    fun onForeground()", "", "ListenTogether.onForeground")
    s = _blank_body(s, "    private fun connect()", "", "ListenTogether.connect")
    s = _blank_body(s, "    suspend fun createParty(nickname: String = nickname(), "
                       "maxMembers: Int = 5): Result<String> =",
                    'Result.failure(IllegalStateException("Listen Together is off in this build"))',
                    "ListenTogether.createParty")
    s = _blank_body(s, "    suspend fun joinParty(code: String, nickname: String = nickname()): "
                       "Result<String> =",
                    'Result.failure(IllegalStateException("Listen Together is off in this build"))',
                    "ListenTogether.joinParty")
    s = _blank_body(s, "    suspend fun leaveParty() =", "Unit", "ListenTogether.leaveParty")
    write(p, s)
    log("together", "ListenTogether inert: init still sets the host, but every party entry point "
                    "answers without connecting and the health probe and socket loop do nothing")

    # ── Best Part ───────────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/bestpart/BestPart.kt")
    s = read(p)
    s = _blank_body(s, "    suspend fun startFor(song: Song, lines: List<LyricLine>? = null): Long?",
                    "return null", "BestPart.startFor")
    write(p, s)
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/bestpart/HeatmapStore.kt")
    s = read(p)
    s = _blank_body(s, "    suspend fun get(id: String, allowStale: Boolean = false): Entry? =",
                    "null", "HeatmapStore.get")
    s = _blank_body(s, "    suspend fun put(id: String, heat: Heatmap?): Unit =", "Unit",
                    "HeatmapStore.put")
    write(p, s)
    log("bestpart", "Best Part inert: no most-replayed fetch on the play path, nothing cached")


def strip_play_lag(root):
    """Songs only: no video loaded or drawn at play, and less competing with the first note.

    Everything here is what ran on *every* song, not once at install:

    * **The music video.** With "prefer music-only" on, a video track still had its
      picture loaded: [MusicVideoEngine] resolved a video stream through InnerTubeX
      and opened a second, silent ExoPlayer for it, on top of the one playing the
      audio. The engine is inert at the source — no picture is wanted, none is
      resolved, no player is built and no surface is claimed — so no caller can
      start it. The host reports no video support and the choice is forced to
      audio-only, so no video surface, toggle or PiP window is offered either. The
      audio-version swap (a video row playing its official audio release) is
      untouched: it is about audio, not video.
    * **The animated cover (Spotify Canvas).** On by default: a looping video clip
      looked up over the network for every track and played on another ExoPlayer
      with a TextureView, and a second [SimpleCache] opened at launch for it. The
      switch is forced off at the source, so no lookup runs and no clip is drawn,
      and the cache is never opened.
    * **The launch join.** The startup thread opens the keystore-backed stores, the
      source registry and the lossless sessions. Nothing the first frame draws
      needs them synchronously (the source list is a StateFlow, published as soon
      as the thread gets there), so the main thread no longer waits for it.

    Read-ahead, the lossless/source probe and the sources are deliberately left
    alone: the next track's prefetch, the FLAC lookup and the addon sources are
    what the listener uses, and none of them sits on the play path's critical
    edge — a track starts on the first source that answers and the lossless copy
    swaps in behind it.
    """
    # ── the music video: never resolved, never drawn ────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/player/MusicVideoPlayer.kt")
    s = read(p)
    s = _blank_body(s, "    private fun wanted(): Song?", "return null",
                    "MusicVideoEngine.wanted")
    s = _blank_body(s, "    fun prefetch(videoId: String)", "return",
                    "MusicVideoEngine.prefetch")
    s = _blank_body(s, "    suspend fun hasPicture(videoId: String): Boolean =", "false",
                    "MusicVideoEngine.hasPicture")
    s = _blank_body(s, "    internal fun claim(view: TextureView, priority: Int): () -> Unit",
                    "return {}", "MusicVideoEngine.claim")
    write(p, s)
    log("video", "MusicVideoEngine inert: no picture wanted, none resolved (hasPicture false, "
                 "prefetch and claim are no-ops), so no video stream is fetched and no second "
                 "ExoPlayer is built")

    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/"
                           "MusicVideoChoice.kt")
    s = read(p)
    s = _swap_text(s, (
        "    fun pictureWanted(song: Song?, preferMusicOnly: Boolean, watching: String?, "
        "hiding: String?): Boolean =\n"
        "        song != null && (watching == song.videoId || (song.isVideo && "
        "!preferMusicOnly && hiding != song.videoId))\n"), (
        "    fun pictureWanted(song: Song?, preferMusicOnly: Boolean, watching: String?, "
        "hiding: String?): Boolean =\n"
        "        false\n"), "MusicVideoChoice.pictureWanted")
    write(p, s)
    log("video", "MusicVideoChoice forced to audio-only: no track ever wants a picture up")

    # The unit test for the old behaviour: pictureWanted is false for every song
    # now, so the test that asserted a video shows its picture would fail the build.
    if not delete_path(root, "shared/src/commonTest/kotlin/com/music/laya/data/settings/"
                              "MusicVideoChoiceTest.kt"):
        raise RuleError("the stale MusicVideoChoiceTest.kt is missing")
    log("video", "deleted MusicVideoChoiceTest.kt: it asserted a video track shows its picture, "
                 "which is no longer true")

    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/player/AndroidPlayerHost.kt")
    s = read(p)
    s = _swap_text(s, "    override val musicVideoSupported: Boolean get() = true",
                   "    override val musicVideoSupported: Boolean get() = false",
                   "AndroidPlayerHost.musicVideoSupported")
    write(p, s)
    log("video", "the player host reports no music video support: no video surface, "
                 "toggle or PiP window is offered")

    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/"
                           "YtMusicRepository.kt")
    s = read(p)
    s = _blank_body(s, "    suspend fun resolveVideo(song: Song): Song?", "return null",
                    "YtMusicRepository.resolveVideo")
    write(p, s)
    log("video", "YtMusicRepository.resolveVideo answers null without a search: no "
                 "video version is looked up on the play path")

    # ── the animated cover: a looping video, off, and its cache unopened ─
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/"
                           "AppSettings.kt")
    s = read(p)
    s = _swap_text(s, "val animatedCanvas = MutableStateFlow(true)",
                   "val animatedCanvas = MutableStateFlow(false)", "animatedCanvas default")
    s = _swap_text(s, "animatedCanvas.value = prefs.getBoolean(KEY_ANIMATED_CANVAS, true)",
                   "animatedCanvas.value = false", "animatedCanvas load")
    s = _swap_text(s, (
        "    fun setAnimatedCanvas(value: Boolean) {\n"
        "        animatedCanvas.value = value\n"
        "        prefs.edit().putBoolean(KEY_ANIMATED_CANVAS, value).apply()\n"
        "    }\n"), (
        "    fun setAnimatedCanvas(value: Boolean) {\n"
        "        // Off for good: the cover's clip is a video, fetched and decoded per track.\n"
        "        animatedCanvas.value = false\n"
        "    }\n"), "setAnimatedCanvas")
    write(p, s)
    log("canvas", "animated canvas forced off at the source: no clip lookup, no clip played, "
                  "and the switch cannot turn it back on")

    p = os.path.join(root, "app/src/main/java/com/music/laya/data/canvas/CanvasCache.kt")
    s = read(p)
    s = _blank_body(s, "    fun init(context: Context)", "",
                    "CanvasCache.init")
    s = _swap_text(s, (
        "    fun dataSourceFactory(upstream: DataSource.Factory): DataSource.Factory =\n"
        "        CacheDataSource.Factory()\n"
        "            .setCache(cache)\n"
        "            .setUpstreamDataSourceFactory(upstream)\n"
        "            .setFlags(CacheDataSource.FLAG_IGNORE_CACHE_ON_ERROR)\n"), (
        "    fun dataSourceFactory(upstream: DataSource.Factory): DataSource.Factory =\n"
        "        // No clip is fetched, so the cache is never opened and nothing is wrapped.\n"
        "        if (!::cache.isInitialized) upstream else CacheDataSource.Factory()\n"
        "            .setCache(cache)\n"
        "            .setUpstreamDataSourceFactory(upstream)\n"
        "            .setFlags(CacheDataSource.FLAG_IGNORE_CACHE_ON_ERROR)\n"),
        "CanvasCache.dataSourceFactory")
    write(p, s)
    log("canvas", "CanvasCache.init is a no-op: its SimpleCache is not opened at launch, and "
                  "its factory passes through if anything ever asked for one")

    # ── launch: the main thread no longer waits for the startup thread ───
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)
    s = _drop_call(s, r"CanvasCache\.init\(", "CanvasCache.init call", above_comments=True)
    s = _swap_text(s, (
        "        com.music.laya.data.presence.AndroidPresence.install(this)\n"
        "        backgroundInit.join()\n"), (
        "        com.music.laya.data.presence.AndroidPresence.install(this)\n"
        "        // The startup thread is left to finish on its own. It opens the keystore-backed\n"
        "        // stores, the source registry and the lossless sessions, and nothing the first\n"
        "        // frame draws waits on them: the source list is a StateFlow, published the moment\n"
        "        // the thread gets there. Joining it held the first frame behind three encrypted\n"
        "        // prefs opens.\n"), "backgroundInit.join")
    write(p, s)
    log("launch", "the main thread no longer joins the startup thread, and the canvas cache "
                  "is not opened at launch")


def strip_cold_start_alloc(root):
    """Take the allocation storm out of the first seconds of a cold start.

    The device log from a launch (LogFox, no heap dump available) shows the
    collector thrashing for the first ~16 seconds of frames: GCs freeing
    0.25-1.15 million objects and 14-48MB at a time plus 29-56MB of
    large-object space, 556 "Waiting for a blocking GC Alloc" lines, and
    frames of 1.4-2.6s. Two things in the app code account for it.

    * **Home's tail is four more full response trees, built alongside the
      core feed.** `MainViewModel.loadHome` asks for the core feed, the
      second page, the listening history and both supplement browse pages at
      once. Every Innertube response is deserialised whole into a
      `kotlinx.serialization` `JsonElement` tree (Ktor's `.body<JsonObject>()`
      in `Innertube.postMusic`), and a YouTube Music browse response is on
      the order of 1-2MB of JSON — which is on the order of a million small
      objects and tens of MB of tree, exactly the shape of those GCs. Five of
      them were being built side by side while the first screen was still
      composing. Only the core feed is needed to draw that screen, so it is
      left alone; the other four now wait until the core feed is published,
      and the supplements are staggered so only one tree is in flight at a
      time. Nothing is removed: the same shelves arrive, a moment later.

    * **The Bluetooth A2DP bind throws on every launch.** `LosslessOutput.init`
      (called from `LayaApplication.onCreate` on the main thread) builds a
      `BluetoothAudioTracker` and calls `start()`, which binds the A2DP
      profile proxy with `getProfileProxy`. This build declares
      `BLUETOOTH_CONNECT` (API 31+) but never the legacy `BLUETOOTH`
      permission that a pre-12 phone requires for that bind, so on the
      listener's device it threw `SecurityException: Need BLUETOOTH
      permission` twice per launch, each with a binder round trip and a
      logged stack. `start()` now returns immediately unless the permission
      it needs is actually held; on a phone that has granted
      `BLUETOOTH_CONNECT` the tracker runs exactly as before.

    A later capture (build 3, with the WebView prewarm gone) still showed the
    collector thrashing for ~25 s after Displayed, with "Long monitor
    contention" owned by OkHttp and DefaultDispatcher workers. That is
    Explore, which `MainViewModel.init` loaded beside Home for a tab nobody
    had opened: a moods-and-genres browse, then one more full browse response
    per category to borrow its cover art, four at a time. It now waits for
    its tab, exactly as BitChord's does. `Downloads.init`, which decodes three
    JSON blobs whose size follows the download library, moves off the main
    thread onto a `startup-records` thread that is joined before `onCreate`
    returns — again BitChord's shape.

    The prefetch/read-ahead, the lossless and source probe, and the addon
    sources are deliberately untouched.
    """
    # ── the Bluetooth tracker: no permission, no bind, no stack ─────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/playback/audio/"
                           "bluetooth/BluetoothAudioTracker.kt")
    s = read(p)
    s = _swap_text(s, (
        "    private fun hasBluetoothConnectPermission(): Boolean {"), (
        "    /**\n"
        "     * Whether the app holds the permission the A2DP proxy bind needs.\n"
        "     *\n"
        "     * From API 31 that is the runtime BLUETOOTH_CONNECT; below it, the install-time\n"
        "     * BLUETOOTH permission. Binding without it throws SecurityException, so the bind\n"
        "     * is not attempted at all.\n"
        "     */\n"
        "    private fun hasBluetoothPermission(): Boolean {\n"
        "        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) return hasBluetoothConnectPermission()\n"
        "        return androidx.core.content.ContextCompat.checkSelfPermission(\n"
        "            context,\n"
        "            android.Manifest.permission.BLUETOOTH,\n"
        "        ) == android.content.pm.PackageManager.PERMISSION_GRANTED\n"
        "    }\n"
        "\n"
        "    private fun hasBluetoothConnectPermission(): Boolean {"),
        "BluetoothAudioTracker.hasBluetoothPermission")
    s = _swap_text(s, (
        "    fun start() {\n"
        "        if (!isReceiverRegistered) {"), (
        "    fun start() {\n"
        "        // Nothing to monitor without the permission: the A2DP bind would throw\n"
        "        // SecurityException and the binder round trip is wasted work at launch.\n"
        "        if (!hasBluetoothPermission()) return\n"
        "        if (!isReceiverRegistered) {"),
        "BluetoothAudioTracker.start permission guard")
    write(p, s)
    log("launch", "BluetoothAudioTracker.start is a no-op without the Bluetooth permission: "
                  "no SecurityException, no binder round trip at launch")

    # ── the BotGuard WebView: minted on demand, not at launch ────────────
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/innertube/"
                           "InnerTubeXResolver.kt")
    s = read(p)
    s = _swap_text(s, (
        "                extractor.prewarm()\n"), (
        "                // No prewarm: it mints a BotGuard PoToken in a hidden WebView, and\n"
        "                // loading the Chromium WebView costs tens of MB and seconds of work\n"
        "                // at launch. The token is minted on demand when a track needs one.\n"),
        "InnerTubeXResolver warm prewarm")
    write(p, s)
    log("launch", "the InnerTubeX warm-up no longer prewarms the BotGuard WebView: the WebView "
                  "loads only when a track actually needs a PoToken")

    # ── Home's tail: after the core feed, one response at a time ─────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)

    # The helper the deferred requests wait on, and the two constants it uses.
    s = _swap_text(s, (
        "    fun loadHome() {\n"), (
        "    /**\n"
        "     * Waits until the first screen has the core feed on it.\n"
        "     *\n"
        "     * Every Innertube response is deserialised whole into a JSON tree, and the core\n"
        "     * feed's is the one the first screen needs. The rest of Home's requests — the\n"
        "     * second page, the listening history, both supplement browse pages — wait here so\n"
        "     * they are not read and parsed on top of it while the first frame is composing.\n"
        "     * Bounded: a core feed that never arrives must not leave the tail unasked.\n"
        "     */\n"
        "    private suspend fun waitForCoreFeed() {\n"
        "        var waited = 0L\n"
        "        while (_home.value !is UiState.Success && waited < HOME_TAIL_MAX_WAIT_MS) {\n"
        "            delay(HOME_TAIL_POLL_MS)\n"
        "            waited += HOME_TAIL_POLL_MS\n"
        "        }\n"
        "        delay(HOME_TAIL_SETTLE_MS)\n"
        "    }\n"
        "\n"
        "    fun loadHome() {\n"),
        "MainViewModel.waitForCoreFeed")

    # The second page: a deferred job of its own instead of a second parse on top
    # of the core feed's.
    s = _swap_text(s, (
        "                            // The feed's second page, asked for at once rather than on scroll:\n"
        "                            // YouTube often keeps \"Listen again\" (the Replay Mix) and \"Forgotten\n"
        "                            // favorites\" there (#104). The scroll token is held back meanwhile so\n"
        "                            // the same page is not asked for twice.\n"
        "                            val second = feed.continuation?.let { YtMusicRepository.moreHome(it).getOrNull() }\n"
        "                            if (!isCurrentHomeLoad(identity, generation)) return@onSuccess\n"
        "                            second?.let { publishHomeShelves(it.shelves, feed = true) }\n"
        "                            homeContinuation = if (second != null) second.continuation else feed.continuation\n"), (
        "                            // The feed's second page — YouTube often keeps \"Listen again\" (the\n"
        "                            // Replay Mix) and \"Forgotten favorites\" there (#104) — is another\n"
        "                            // whole response read and parsed, and the first screen does not need\n"
        "                            // it. Asked for once the core feed is on screen, and only if the\n"
        "                            // scroll has not already taken the token.\n"
        "                            val token = feed.continuation\n"
        "                            homeContinuation = token\n"
        "                            if (token != null) {\n"
        "                                launch {\n"
        "                                    waitForCoreFeed()\n"
        "                                    if (!isCurrentHomeLoad(identity, generation)) return@launch\n"
        "                                    if (homeContinuation != token) return@launch\n"
        "                                    val second = YtMusicRepository.moreHome(token).getOrNull()\n"
        "                                    if (!isCurrentHomeLoad(identity, generation)) return@launch\n"
        "                                    second?.let { publishHomeShelves(it.shelves, feed = true) }\n"
        "                                    homeContinuation =\n"
        "                                        if (second != null) second.continuation else homeContinuation\n"
        "                                }\n"
        "                            }\n"),
        "MainViewModel.loadHome second page")

    # Recently played: same deferral, so its parse is not on top of the core feed's.
    s = _swap_text(s, (
        "            if (_signedIn.value) {\n"
        "                launch {\n"
        "                    YtMusicRepository.homeRecentlyPlayed()\n"), (
        "            if (_signedIn.value) {\n"
        "                launch {\n"
        "                    waitForCoreFeed()\n"
        "                    if (!isCurrentHomeLoad(identity, generation)) return@launch\n"
        "                    YtMusicRepository.homeRecentlyPlayed()\n"),
        "MainViewModel.loadHome recently played")

    # The supplements: staggered, so only one response tree is built at a time.
    s = _swap_text(s, (
        "            YtMusicRepository.HOME_SUPPLEMENT_BROWSE_IDS.forEach { browseId ->\n"
        "                launch {\n"
        "                    try {\n"), (
        "            YtMusicRepository.HOME_SUPPLEMENT_BROWSE_IDS.forEachIndexed { index, browseId ->\n"
        "                launch {\n"
        "                    // Staggered, not all at once: each is a whole response read into a\n"
        "                    // JSON tree, and firing both on top of the core feed is what had the\n"
        "                    // collector thrashing through the first seconds of the launch.\n"
        "                    waitForCoreFeed()\n"
        "                    delay(index * HOME_TAIL_STAGGER_MS)\n"
        "                    try {\n"),
        "MainViewModel.loadHome supplements")
    write(p, s)
    log("launch", "Home's tail (second page, listening history, both supplements) waits for "
                  "the core feed to be on screen and runs staggered, so one response tree is "
                  "parsed at a time instead of five at once")

    # The three timing constants the deferral reads.
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "class MainViewModel(app: Application) : AndroidViewModel(app) {\n"), (
        "/** How long Home's tail waits for the core feed before asking anyway. */\n"
        "private const val HOME_TAIL_MAX_WAIT_MS = 8_000L\n"
        "/** How often that wait looks. */\n"
        "private const val HOME_TAIL_POLL_MS = 100L\n"
        "/** A beat after the core feed lands, so its first frame is drawn before the next read. */\n"
        "private const val HOME_TAIL_SETTLE_MS = 600L\n"
        "/** Between the two supplement browse pages. */\n"
        "private const val HOME_TAIL_STAGGER_MS = 1_200L\n"
        "\n"
        "class MainViewModel(app: Application) : AndroidViewModel(app) {\n"),
        "MainViewModel tail timing constants")
    write(p, s)

    # ── Explore: its category list and the browses after it wait for the tab ─
    #
    # `MainViewModel.init` called `loadExplore()` beside `loadHome()` on every
    # cold start, for a tab nobody had opened. Explore's first request is a
    # whole moods-and-genres browse response, and `fetchExplore` then hands the
    # category list to `loadMoodGenreArtwork`, which fires one more
    # `Innertube.browse` per category — every one of them a whole response read
    # and parsed into a `kotlinx.serialization` JSON tree, four at a time
    # (Semaphore(4)). A moods-and-genres page carries a couple of dozen
    # categories, so that is a couple of dozen full response trees allocated on
    # top of Home's own, to the same host, starting the moment the first screen
    # is up and running for the better part of half a minute: the collector
    # thrashing after Displayed, the OkHttp threads and DefaultDispatcher
    # workers contending for the lock while each tree is parsed. BitChord loads
    # Explore when its tab is first shown and has none of it.
    #
    # So: `loadExplore()` is no longer called from `init`. `onExploreShown()`
    # loads it the first time the tab is opened, and the tab calls it.
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "        loadHome()\n"
        "        loadExplore()\n"), (
        "        loadHome()\n"
        "        // Explore waits for its tab (see [onExploreShown]): its category list and\n"
        "        // the couple of dozen artwork browses that follow it are whole Innertube\n"
        "        // responses, read and parsed into JSON trees, and firing them at launch put\n"
        "        // them on top of Home's own request for a page nobody had opened yet.\n"),
        "MainViewModel init loadExplore")
    s = _swap_text(s, (
        "    fun loadExplore() {\n"
        "        _explore.value = UiState.Loading\n"
        "        viewModelScope.launch { fetchExplore() }\n"
        "    }\n"), (
        "    fun loadExplore() {\n"
        "        exploreRequested = true\n"
        "        _explore.value = UiState.Loading\n"
        "        viewModelScope.launch { fetchExplore() }\n"
        "    }\n"
        "\n"
        "    private var exploreRequested = false\n"
        "\n"
        "    /** Call when the Explore tab becomes visible; loads it the first time. */\n"
        "    fun onExploreShown() {\n"
        "        if (!exploreRequested) loadExplore()\n"
        "    }\n"),
        "MainViewModel.onExploreShown")
    write(p, s)
    log("alloc", "Explore no longer loads at launch: its category list and the per-category "
                 "artwork browses wait until the Explore tab is first opened")

    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _swap_text(s, (
        "        if (currentFeed == MainViewModel.Feed.HOME) viewModel.onHomeShown()\n"), (
        "        if (currentFeed == MainViewModel.Feed.HOME) viewModel.onHomeShown()\n"
        "        // Explore loads the first time its tab is opened, not at launch beside Home.\n"
        "        if (currentFeed == MainViewModel.Feed.EXPLORE) viewModel.onExploreShown()\n"),
        "MainActivity Explore tab hook")
    write(p, s)
    log("alloc", "the Explore tab asks for its own first load")

    # ── the download record: decoded off the main thread ─────────────────
    #
    # `Downloads.init` decodes three JSON blobs out of SharedPreferences — the
    # saved tracks, their metadata and the saved collections — whose size
    # follows the size of the listener's download library. It ran between
    # process start and the first frame on the main thread. It moves to its own
    # thread and is joined before `onCreate` returns, so nothing after startup
    # (the song menu, the read-ahead's "already on disk" filter) can see the
    # record half loaded. BitChord's `BitChordApplication.onCreate` opens it the
    # same way, on a `startup-records` thread.
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)
    s = _swap_text(s, (
        "        Downloads.init(this)\n"), (
        "\n"
        "        // Decoding the download record is three JSON blobs whose size follows the\n"
        "        // size of the listener's download library. It runs on its own thread and is\n"
        "        // joined before onCreate returns, so nothing after startup sees it half\n"
        "        // loaded while the first frame is not waiting on the decode itself.\n"
        "        val downloadsInit = thread(name = \"startup-records\") {\n"
        "            Downloads.init(this)\n"
        "        }\n"),
        "LayaApplication Downloads.init thread")
    s = _swap_text(s, (
        "        com.music.laya.data.presence.AndroidPresence.install(this)\n"), (
        "        com.music.laya.data.presence.AndroidPresence.install(this)\n"
        "        downloadsInit.join()\n"),
        "LayaApplication Downloads.init join")
    write(p, s)
    log("alloc", "the download record is decoded on its own thread instead of the main one")


def strip_launch_paging(root):
    """The signed-in library reads one page of each feed at launch; the rest waits for its tab.

    A cold start was captured as a perfetto trace (linux.ftrace sched, dalvik,
    binder, memory, process_stats — 19.4 s, low-RAM Android 11 phone). From
    about five seconds in, where the activity's `MainViewModel` is built, the
    app burns 1.2-3.0 s of CPU every second for ~14 s, spread over ~25
    `DefaultDispatcher-worker-*` threads at 0.8-1.5 s each, with the JIT
    compiling throughout. Explore no longer loads at launch and Home's tail is
    deferred, so neither of those accounts for it any more.

    Build 4's capture has Explore already off the launch path and a song
    playing partway through it, so only its launch window counts as cold
    start: from the activity's `MainViewModel` at about t+5 to roughly t+8 the
    app still burns 1.1-1.4 s of CPU every second, over ~20
    `DefaultDispatcher-worker-*` threads at 0.3-1.6 s each. That is the window
    this rule is aimed at; the rest of the capture is playback and is left
    alone.

    What is left is `MainViewModel.init`'s `loadLibrary()`, which is not gated
    on its tab: `YtMusicRepository.library()` fires six chains at once and
    follows every one of them to exhaustion —

      * `browseSongs(LIKED_MUSIC)`, one page;
      * `songsPaged(LIBRARY_SONGS)`, up to `MAX_PAGES` = 10;
      * the five `LIBRARY_FEEDS` shelves — playlists, albums, artists,
        subscriptions, podcasts — each `itemsPaged`, up to `MAX_PAGES` = 10.

    That is up to 61 Innertube browse responses read and parsed into
    `kotlinx.serialization` JSON trees at cold start, six of them in flight at
    any moment, for a tab nobody has opened: ten sequential pages per chain is
    the ~14 s of wall time, and each page's parse is the ~1 s on the thread that
    read it. A page is a whole browse response, and the first screen needs none
    of it.

    So the launch load asks each feed for its first page only
    (`library(pages = 1)`), and the remaining pages are read the first time the
    Library tab is shown (`onLibraryShown` → `deepLibrary`), in place over what
    is already drawn — the way Explore waits for its tab. Nothing is dropped:
    every shelf ends up complete. Pull-to-refresh and every other caller still
    page fully, because `pages` defaults to `MAX_PAGES`.

    `syncLikedMusic`'s continuation walk is left alone by *this* rule: it seeds
    like-state, and the heart on a track past the first page depends on it. It
    is unbounded by design (no `MAX_PAGES`), so it is the one piece of launch
    paging this rule does not cap — the first page's token still starts it at
    launch. `strip_liked_music_walk`, which runs after this one, cuts it.

    The prefetch/read-ahead, the lossless and source probe, and the addon
    sources are deliberately untouched.
    """
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/"
                           "YtMusicRepository.kt")
    s = read(p)

    # How many pages of each feed the whole library is read for: the launch load
    # asks for one, the tab for all of them.
    s = _swap_text(s, (
        '    suspend fun library(): Result<LibraryPage> = call("library") {'), (
        '    suspend fun library(pages: Int = MAX_PAGES): Result<LibraryPage> = call("library") {'),
        "YtMusicRepository.library pages")
    s = _swap_text(s, (
        "            val added = async { runCatching { songsPaged(LIBRARY_SONGS) }.getOrDefault(emptyList()) }"), (
        "            val added = async { runCatching { songsPaged(LIBRARY_SONGS, pages) }.getOrDefault(emptyList()) }"),
        "YtMusicRepository.library songs pages")
    s = _swap_text(s, (
        "                        HomeShelf(title, runCatching { libraryItemsPaged(browseId) }.getOrDefault(emptyList()))"), (
        "                        HomeShelf(title, runCatching { libraryItemsPaged(browseId, pages) }.getOrDefault(emptyList()))"),
        "YtMusicRepository.library shelf pages")

    # The two page loops take the cap from the caller instead of always MAX_PAGES.
    s = _swap_text(s, (
        "    private suspend fun itemsPaged(browseId: String, params: String? = null): List<ShelfItem> {"), (
        "    private suspend fun itemsPaged(\n"
        "        browseId: String,\n"
        "        params: String? = null,\n"
        "        maxPages: Int = MAX_PAGES,\n"
        "    ): List<ShelfItem> {"),
        "YtMusicRepository.itemsPaged cap")
    s = _swap_text(s, (
        "            if (page++ >= MAX_PAGES) break"), (
        "            if (page++ >= maxPages) break"),
        "YtMusicRepository.itemsPaged loop")
    s = _swap_text(s, (
        "    private suspend fun libraryItemsPaged(browseId: String): List<ShelfItem> = itemsPaged(browseId, null)"), (
        "    private suspend fun libraryItemsPaged(\n"
        "        browseId: String,\n"
        "        maxPages: Int = MAX_PAGES,\n"
        "    ): List<ShelfItem> = itemsPaged(browseId, null, maxPages)"),
        "YtMusicRepository.libraryItemsPaged cap")
    s = _swap_text(s, (
        "    private suspend fun songsPaged(browseId: String): List<Song> {"), (
        "    private suspend fun songsPaged(browseId: String, maxPages: Int = MAX_PAGES): List<Song> {"),
        "YtMusicRepository.songsPaged cap")
    s = _swap_text(s, (
        "            if (token == null || page++ >= MAX_PAGES) break"), (
        "            if (token == null || page++ >= maxPages) break"),
        "YtMusicRepository.songsPaged loop")
    write(p, s)
    log("alloc", "the library's page loops take their page cap from the caller, so a load can "
                 "ask for one page of each feed instead of ten")

    # ── the launch load: one page per feed ───────────────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "    private suspend fun fetchLibrary(identity: String?) {"), (
        "    private suspend fun fetchLibrary(\n"
        "        identity: String?,\n"
        "        pages: Int = YtMusicRepository.MAX_PAGES,\n"
        "    ) {"),
        "MainViewModel.fetchLibrary pages")
    s = _swap_text(s, (
        "        val next = YtMusicRepository.library().fold("), (
        "        val next = YtMusicRepository.library(pages).fold("),
        "MainViewModel.fetchLibrary library pages")
    s = _swap_text(s, (
        "    fun loadLibrary() {\n"
        "        if (!_signedIn.value) return\n"
        "        val identity = listenerKey()\n"
        "        _library.value = UiState.Loading\n"
        "        viewModelScope.launch { fetchLibrary(identity) }\n"
        "    }"), (
        "    fun loadLibrary() {\n"
        "        if (!_signedIn.value) return\n"
        "        val identity = listenerKey()\n"
        "        _library.value = UiState.Loading\n"
        "        // One page of each feed at launch. The library is six feeds paged in parallel\n"
        "        // (Liked Music, the added-songs feed and five shelves), each up to ten pages\n"
        "        // of whole browse responses, parsed into JSON trees for a tab that is not on\n"
        "        // screen; the rest of each feed is read when the tab is shown (see\n"
        "        // [deepLibrary]).\n"
        "        libraryDeep = false\n"
        "        viewModelScope.launch {\n"
        "            fetchLibrary(identity, pages = 1)\n"
        "            // The tab may already be on screen, or have been opened while the\n"
        "            // first page was in flight: the rest of each feed is read then.\n"
        "            if (libraryOnScreen) deepLibrary(identity)\n"
        "        }\n"
        "    }"),
        "MainViewModel.loadLibrary one page")

    # The rest of each feed, read when the tab is shown rather than at launch.
    s = _swap_text(s, (
        "    private var libraryStale = false"), (
        "    private var libraryStale = false\n"
        "\n"
        "    /** Whether the pages past the launch's first one have been read for this load. */\n"
        "    private var libraryDeep = false\n"
        "\n"
        "    /** Whether the Library tab has been on screen this session. */\n"
        "    private var libraryOnScreen = false\n"
        "\n"
        "    /**\n"
        "     * Reads the pages the launch load leaves behind, in place over what is already\n"
        "     * drawn. Once per load: [loadLibrary] clears the flag.\n"
        "     */\n"
        "    private fun deepLibrary(identity: String?) {\n"
        "        if (libraryDeep) return\n"
        "        libraryDeep = true\n"
        "        viewModelScope.launch { fetchLibrary(identity) }\n"
        "    }"),
        "MainViewModel.deepLibrary")
    s = _swap_text(s, (
        "    fun onLibraryShown() {\n"
        "        loadPlaylists()\n"
        "        if (!libraryStale) return\n"
        "        libraryStale = false\n"
        "        if (_library.value is UiState.Success) refresh(Feed.LIBRARY)\n"
        "    }"), (
        "    fun onLibraryShown() {\n"
        "        libraryOnScreen = true\n"
        "        loadPlaylists()\n"
        "        // The launch load read one page of each library feed; the rest is read now\n"
        "        // that the tab is actually on screen, and counts as this visit's refresh.\n"
        "        if (_library.value is UiState.Success && !libraryDeep) {\n"
        "            libraryStale = false\n"
        "            deepLibrary(listenerKey())\n"
        "            return\n"
        "        }\n"
        "        if (!libraryStale) return\n"
        "        libraryStale = false\n"
        "        if (_library.value is UiState.Success) refresh(Feed.LIBRARY)\n"
        "    }"),
        "MainViewModel.onLibraryShown deep load")
    write(p, s)
    log("alloc", "the signed-in library reads one page of each feed at launch; the rest of "
                 "each feed waits for the Library tab, the way Explore does")


def strip_liked_music_walk(root):
    """Liked Music's continuation walk does not run: nothing follows the first page's token.

    `YtMusicRepository.library()` reads the first page of Liked Music (the `LM`
    auto-playlist, `VLLM`) for the Library tab and hands its continuation token
    back as `LibraryPage.likedContinuation`. `MainViewModel.fetchLibrary` then
    passed that token to `syncLikedMusic`, which followed the chain page by page
    to exhaustion, seeding every page's video ids into `LikeState` so the heart
    read right on a liked track past page 1. `strip_launch_paging` deliberately
    left that walk alone: it is unbounded (no `MAX_PAGES`), so it is the one
    launch load no page cap could touch.

    The listener who uses this phone has no like control in the app at all, so
    the heart it was seeding is not a state anything draws, and the walk is
    simply dropped:

      * `YtMusicRepository.syncLikedMusic` keeps its signature (the iOS app and
        the unit test call it) and returns at once;
      * `MainViewModel.fetchLibrary` no longer starts it from the token, and the
        ViewModel's `syncLikedMusic` helper, its `likedSyncJob` and the two
        `likedSyncJob?.cancel()` lines that only cancelled that job are gone;
      * the unit test that asserts the walk pages to exhaustion goes with it.

    What stays, because it does not depend on the walk: the first page of Liked
    Music in the library page, `LikeState.seedLiked` of that first page's ids
    (so a track on page 1 still reads as liked), and the library widget's liked
    row, which reads `LibraryPage.likedSongs` — the first page — not the walk.
    The browse, the page cap, the tab's deep load, the like/unlike paths, the
    Android Auto liked browse and every other rule are untouched.
    """
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/"
                           "YtMusicRepository.kt")
    s = read(p)
    s = _swap_text(s, (
        "    ) {\n"
        "        if (firstToken == null) return\n"
        "        val seen = HashSet<String>()\n"
        "        var next: String? = firstToken\n"
        "        while (next != null && seen.add(next)) {\n"
        "            val page = loadNext(next) ?: return\n"
        "            LikeState.seedLiked(page.songs.mapTo(HashSet()) { it.videoId })\n"
        "            next = page.continuation\n"
        "        }\n"
        "    }"), (
        "    ) {\n"
        "        // Laya Cleaned: the Liked Music continuation walk does not run. It was\n"
        "        // the one unbounded launch load — the first page's token started a\n"
        "        // chain of whole browse responses, read and parsed to exhaustion to\n"
        "        // seed like-state for a library with no like control on this phone.\n"
        "        return\n"
        "    }"),
        "YtMusicRepository.syncLikedMusic no-op")
    write(p, s)
    log("alloc", "Liked Music's continuation walk is a no-op: the library's first page "
                 "no longer starts a page-by-page sync to exhaustion at launch")

    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    # The launch call: the token is not followed any more.
    s = _swap_text(s, (
        "                // Liked Music is published with just its first page on the tab;\n"
        "                // the rest of the collection is synced into LikeState here, in\n"
        "                // this ViewModel's scope, so it is cancelled with the screen and\n"
        "                // a liked track past the first page still reads as liked.\n"
        "                page.likedContinuation?.let { token -> syncLikedMusic(identity, token) }\n"), (
        "                // Liked Music is published with its first page only. The\n"
        "                // continuation walk that followed it to exhaustion at launch is\n"
        "                // not started: nothing here reads the token.\n"),
        "MainViewModel.fetchLibrary liked token")
    # The helper that launched the walk, its job, and the two cancels that only
    # ever cancelled that job.
    s = _drop_decl(s, "    private fun syncLikedMusic(identity: String?, token: String) {",
                  "MainViewModel.syncLikedMusic helper")
    s = _swap_text(s, (
        "\n    /** In-flight liked-library continuation sync — see [syncLikedMusic]. */\n"
        "    private var likedSyncJob: Job? = null\n"), "",
        "MainViewModel.likedSyncJob field")
    if s.count("        likedSyncJob?.cancel()\n") != 2:
        raise RuleError("MainViewModel.likedSyncJob cancels: expected 2")
    s = s.replace("        likedSyncJob?.cancel()\n", "")
    write(p, s)
    log("alloc", "the ViewModel no longer starts the Liked Music walk from the library's "
                 "token: the helper, its job and its cancels are gone")

    # The unit test asserts the loop pages to exhaustion; the loop is gone.
    delete_required(root, "app/src/test/java/com/music/laya/LikedMusicSyncTest.kt", "alloc")
    log("alloc", "the Liked Music sync unit test goes with the walk it tested")


def strip_launch_lyrics(root):
    """Lyrics wait for playback: a restored queue no longer races every provider at launch.

    `PlaybackService` restores the last queue at startup with `setMediaItems` —
    no stream resolved, so it is cheap — but the current media item is a real
    track from that moment. `MainActivity`'s `LaunchedEffect(player.song?.videoId,
    ...)` then asked `loadLyrics` for it on the first composition, so a cold
    start fired the whole lyrics race — every enabled provider at once, lrc.red
    among them — for a track nobody had pressed play on. Build 4's launch trace
    has no playback at all and still opens a connection to the lyrics host.

    The lookup now waits until the track is actually audible (`player.isPlaying`)
    or the now-playing sheet is open on a paused track (`showNowPlaying`), which
    is the same moment the lyrics are first looked at. The providers, their
    order, the sources and `loadLyrics` itself are untouched.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _swap_text(s, (
        "    LaunchedEffect(player.song?.videoId, player.durationMs, syncedLyricsEnabled, lyricsSources) {\n"
        "        player.song?.let {"), (
        "    LaunchedEffect(\n"
        "        player.song?.videoId,\n"
        "        player.durationMs,\n"
        "        syncedLyricsEnabled,\n"
        "        lyricsSources,\n"
        "        player.isPlaying,\n"
        "        showNowPlaying,\n"
        "    ) {\n"
        "        // A queue restored at launch makes player.song non-null with nothing\n"
        "        // audible, so this asked every provider at cold start for a track nobody\n"
        "        // had pressed play on. Wait for playback, or for the now-playing sheet\n"
        "        // to be open on a paused track.\n"
        "        if (!player.isPlaying && !showNowPlaying) return@LaunchedEffect\n"
        "        player.song?.let {"),
        "MainActivity lyrics wait for playback")
    write(p, s)
    log("alloc", "the lyrics lookup waits for playback or the now-playing sheet instead of "
                 "racing every provider at launch for the restored track")


def strip_laya_only_launch(root):
    """The two things Laya's `onCreate` does at launch that BitChord's does not.

    Laya is forked from BitChord, so `LayaApplication.onCreate` and
    `BitChordApplication.onCreate` are the same sequence line for line. Read side
    by side, the inits they share are the whole list — `SearchHistory`,
    `LastPlayed`, `BoundedContextPersistence`, `OriginalVersion`, `AudioCache`,
    `LosslessOutput`, `ListenTogether`, `initLastfm`, `AndroidPresence`, and the
    two the brief counted as Laya-only:

    * `ListeningStats.init` and `ArtistFacts.init` are in BitChord too —
      `BitChordApplication` calls both directly with a Context, and Laya's
      `initListening(this)` / `initArtistFacts(this)` are the same two calls
      behind a wrapper in `LastFmTags.kt` (they only add the file path, and
      `initArtistFacts` the Last.fm tag fetcher). Both set a path and launch
      their read on `Dispatchers.IO` — `ListeningStats.init` on
      `CoroutineScope(SupervisorJob() + ioDispatcher)`, `ArtistFacts.init` the
      same — so neither blocks the main thread, and neither is a difference in
      what the launch costs. They stay exactly where they are: taking the
      listening record's open off the launch path would drop every listen until
      the Replay page was opened, and taking the artist facts' off it would stop
      facts accumulating while music plays.

    Two lines in Laya's `onCreate` are genuinely its own, and both are disk work
    on the main thread before the first frame:

    * **`YouTubeOriginals.init(this)`** has no counterpart in BitChord at all.
      It opens a SharedPreferences file and calls `prefs.all`, which blocks the
      calling thread until the file has been read and parsed and then copies
      every entry, and it copies up to MAX_REMEMBERED (2000) of them into a
      ConcurrentHashMap. Every cold start, on the main thread, for a memory only
      the source-fallback path reads. It moves to the `startup-records` thread
      beside the download record and is joined with it before `onCreate`
      returns, so `of()` can never see it half loaded.

    * **`File(filesDir, "models").deleteRecursively()`** is Laya's too: a
      recursive disk delete on the main thread at every launch. This build
      downloads no models and nothing reads that folder, so it goes on the
      unjoined `startup-init` thread with the other file cleanup, where a large
      delete cannot hold the first frame.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)

    # The remembered YouTube upload per source row: a prefs open and a map fill
    # on the main thread. Off it, beside the download record, joined with it.
    s = _drop_text(s, "        com.music.laya.playback.YouTubeOriginals.init(this)\n",
                   "LayaApplication YouTubeOriginals.init call")
    s = _swap_text(s, (
        "        val downloadsInit = thread(name = \"startup-records\") {\n"
        "            Downloads.init(this)\n"
        "        }\n"), (
        "        val downloadsInit = thread(name = \"startup-records\") {\n"
        "            Downloads.init(this)\n"
        "            // The YouTube upload each source row was matched to. Its prefs file is\n"
        "            // read and parsed on the calling thread and `prefs.all` copies every\n"
        "            // entry, so it opens here with the download record — off the main\n"
        "            // thread, and joined with it below before anything can read it.\n"
        "            com.music.laya.playback.YouTubeOriginals.init(this)\n"
        "        }\n"),
        "LayaApplication YouTubeOriginals.init on the startup-records thread")
    write(p, s)
    log("launch", "the remembered YouTube originals open on the startup-records thread "
                  "with the download record, not on the main thread")

    # The models folder: a recursive delete on the main thread before the frame.
    s = read(p)
    s = _swap_text(s, (
        "        // Where builds that downloaded karaoke's model into its own folder kept it goes.\n"
        "        java.io.File(filesDir, \"models\").deleteRecursively()\n"), "",
        "LayaApplication models wipe call")
    s = _swap_text(s, (
        "        val backgroundInit = thread(name = \"startup-init\") {\n"), (
        "        val backgroundInit = thread(name = \"startup-init\") {\n"
        "            // Where builds that downloaded karaoke's model into its own folder kept\n"
        "            // it goes. Nothing reads it any more, and a recursive delete of it is\n"
        "            // disk work the first frame has no use for.\n"
        "            java.io.File(filesDir, \"models\").deleteRecursively()\n"),
        "LayaApplication models wipe on the startup-init thread")
    write(p, s)
    log("launch", "the models folder wipe runs on the startup-init thread, not the main one")


def strip_downloads(root):
    """Remove the offline-downloads feature: its UI, its service, its record and its init.

    Nothing in this build downloads songs. What goes:

    * the download manager sheet and the top-bar button that opens it
      (`DownloadManagerSheet.kt`, `showDownloadManager`, `TopBarDownloadButton`);
    * the download rows and buttons — the song menu's `DownloadRow`, the
      release menu's "Download all" and "Delete download", the release header's
      download button, the settings group (download quality, Wi-Fi only,
      export compatible downloads), the Downloads folder on the Library page
      and its "On device" shelf, the per-row and selection download buttons in
      a device folder, and the Android Auto "Downloads" folder;
    * the `DownloadService` foreground service (its manifest entry and file);
    * `Downloads.init` at launch, and the three JSON blobs it decoded out of
      SharedPreferences (`downloaded_tracks`, `downloaded_tracks_metadata`,
      `downloaded_collections`) — with `init` gone the record stays empty, so
      nothing is persisted or read back and no download storage is touched;
    * `Downloads.enqueue`, made a no-op: the one door into the queue, so every
      remaining call site is inert.

    The download engine files stay (they are shared with WebDAV upload tagging
    and local FLAC playback) but nothing can reach them: the queue is never
    filled and the service is gone.
    """
    # ── the download record: no init, no JSON blobs, no queue ────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/download/Downloads.kt")
    s = read(p)
    for imp in (
        "import android.content.SharedPreferences\n",
        "import kotlinx.serialization.builtins.MapSerializer\n",
        "import kotlinx.serialization.builtins.serializer\n",
        "import kotlinx.serialization.json.Json\n",
    ):
        s = _drop_text(s, imp, f"Downloads import {imp.strip()}")
    s = _swap_text(s, (
        "    private const val TAG = \"Laya\"\n"
        "    private const val KEY_SAVED_METADATA = \"downloaded_tracks_metadata\"\n"
        "    private const val KEY_SAVED_COLLECTIONS = \"downloaded_collections\"\n"
        "\n"
        "    private lateinit var prefs: SharedPreferences\n"
        "    private val json = Json { ignoreUnknownKeys = true }\n"
        "    private val serializer = MapSerializer(String.serializer(), String.serializer())\n"
        "    private val metadataSerializer = MapSerializer(String.serializer(), SavedSongMetadata.serializer())\n"
        "    private val collectionSerializer = MapSerializer(String.serializer(), SavedCollection.serializer())\n"), (
        "    private const val TAG = \"Laya\"\n"),
        "Downloads record fields")
    s = _drop_text(s, (
        "    fun init(context: Context) {\n"
        "        prefs = context.getSharedPreferences(\"laya_settings\", Context.MODE_PRIVATE)\n"
        "        _saved.value = runCatching {\n"
        "            json.decodeFromString(serializer, prefs.getString(KEY_SAVED, null) ?: \"{}\")\n"
        "        }.getOrDefault(emptyMap())\n"
        "        _savedMetadata.value = runCatching {\n"
        "            json.decodeFromString(metadataSerializer, prefs.getString(KEY_SAVED_METADATA, null) ?: \"{}\")\n"
        "        }.getOrDefault(emptyMap())\n"
        "        _collections.value = runCatching {\n"
        "            json.decodeFromString(collectionSerializer, prefs.getString(KEY_SAVED_COLLECTIONS, null) ?: \"{}\")\n"
        "        }.getOrDefault(emptyMap())\n"
        "    }\n\n"),
        "Downloads.init")
    s = _drop_text(s, "    private const val KEY_SAVED = \"downloaded_tracks\"\n",
                   "Downloads KEY_SAVED")
    s = _drop_text(s, (
        "            if (::prefs.isInitialized) {\n"
        "                prefs.edit()\n"
        "                    .putString(KEY_SAVED_COLLECTIONS, json.encodeToString(collectionSerializer, map))\n"
        "                    .apply()\n"
        "            }\n"),
        "Downloads collections persistence")
    s = _drop_text(s, (
        "        if (!::prefs.isInitialized) return\n"
        "        synchronized(recordLock) {\n"
        "            prefs.edit()\n"
        "                .putString(KEY_SAVED, json.encodeToString(serializer, savedMap))\n"
        "                .putString(KEY_SAVED_METADATA, json.encodeToString(metadataSerializer, metaMap))\n"
        "                .apply()\n"
        "        }\n"),
        "Downloads record persistence")
    s = _blank_body(s,
        "    fun enqueue(context: Context, song: Song, from: String? = null)",
        "", "Downloads.enqueue")
    write(p, s)
    log("downloads", "the download record has no init, no JSON blobs and no queue: enqueue is a no-op")

    # ── the launch init: gone, with the record it decoded ────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)
    s = _drop_text(s, "import com.music.laya.download.Downloads\n", "LayaApplication Downloads import")
    s = _swap_text(s, (
        "        // Lyrics kept for downloads, the provider picked per song, and the writer that puts a pick into the file.\n"
        "        com.music.laya.data.lyrics.SavedLyrics.install(java.io.File(filesDir, \"saved-lyrics\").toOkioPath())\n"
        "        com.music.laya.data.lyrics.LyricsPicks.install(java.io.File(filesDir, \"lyrics-picks.tsv\").toOkioPath())\n"
        "        com.music.laya.data.lyrics.SavedLyrics.fileWriter = { id, lines ->\n"
        "            com.music.laya.download.Downloads.rewriteLyrics(this, id, lines)\n"
        "        }\n"), (
        "        // Lyrics kept for downloads, the provider picked per song, and the writer that puts a pick into the file.\n"
        "        com.music.laya.data.lyrics.SavedLyrics.install(java.io.File(filesDir, \"saved-lyrics\").toOkioPath())\n"
        "        com.music.laya.data.lyrics.LyricsPicks.install(java.io.File(filesDir, \"lyrics-picks.tsv\").toOkioPath())\n"),
        "LayaApplication download lyric writer")
    s = _swap_text(s, (
        "        // What's already saved to Downloads, so the song menu can say so\n"
        "        // without a media-store query per row.\n"
        "\n"
        "        // Decoding the download record is three JSON blobs whose size follows the\n"
        "        // size of the listener's download library. It runs on its own thread and is\n"
        "        // joined before onCreate returns, so nothing after startup sees it half\n"
        "        // loaded while the first frame is not waiting on the decode itself.\n"
        "        val downloadsInit = thread(name = \"startup-records\") {\n"
        "            Downloads.init(this)\n"
        "            // The YouTube upload each source row was matched to. Its prefs file is\n"
        "            // read and parsed on the calling thread and `prefs.all` copies every\n"
        "            // entry, so it opens here with the download record — off the main\n"
        "            // thread, and joined with it below before anything can read it.\n"
        "            com.music.laya.playback.YouTubeOriginals.init(this)\n"
        "        }\n"), (
        "        // The YouTube upload each source row was matched to. Its prefs file is\n"
        "        // read and parsed on the calling thread and `prefs.all` copies every\n"
        "        // entry, so it opens here — off the main thread, and joined with it\n"
        "        // below before anything can read it.\n"
        "        val recordsInit = thread(name = \"startup-records\") {\n"
        "            com.music.laya.playback.YouTubeOriginals.init(this)\n"
        "        }\n"),
        "LayaApplication Downloads.init at launch")
    s = _swap_text(s, "        downloadsInit.join()\n", "        recordsInit.join()\n",
                   "LayaApplication records join")
    write(p, s)
    log("downloads", "no Downloads.init at launch; the startup-records thread opens only the YouTube originals")

    # ── the foreground service: its manifest entry and its file ──────────
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    s = _drop_text(s, (
        "\n        <!--\n"
        "          Downloads. Not exported: it is started by the app and by its own\n"
        "          cancel action, and nothing outside has any business queueing work.\n"
        "        -->\n"
        "        <service\n"
        "            android:name=\".download.DownloadService\"\n"
        "            android:exported=\"false\"\n"
        "            android:foregroundServiceType=\"dataSync\" />\n"), "manifest DownloadService")
    write(p, s)
    for rel in (
        "app/src/main/java/com/music/laya/download/DownloadService.kt",
        "app/src/main/java/com/music/laya/ui/components/DownloadManagerSheet.kt",
    ):
        if not delete_path(root, rel):
            raise RuleError(f"downloads: expected file not found: {rel}")
    log("downloads", "DownloadService and the download manager sheet are deleted")

    # ── the song menu's download row ─────────────────────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/SongActionsSheet.kt")
    s = read(p)
    s = _drop_lines(s, "        DownloadRow(song, palette, isOffline, onDownload)",
                    "SongActionsSheet DownloadRow call")
    s = _drop_decl(s,
        "private fun DownloadRow(song: Song, palette: ArtworkPalette, isOffline: Boolean, onDownload: () -> Unit)",
        "DownloadRow")
    write(p, s)

    # ── the release menu's download rows ─────────────────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/BrowseActionsSheet.kt")
    s = read(p)
    s = drop_block(s, r"onDownloadAll\?\.let \{ download ->", "release download-all row")
    s = drop_block(s, r"if \(onDeleteDownload != null\) \{", "release delete-download row")
    write(p, s)

    # ── the release header's download button ─────────────────────────────
    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/DetailScreen.kt")
    s = read(p)
    s = _drop_text(s,
        "                        onDownloadAll = folder?.onDownload?.let { download -> { download(songs) } },\n",
        "DetailScreen onDownloadAll pass")
    s = _drop_text(s, (
        "                    // The song cache's copies, saved to Downloads in one go —\n"
        "                    // from disk, so it works offline. See [LocalFolder.onDownload].\n"),
        "DetailScreen download button comment")
    s = drop_block(s, r"onDownloadAll\?\.let \{", "DetailScreen download button")
    write(p, s)

    # ── the settings group: download quality, Wi-Fi only, export ─────────
    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    s = read(p)
    s = _drop_text(s, (
        "        // Its own group rather than rows bolted onto the two above, because a\n"
        "        // download is not a third kind of connection. The ceilings answer \"what\n"
        "        // does this minute cost\"; these answer \"what am I keeping, and when may\n"
        "        // it be fetched\" — and those two questions only make sense read\n"
        "        // together, which is what puts them side by side here.\n"),
        "SettingsSheet downloads group comment")
    s = drop_block(s,
        r"if \(host\.hasDownloads\) SearchableSettingsGroup\(search, SettingsCategory\.STORAGE, header = stringResource\(Res\.string\.downloads\)\) \{",
        "SettingsSheet downloads group")
    s = _drop_lines(s, "    var pickingDownloadQuality by remember { mutableStateOf(false) }",
                    "SettingsSheet download quality state")
    s = drop_block(s, r"if \(pickingDownloadQuality\) \{", "SettingsSheet download quality sheet")
    write(p, s)

    # ── the Library page's Downloads folder and On-device shelf ──────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/screens/LibraryPhoneParts.kt")
    s = read(p)
    s = _drop_text(s, (
        "        link(\n"
        "            stringResource(R.string.downloads),\n"
        "            stringResource(R.string.downloaded_songs),\n"
        "            \"local:downloads\",\n"
        "        ),\n"), "LibraryPhoneParts Downloads link")
    s = _blank_body(s,
        "fun libraryDeviceItems(downloadedReleases: List<SavedCollection>): List<ShelfItem>",
        "return emptyList()", "libraryDeviceItems")
    s = _drop_lines(s, '    "local:downloads" -> Icons.Rounded.Download',
                    "deviceFolderIcon Downloads")
    write(p, s)

    # ── a device folder's download buttons ───────────────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/screens/LocalFolder.kt")
    s = read(p)
    s = _drop_text(s, (
        "                    trailing = folder.onDownload?.let { download ->\n"
        "                        { RowDownloadButton(song, palette) { download(listOf(song)) } }\n"
        "                    },\n"), "LocalFolder row download button")
    s = drop_block(s, r"folder\.onDownload\?\.let \{ download ->",
                   "LocalFolder selection download action")
    s = _drop_decl(s,
        "private fun RowDownloadButton(song: Song, palette: ArtworkPalette, onDownload: () -> Unit)",
        "RowDownloadButton")
    write(p, s)

    # ── the row badge that marks a downloaded track ──────────────────────
    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/components/Common.kt")
    s = read(p)
    s = _blank_body(s,
        "fun DownloadedBadge(videoId: String, tint: Color, modifier: Modifier = Modifier)",
        "", "DownloadedBadge")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/AndroidAppUiHost.kt")
    s = read(p)
    s = _drop_text(s, "import com.music.laya.download.Downloads\n", "AndroidAppUiHost Downloads import")
    s = _swap_text(s, (
        "    @Composable\n"
        "    override fun downloadedIds(): Set<String> {\n"
        "        val saved by Downloads.saved.collectAsStateWithLifecycle()\n"
        "        return saved.keys\n"
        "    }\n"), (
        "    @Composable\n"
        "    override fun downloadedIds(): Set<String> = emptySet()\n"),
        "AndroidAppUiHost downloadedIds")
    write(p, s)

    # ── the top-bar download manager and its sheet ───────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    for imp in (
        "import com.music.laya.download.DownloadSession\n",
        "import com.music.laya.ui.components.DownloadManagerSheet\n",
        "import com.music.laya.ui.components.TopBarDownloadButton\n",
    ):
        s = _drop_text(s, imp, f"MainActivity import {imp.strip()}")
    s = _drop_text(s, (
        "    /**\n"
        "     * Whether the download manager is open.\n"
        "     *\n"
        "     * Not [rememberSaveable]: the list behind it does not survive the process\n"
        "     * either (see [com.music.laya.download.DownloadSession]), and a sheet\n"
        "     * restored over an empty one would be a manager with nothing to manage.\n"
        "     */\n"
        "    var showDownloadManager by remember { mutableStateOf(false) }\n"),
        "MainActivity showDownloadManager")
    s = _drop_text(s, (
        "                            // Left of the account photo, and only there while\n"
        "                            // there is a batch to report on — see\n"
        "                            // [TopBarDownloadButton], which decides that for\n"
        "                            // itself rather than being told.\n"
        "                            TopBarDownloadButton(onClick = { showDownloadManager = true })\n"),
        "MainActivity TopBarDownloadButton")
    s = _drop_text(s, (
        "        // ---- Download manager ----\n"
        "        // The batch view of what the top-bar indicator is counting. Dismissing\n"
        "        // it is what marks the batch seen, and marking it on the way *out*\n"
        "        // rather than on the way in is deliberate: it is the outcome the user is\n"
        "        // signing off on, and while the sheet is up there may not be one yet.\n"
        "        if (showDownloadManager) {\n"
        "            val closeDownloadManager = {\n"
        "                showDownloadManager = false\n"
        "                DownloadSession.markSeen()\n"
        "            }\n"
        "            BackHandler(onBack = closeDownloadManager)\n"
        "            ModalBottomSheet(\n"
        "                onDismissRequest = closeDownloadManager,\n"
        "                containerColor = MaterialTheme.colorScheme.background,\n"
        "            ) {\n"
        "                DownloadManagerSheet(onDismiss = closeDownloadManager)\n"
        "            }\n"
        "        }\n"
        "\n"), "MainActivity download manager sheet")
    write(p, s)

    # ── the WebDAV notification's doc no longer points at the deleted service ─
    p = os.path.join(root, "app/src/main/java/com/music/laya/data/webdav/WebDavUploadNotifications.kt")
    s = read(p)
    s = _swap_text(s,
        "    /** Distinct from downloads', which [DownloadService][com.music.laya.download.DownloadService] owns. */\n",
        "    /** Its own notification channel. */\n",
        "WebDavUploadNotifications DownloadService doc")
    write(p, s)

    # ── the Android Auto Downloads folder ────────────────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/playback/PlaybackService.kt")
    s = read(p)
    s = _drop_lines(s,
        "createFolderItem(MEDIA_DOWNLOADS_ID, getString(R.string.downloads), folderType = MediaMetadata.MEDIA_TYPE_FOLDER_MIXED),",
        "PlaybackService Android Auto Downloads folder")
    write(p, s)

    log("downloads", "download rows, buttons, settings group, Library folder, "
                     "download manager sheet and Android Auto folder removed")


def strip_launch_deferrals(root):
    """Defer the remaining launch work: account, playlists, artist signatures, InnerTubeX warm-up.

    * `MainViewModel.init` called `loadAccount()` and `loadPlaylists()` beside
      Home and the library — two more Innertube requests at cold start. They now
      load on first use: `onAccountShown()` when Settings, Account & scrobbling
      or the account switcher opens, and `loadPlaylists()` where the playlist
      picker or the Library tab already asks for them.
    * `LayaApplication.onCreate` launched `ArtistSignatureRepository.refreshServer()`
      and `Innertube.ensureSessionScope()` on Dispatchers.IO. The signature
      health check now runs once, from `ensureServer()`, when an artist header
      or the signature editor is first used. The session scope is already
      settled by every request path that needs it (`ensureSessionScope()` is
      called before each one), so the launch call was redundant.
    * `InnerTubeXResolver.init` scheduled its `warm(WARM_DELAY_MS)` — a visitor
      data fetch and player-config prep two seconds after init, which is the
      unnamed `pool-3-thread-1` worker that had no BitChord equivalent (BitChord
      does not use InnerTubeX). The extractor already sets the visitor data and
      locale before each extraction and fetches the player config on demand;
      `warm(0)` still runs on session change and on a failed extraction retry.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "        if (_signedIn.value) {\n"
        "            loadLibrary()\n"
        "            loadAccount()\n"
        "            loadPlaylists()\n"
        "        }\n"), (
        "        if (_signedIn.value) {\n"
        "            loadLibrary()\n"
        "        }\n"),
        "MainViewModel init account/playlists")
    s = _swap_text(s, (
        "    fun loadPlaylists() {\n"
        "        if (!_signedIn.value || _playlistsLoading.value) return\n"
        "        val identity = listenerKey()\n"
        "        _playlistsLoading.value = true\n"
        "        viewModelScope.launch {\n"
        "            YtMusicRepository.userPlaylists().onSuccess { if (identity == listenerKey()) _playlists.value = it }\n"
        "            if (identity == listenerKey()) _playlistsLoading.value = false\n"
        "        }\n"
        "    }\n"), (
        "    fun loadPlaylists() {\n"
        "        playlistsRequested = true\n"
        "        if (!_signedIn.value || _playlistsLoading.value) return\n"
        "        val identity = listenerKey()\n"
        "        _playlistsLoading.value = true\n"
        "        viewModelScope.launch {\n"
        "            YtMusicRepository.userPlaylists().onSuccess { if (identity == listenerKey()) _playlists.value = it }\n"
        "            if (identity == listenerKey()) _playlistsLoading.value = false\n"
        "        }\n"
        "    }\n"
        "\n"
        "    private var playlistsRequested = false\n"
        "\n"
        "    /** Call when a playlist surface opens; the account's playlists wait for one. */\n"
        "    fun onPlaylistsShown() {\n"
        "        if (playlistsRequested) return\n"
        "        loadPlaylists()\n"
        "    }\n"),
        "MainViewModel onPlaylistsShown")
    s = _swap_text(s, (
        "    }\n"
        "\n"
        "    /**\n"
        "     * A feed that can be pulled down to refresh."), (
        "    }\n"
        "\n"
        "    private var accountRequested = false\n"
        "\n"
        "    /** Call when an account surface opens; the account waits for one. */\n"
        "    fun onAccountShown() {\n"
        "        if (accountRequested) return\n"
        "        accountRequested = true\n"
        "        loadAccount()\n"
        "    }\n"
        "\n"
        "    /**\n"
        "     * A feed that can be pulled down to refresh."),
        "MainViewModel onAccountShown")
    write(p, s)
    log("launch", "the account and playlists load on first use, not at launch")

    # the account surface asks for it
    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _swap_text(s, (
        "    val account by viewModel.account.collectAsStateWithLifecycle()\n"), (
        "    val account by viewModel.account.collectAsStateWithLifecycle()\n"
        "    // The account is read when a surface that shows it opens, not at launch.\n"
        "    LaunchedEffect(route, showAccountSelector) {\n"
        "        if (route == AppRoute.Settings || route == AppRoute.AccountScrobbling || showAccountSelector) {\n"
        "            viewModel.onAccountShown()\n"
        "        }\n"
        "    }\n"),
        "MainActivity onAccountShown")
    write(p, s)

    # the two Dispatchers.IO launches at the top of onCreate
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)
    s = _drop_text(s,
        "            CoroutineScope(Dispatchers.IO).launch { Innertube.ensureSessionScope() }\n",
        "LayaApplication ensureSessionScope launch")
    s = _drop_text(s, (
        "        // Falls back to the built-in signature server when a saved one is down.\n"
        "        CoroutineScope(Dispatchers.IO).launch { com.music.laya.data.canvas.ArtistSignatureRepository.refreshServer() }\n"),
        "LayaApplication refreshServer launch")
    write(p, s)
    log("launch", "no ensureSessionScope or artist-signature health check at launch")

    # the signature health check, on first use of a signature surface
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/canvas/ArtistSignatures.kt")
    s = read(p)
    s = _swap_text(s, (
        "    /** `true` when `GET base/v1/health` answers 2xx. Never throws. */\n"), (
        "    private var serverChecked = false\n"
        "\n"
        "    /** Checks the server once, when a signature surface is first used — not at launch. */\n"
        "    suspend fun ensureServer() {\n"
        "        if (!AppSettings.signatureApiEnabled.value || serverChecked) return\n"
        "        serverChecked = true\n"
        "        refreshServer()\n"
        "    }\n"
        "\n"
        "    /** `true` when `GET base/v1/health` answers 2xx. Never throws. */\n"),
        "ArtistSignatureRepository.ensureServer")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/ArtistSignatureState.kt")
    s = read(p)
    s = _swap_text(s, (
        "        if (!ready) return@LaunchedEffect\n"
        "        val base = ArtistSignatureRepository.effectiveBaseUrl(enabled, baseUrl)\n"), (
        "        if (!ready) return@LaunchedEffect\n"
        "        ArtistSignatureRepository.ensureServer()\n"
        "        val base = ArtistSignatureRepository.effectiveBaseUrl(enabled, baseUrl)\n"),
        "ArtistSignatureState ensureServer")
    write(p, s)

    # InnerTubeX: no warm-up at init
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/innertube/InnerTubeXResolver.kt")
    s = read(p)
    s = _swap_text(s, (
        "        scope.launch {\n"
        "            cipherService.setPreprocessedPlayerCache(::readPlayer, ::writePlayer)\n"
        "            warm(WARM_DELAY_MS)\n"
        "        }\n"), (
        "        scope.launch {\n"
        "            cipherService.setPreprocessedPlayerCache(::readPlayer, ::writePlayer)\n"
        "        }\n"),
        "InnerTubeXResolver init warm-up")
    write(p, s)
    log("launch", "InnerTubeX no longer warms at launch; the extractor warms on demand")


def strip_launch_refresh(root):
    """No automatic catalog refresh at launch for a returning listener.

    A fresh start (nobody signed in, nothing on screen yet) still loads Home —
    it would otherwise be empty. A returning listener's launch does not fetch
    the catalog: Home waits for a user action — switching to its tab, a pull to
    refresh, or the retry/refresh button — and the observer that marks Home
    stale on a play no longer does so during the launch composition. Spotify's
    Home rows likewise wait for the pull gesture (or a sign-in during the
    session) instead of refetching on first composition.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "    init {\n"
        "        // The lyrics the player settled on, handed to the lock screen so both show the same.\n"), (
        "    /** Whether a returning listener's Home waits for a user action to load. */\n"
        "    private var homeDeferredForProfile = false\n"
        "\n"
        "    /** Whether the launch's first Home composition has been seen. */\n"
        "    private var homeShownOnce = false\n"
        "\n"
        "    init {\n"
        "        // The lyrics the player settled on, handed to the lock screen so both show the same.\n"),
        "MainViewModel home flags before init")
    s = _swap_text(s, (
        "        startSearchPipeline()\n"
        "        startSuggestPipeline()\n"
        "        startTypeaheadMediaPipeline()\n"
        "        loadHome()\n"), (
        "        startSearchPipeline()\n"
        "        startSuggestPipeline()\n"
        "        startTypeaheadMediaPipeline()\n"
        "        // A fresh start loads Home straight away — there is nothing on screen yet.\n"
        "        // A returning listener's catalog waits for a user action (a tab switch, a\n"
        "        // pull to refresh, the refresh button): no fetch at launch.\n"
        "        if (_signedIn.value) {\n"
        "            homeDeferredForProfile = true\n"
        "        } else {\n"
        "            loadHome()\n"
        "        }\n"),
        "MainViewModel launch Home load")
    s = _swap_text(s, (
        "            PlaybackTracker.registeredPlays.drop(1).collect { homeStale = true }\n"),
        "            PlaybackTracker.registeredPlays.drop(1).collect { if (homeShownOnce) homeStale = true }\n",
        "MainViewModel PlaybackTracker observer")
    s = _swap_text(s, (
        "    /** Call when the home tab becomes visible. */\n"
        "    fun onHomeShown() {\n"
        "        if (!homeStale) return\n"
        "        homeStale = false\n"
        "        // A first load already in flight will pick the new play up by itself.\n"
        "        if (_home.value is UiState.Success) refresh(Feed.HOME)\n"
        "    }\n"), (
        "    /** Call when the home tab becomes visible. */\n"
        "    fun onHomeShown() {\n"
        "        val launchComposition = !homeShownOnce\n"
        "        homeShownOnce = true\n"
        "        if (launchComposition) {\n"
        "            // Opening the app is not a refresh gesture: a returning listener's\n"
        "            // catalog was left for a tab switch, a pull or the refresh button.\n"
        "            if (homeDeferredForProfile) {\n"
        "                homeStale = false\n"
        "                return\n"
        "            }\n"
        "        } else if (homeDeferredForProfile) {\n"
        "            // The tab was switched back to: a user action, so load what the\n"
        "            // launch skipped.\n"
        "            homeDeferredForProfile = false\n"
        "            if (_home.value !is UiState.Success) {\n"
        "                homeStale = false\n"
        "                loadHome()\n"
        "                return\n"
        "            }\n"
        "        }\n"
        "        if (!homeStale) return\n"
        "        homeStale = false\n"
        "        // A first load already in flight will pick the new play up by itself.\n"
        "        if (_home.value is UiState.Success) refresh(Feed.HOME)\n"
        "    }\n"),
        "MainViewModel onHomeShown gate")
    write(p, s)

    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/HomeScreen.kt")
    s = read(p)
    s = _swap_text(s,
        "    if (customizable) LaunchedEffect(spotifyConnected) { SpotifyHomeFeed.refresh(spotifyConnected) }\n",
        "    // A returning Spotify session does not refetch its rows at launch; the pull\n"
        "    // gesture below, or signing in during the session, does.\n"
        "    var spotifyFeedSeen by remember { mutableStateOf(false) }\n"
        "    if (customizable) LaunchedEffect(spotifyConnected) {\n"
        "        if (spotifyFeedSeen || !spotifyConnected) SpotifyHomeFeed.refresh(spotifyConnected)\n"
        "        spotifyFeedSeen = true\n"
        "    }\n",
        "HomeScreen Spotify Home refresh")
    write(p, s)
    log("refresh", "a returning listener's Home and Spotify rows wait for a user action at launch")


def strip_cache_floor(root):
    """The audio cache limit can go down to 256 MB; the default stays 512 MB.

    The floor was the default itself, so 512 MB was the smallest limit the
    setting allowed. `MIN_CACHE_LIMIT_BYTES` (256 MB) becomes the floor in
    `clampCacheLimit` and in the settings slider, and the evictor already
    follows the setting: `AudioCache.init` seeds `DynamicLruCacheEvictor.maxBytes`
    from `audioCacheLimitBytes` and its collector applies a new limit at once
    (`applyNow`), so a lowered limit really evicts the cache down to it.
    """
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/AppSettings.kt")
    s = read(p)
    s = _swap_text(s, (
        "    const val DEFAULT_CACHE_LIMIT_BYTES = 512L * 1024 * 1024\n"
        "    const val MAX_CACHE_LIMIT_BYTES = 10L * 1024 * 1024 * 1024\n"), (
        "    /** The lowest limit the setting offers; the default stays 512 MB. */\n"
        "    const val MIN_CACHE_LIMIT_BYTES = 256L * 1024 * 1024\n"
        "    const val DEFAULT_CACHE_LIMIT_BYTES = 512L * 1024 * 1024\n"
        "    const val MAX_CACHE_LIMIT_BYTES = 10L * 1024 * 1024 * 1024\n"),
        "AppSettings MIN_CACHE_LIMIT_BYTES")
    s = _swap_text(s, (
        "    /**\n"
        "     * Clamped to [DEFAULT_CACHE_LIMIT_BYTES]..[MAX_CACHE_LIMIT_BYTES] — the floor is the default, not zero.\n"
        "     * Anything past [MAX_CACHE_LIMIT_BYTES] is [UNLIMITED_CACHE_LIMIT_BYTES].\n"
        "     */\n"), (
        "    /**\n"
        "     * Clamped to [MIN_CACHE_LIMIT_BYTES]..[MAX_CACHE_LIMIT_BYTES] — the floor is 256 MB, not zero.\n"
        "     * Anything past [MAX_CACHE_LIMIT_BYTES] is [UNLIMITED_CACHE_LIMIT_BYTES].\n"
        "     */\n"),
        "AppSettings cache limit KDoc")
    s = _swap_text(s, (
        "    private fun clampCacheLimit(value: Long): Long =\n"
        "        if (value > MAX_CACHE_LIMIT_BYTES) UNLIMITED_CACHE_LIMIT_BYTES\n"
        "        else value.coerceAtLeast(DEFAULT_CACHE_LIMIT_BYTES)\n"), (
        "    private fun clampCacheLimit(value: Long): Long =\n"
        "        if (value > MAX_CACHE_LIMIT_BYTES) UNLIMITED_CACHE_LIMIT_BYTES\n"
        "        else value.coerceAtLeast(MIN_CACHE_LIMIT_BYTES)\n"),
        "AppSettings clampCacheLimit")
    write(p, s)

    p = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    s = read(p)
    s = _swap_text(s, (
        "                    valueRange = (AppSettings.DEFAULT_CACHE_LIMIT_BYTES / (1024 * 1024)).toFloat()..\n"
        "                        CACHE_UNLIMITED_STOP_MB.toFloat(),\n"), (
        "                    valueRange = (AppSettings.MIN_CACHE_LIMIT_BYTES / (1024 * 1024)).toFloat()..\n"
        "                        CACHE_UNLIMITED_STOP_MB.toFloat(),\n"),
        "SettingsSheet cache limit slider floor")
    write(p, s)
    log("cache", "the audio cache limit goes down to 256 MB (default 512 MB), evicted at once when lowered")



def strip_cast_and_wear(root):
    """Remove Google Play Services: the Cast sender and the watch app bridge.

    `com.google.android.gms:play-services-cast-framework` and
    `com.google.android.gms:play-services-wearable` both ride on the Play
    services base, and that base is what put `firebase-encoders*.properties`
    and `play-services*.properties` into the APK. The features go with the
    dependency: the cast package, the Cast dialog, the wear package and the
    Wear OS settings page are deleted, the Cast options provider and the watch
    command service leave the manifest, and every call site — the player, the
    service, the output sheet, the volume keys, the settings — loses the call
    instead of getting a stub. What is left is a phone that plays on the phone,
    so the session player's remote-speaker plumbing goes too: with no receiver
    to report for, its clock overrides and its volume routing were branches on
    a speaker that can no longer exist.
    """
    # What only the two features used, in :app: the Cast router they sat on,
    # the watch Data Layer's remote-launch helper, and the ADB client the
    # phone used to install the watch app.
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    s = _drop_text(s, (
        "    // ---- Casting: Google Cast sender + the route discovery it sits on ----\n"
        "    // The framework and the router only. media3-cast is left out on purpose:\n"
        "    // its CastPlayer hands the receiver whatever URI a MediaItem carries, and\n"
        "    // ours are `laya://` addresses that only the service's resolver can\n"
        "    // turn into a real stream — see "
        "[com.music.laya.playback.cast.CastPlayback].\n"
        '    implementation("com.google.android.gms:play-services-cast-framework:22.2.0")\n'
        '    implementation("androidx.mediarouter:mediarouter:1.8.1")\n'
        "\n"), "the Cast dependency block")
    s = _drop_text(s, (
        "    // ---- The watch app (wearos/): Data Layer state out, commands in ----\n"
        "    // See com.music.laya.wear.WearBridge. Rides on the Play services base\n"
        "    // the Cast framework already brings, so it adds very little.\n"
        '    implementation("com.google.android.gms:play-services-wearable:20.0.1")\n'
        "    // Opens the watch app after an update, so its install prompt is on screen.\n"
        '    implementation("androidx.wear:wear-remote-interactions:1.1.0")\n'
        "\n"), "the watch Data Layer dependency block")
    s = _drop_text(s, (
        '    // ---- "Laya for Wear OS": the first install onto a watch ----\n'
        "    // Without the Play Store only ADB can install on a watch, so this phone is\n"
        "    // the ADB client, over the watch's Wireless debugging — see WatchInstaller.\n"
        "    // GPL-3.0/Apache-2.0 dual-licensed. Its own BouncyCastle (jdk15to18) is the\n"
        "    // same classes as the jdk18on one SMBJ already brings, so it is excluded;\n"
        "    // bcpkix supplies the certificate the ADB client identifies itself with.\n"
        '    implementation("com.github.MuntashirAkon:libadb-android:3.1.1") {\n'
        '        exclude(group = "org.bouncycastle")\n'
        "    }\n"
        '    implementation("org.conscrypt:conscrypt-android:2.5.3")\n'
        '    implementation("org.bouncycastle:bcpkix-jdk18on:1.85")\n'
        "\n"), "the watch installer dependency block")
    write(p, s)
    log("gms", ":app drops the Cast router, the watch Data Layer helper and the watch "
               "installer's ADB client with them")

    # ── the dependency, in every module that declares it ────────────────
    # :app's two went with the blocks above. The TV and watch modules declare
    # their own, and a rename there would quietly leave Play services in.
    for mod in ("tv", "wearos"):
        f = os.path.join(root, mod, "build.gradle.kts")
        t = read(f)
        t2, n = re.subn(r'\n[ \t]*[a-z]*[Ii]mplementation\("com\.google\.android\.gms:[^\n]*', "", t)
        if n != 1:
            raise RuleError(f"gms: expected 1 play-services dependency in :{mod}, found {n}")
        write(f, t2)
        log("gms", f"dropped the play-services dependency from :{mod}")
    left = [mod for mod in sorted(os.listdir(root))
            if os.path.exists(os.path.join(root, mod, "build.gradle.kts"))
            and "com.google.android.gms" in read(os.path.join(root, mod, "build.gradle.kts"))]
    if left:
        raise RuleError(f"gms: play-services is still declared in {', '.join(left)}")

    # ── the source that spoke to Play services ──────────────────────────
    for rel in (
        "app/src/main/java/com/music/laya/playback/cast",
        "app/src/main/java/com/music/laya/ui/components/CastDialog.kt",
        "app/src/main/java/com/music/laya/wear",
        "app/src/main/java/com/music/laya/ui/screens/WearOsSettings.kt",
    ):
        if not delete_path(root, rel):
            raise RuleError(f"cast/wear: {rel} is missing")
    log("gms", "deleted the cast package (CastController, CastPlayback, CastOptionsProvider, "
               "RemoteSpeaker), CastDialog.kt, the wear package (WearBridge, WatchInstaller, "
               "WatchOutputState, WatchInstallTypes) and WearOsSettings.kt")

    # ── the manifest components ─────────────────────────────────────────
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    s = _drop_text(s, (
        "        <!-- Where the Cast framework asks how this app wants to cast. -->\n"
        "        <meta-data\n"
        '            android:name="com.google.android.gms.cast.framework'
        '.OPTIONS_PROVIDER_CLASS_NAME"\n'
        '            android:value="com.music.laya.playback.cast.CastOptionsProvider" />\n'),
        "the Cast options provider meta-data")
    s = _drop_text(s, (
        "        <!--\n"
        "          Commands from the Laya watch app (wearos/). Exported because Play\n"
        "          services binds it; only messages from the same package and signing key\n"
        "          on a paired watch are ever delivered, and only under this path.\n"
        "        -->\n"
        "        <service\n"
        '            android:name=".wear.WearCommandService"\n'
        '            android:exported="true">\n'
        "            <intent-filter>\n"
        '                <action android:name="com.google.android.gms.wearable'
        '.MESSAGE_RECEIVED" />\n'
        "                <data\n"
        '                    android:host="*"\n'
        '                    android:pathPrefix="/laya/command"\n'
        '                    android:scheme="wear" />\n'
        "            </intent-filter>\n"
        "            <!-- The watch's player reading a track through the phone. -->\n"
        "            <intent-filter>\n"
        '                <action android:name="com.google.android.gms.wearable'
        '.CHANNEL_EVENT" />\n'
        "                <data\n"
        '                    android:host="*"\n'
        '                    android:pathPrefix="/laya/stream"\n'
        '                    android:scheme="wear" />\n'
        "            </intent-filter>\n"
        "        </service>\n"), "the watch command service")
    write(p, s)
    log("gms", "manifest: the Cast options provider meta-data and the watch command service "
               "removed")

    # ── PlaybackService: the receivers, and the calls that drove them ───
    p = os.path.join(root, "app/src/main/java/com/music/laya/playback/PlaybackService.kt")
    s = read(p)
    for imp in (
        "import com.music.laya.playback.cast.CastController",
        "import com.music.laya.playback.cast.CastPlayback",
        "import com.music.laya.playback.cast.CastSink",
        "import com.music.laya.playback.cast.RemoteSpeaker",
        "import com.music.laya.playback.cast.Speakers",
        "import com.music.laya.playback.cast.CastStream",
        "import com.music.laya.wear.WearBridge",
    ):
        s = _drop_lines(s, imp, imp)

    # the resolver kept only to hand a receiver a URL
    s = _drop_text(s, (
        "    /**\n"
        "     * The stream resolver the player's own data source runs, kept so a Cast\n"
        "     * receiver can be handed the URL it would have produced — see\n"
        "     * [resolveForCast]. Null until [onCreate] has built it.\n"
        "     */\n"
        "    private var streamResolver: ResolvingDataSource.Resolver? = null\n"
        "\n"), "the streamResolver field")
    s = _drop_text(s, "        this.streamResolver = streamResolver\n", "the streamResolver assignment")

    # the two speakers and the one the session player reported
    s = _drop_text(s, (
        "    /**\n"
        "     * What plays on a Cast receiver, when the music is on one. The phone's\n"
        "     * player keeps the queue and is held paused; this is what the session\n"
        "     * player answers with in the meantime. See [CastPlayback].\n"
        "     */\n"
        "    private val castPlayback = CastPlayback(\n"
        "        scope = scope,\n"
        "        localPlayer = { player },\n"
        "        resolve = ::resolveForCast,\n"
        "        say = { message -> Toast.makeText(applicationContext, message, "
        "Toast.LENGTH_SHORT).show() },\n"
        "    )\n"
        "\n"
        "    /**\n"
        "     * The Laya watch app as the speaker — the same model as Cast: the phone\n"
        "     * keeps the queue paused, the watch plays it and owns the clock. See\n"
        "     * [WearBridge.createSpeaker].\n"
        "     */\n"
        "    private val watchSpeaker by lazy {\n"
        "        WearBridge.createSpeaker(this, scope, localPlayer = { player }, "
        "onChanged = { publishWidgetState() })\n"
        "    }\n"
        "\n"
        "    /** Every remote speaker, as the one the session player reports. */\n"
        "    private val speakers by lazy { Speakers(listOf(castPlayback, watchSpeaker)) }\n"
        "\n"), "the castPlayback, watchSpeaker and speakers fields")

    # the transitions told to them
    s = _drop_text(s, (
        "            // Something started the phone's own player while a receiver is the\n"
        "            // speaker — an internal path, since the session player's door\n"
        "            // already sends a listener's play to the receiver. The phone goes\n"
        "            // quiet again and the receiver is asked instead.\n"
        "            if (playWhenReady) player?.let(speakers::onLocalStartedPlaying)\n"),
        "onLocalStartedPlaying")
    s = _drop_text(s, (
        "            // A receiver, if it is the speaker, is put on whatever became\n"
        "            // current — or it is the one that moved, and this is the phone\n"
        "            // catching up, which [CastPlayback] tells apart by track.\n"
        "            speakers.onLocalTransition(mediaItem, reason)\n"
        "\n"), "onLocalTransition")
    s = _drop_lines(s, "            speakers.onLocalRepeatChanged(repeatMode)", "onLocalRepeatChanged")
    s = _drop_lines(s, "                speakers.onLocalQueueChanged()", "onLocalQueueChanged")

    # the watch's republishes and the session that held the service in the foreground
    s = _drop_text(s, (
        "                // The watch extrapolates its progress ring from the last\n"
        "                // position it was given, the same way Discord does.\n"
        "                WearBridge.republish(this@PlaybackService, exoPlayer)\n"),
        "the watch republish on seek")
    s = _drop_lines(s, "player?.let { WearBridge.republish(this@PlaybackService, it) }",
                    "the watch republish on repeat change")
    s = _drop_text(s, (
        "        // While the watch is the speaker this process serves its audio, and a\n"
        "        // paused service drops out of the foreground after ten minutes — after\n"
        "        // which Android may freeze the process mid-stream. Held up for the\n"
        "        // length of the session instead.\n"
        "        scope.launch {\n"
        "            WearBridge.watchSession.collect { onWatch ->\n"
        "                setForegroundServiceTimeoutMs(\n"
        "                    if (onWatch) WATCH_SESSION_FOREGROUND_MS else "
        "DEFAULT_FOREGROUND_SERVICE_TIMEOUT_MS,\n"
        "                )\n"
        "            }\n"
        "        }\n"), "the watch session foreground block")
    s = _drop_text(s, (
        "/** How long the service may stay in the foreground, paused, while the watch plays. */\n"
        "private const val WATCH_SESSION_FOREGROUND_MS = 6 * 60 * 60 * 1000L\n"
        "\n"), "WATCH_SESSION_FOREGROUND_MS")
    s = _drop_text(s, (
        "        // The watch, when it is the speaker, reads tracks through this same chain.\n"
        "        WearBridge.attachStreams(AudioCache.playbackFactory(defaultDataSourceFactory))\n"),
        "the watch streams")
    s = _drop_text(s, (
        "        // The watch app follows the widget — same moments, same snapshot.\n"
        "        WearBridge.publish(this, snapshot, reported, playing)\n"), "the watch publish")

    # Cast: the session that outlived the app, the bounded-context guard, the teardown
    s = _drop_text(s, (
        "        // Last, so a receiver that outlived the app is adopted by a service\n"
        "        // whose queue is already restored.\n"
        "        CastController.ensureStarted(this)\n"
        "        CastController.attach(castPlayback)\n"), "CastController.ensureStarted/attach")
    s = _drop_text(s, (
        "        if (CastController.state.value.casting || castPlayback.active) {\n"
        "            // MainActivity normally keeps Cast on the full-queue path. This\n"
        "            // closes the race where a receiver connects after the tap but\n"
        "            // before this session command is handled.\n"
        "            BoundedContextRequests.discard(requestToken)\n"
        "            return\n"
        "        }\n"), "the bounded-context Cast guard")
    s = _drop_text(s, (
        "            // A receiver left playing with nothing on the phone to drive it\n"
        "            // would run out its few queued tracks and stop on its own anyway;\n"
        "            // better to say so now than leave the TV on a casting screen.\n"
        "            if (castPlayback.active) CastController.disconnect(resumeHere = false)\n"),
        "the Cast disconnect on task removal")
    s = _drop_text(s, (
        "        WearBridge.attachStreams(null)\n"
        "        WearBridge.releaseSpeaker()\n"
        "        // Let go of the receiver's player but leave its session alone: a\n"
        "        // service that idles out while casting is not the listener choosing to\n"
        "        // stop, and the next one picks the session up where it was.\n"
        "        CastController.detach(castPlayback)\n"
        "        castPlayback.release()\n"), "the Cast and watch teardown in onDestroy")

    # resolveForCast: only a receiver asked for the resolved URL
    s = _drop_decl(s, "    private suspend fun resolveForCast(item: MediaItem): CastStream?",
                   "PlaybackService.resolveForCast")

    # ── SessionPlayer: the remote speaker it reported for ───────────────
    s = _drop_text(s, (
        "        /** Cast or the watch, whichever is the speaker — its clock is what this "
        "reports. */\n"
        "        private val cast: RemoteSpeaker,\n"), "SessionPlayer's cast parameter")
    s = _drop_lines(s, "        cast = speakers,", "SessionPlayer's cast argument")
    s = _swap_text(s, "    ) : ForwardingPlayer(player), CastSink {",
                   "    ) : ForwardingPlayer(player) {", "SessionPlayer's CastSink")
    s = _swap_text(s, (
        "        // The listeners registered through this wrapper, kept so the receiver's\n"
        "        // changes can be announced to them. The phone's own player never\n"
        "        // announces them — it is paused, and as far as it knows nothing is\n"
        "        // happening.\n"
        "        private val listeners = CopyOnWriteArraySet<Player.Listener>()\n"
        "        private var reportedPlayWhenReady = false\n"
        "        private var reportedPlaybackState = Player.STATE_IDLE\n"
        "        private var reportedIsPlaying = false\n"
        "\n"
        "        init {\n"
        "            cast.sink = this\n"
        "        }\n"
        "\n"),
        "        // The listeners registered through this wrapper, kept so a DAC coming or\n"
        "        // going can be announced to them. The phone's own player never announces\n"
        "        // that — its device volume is not the one the volume bar shows.\n"
        "        private val listeners = CopyOnWriteArraySet<Player.Listener>()\n"
        "\n", "SessionPlayer's listener bookkeeping")
    s = _drop_text(s, (
        "            val CAST_DEVICE: DeviceInfo = DeviceInfo.Builder(DeviceInfo.PLAYBACK_TYPE_REMOTE)\n"
        "                .setMinVolume(0)\n"
        "                .setMaxVolume(100)\n"
        "                .build()\n"
        "\n"
        "            /** A hardware key press, as a share of the receiver's range. */\n"
        "            const val VOLUME_STEP = 0.05f\n"
        "\n"), "SessionPlayer's receiver device and volume step")
    s = _swap_text(s, (
        "        /** The DAC's own volume stands in for the device's, unless a receiver is the "
        "speaker. */\n"
        "        private val dac: Boolean get() = !cast.active && DacVolume.level.value != null\n"),
        "        /** The DAC's own volume stands in for the device's. */\n"
        "        private val dac: Boolean get() = DacVolume.level.value != null\n",
        "SessionPlayer.dac")
    # The DAC still comes and goes under this wrapper, and the volume bar and the
    # notification have to hear about it. Told through the wrapper's own listener
    # set, as it was, with the receiver's half of it gone.
    s = _swap_text(s, (
        "        fun onDacVolumeChanged(routeChanged: Boolean) {\n"
        "            if (cast.active) return\n"
        "            if (routeChanged) {\n"
        "                val commands = availableCommands\n"
        "                listeners.forEach { it.onAvailableCommandsChanged(commands) }\n"
        "                val events = Player.Events(FlagSet.Builder().add("
        "Player.EVENT_AVAILABLE_COMMANDS_CHANGED).build())\n"
        "                listeners.forEach { it.onEvents(this, events) }\n"
        "                onRemoteRouteChanged()\n"
        "            } else {\n"
        "                onRemoteVolumeChanged()\n"
        "            }\n"
        "        }\n"),
        "        fun onDacVolumeChanged(routeChanged: Boolean) {\n"
        "            if (routeChanged) {\n"
        "                val commands = availableCommands\n"
        "                listeners.forEach { it.onAvailableCommandsChanged(commands) }\n"
        "                val events = Player.Events(FlagSet.Builder().add("
        "Player.EVENT_AVAILABLE_COMMANDS_CHANGED).build())\n"
        "                listeners.forEach { it.onEvents(this, events) }\n"
        "                val info = getDeviceInfo()\n"
        "                listeners.forEach { it.onDeviceInfoChanged(info) }\n"
        "                val infoEvents = Player.Events(FlagSet.Builder().add("
        "Player.EVENT_DEVICE_INFO_CHANGED).build())\n"
        "                listeners.forEach { it.onEvents(this, infoEvents) }\n"
        "            }\n"
        "            val volume = getDeviceVolume()\n"
        "            val muted = isDeviceMuted()\n"
        "            listeners.forEach { it.onDeviceVolumeChanged(volume, muted) }\n"
        "            val events = Player.Events(FlagSet.Builder().add("
        "Player.EVENT_DEVICE_VOLUME_CHANGED).build())\n"
        "            listeners.forEach { it.onEvents(this, events) }\n"
        "        }\n", "onDacVolumeChanged")

    # the clock: ForwardingPlayer already answers all of these from the phone
    s = _drop_text(s, (
        "        // While a receiver is the speaker the phone's player is paused and its\n"
        "        // clock is stale, so everything that describes playback is the\n"
        "        // receiver's. The queue, the metadata and the commands stay the\n"
        "        // phone's.\n"
        "        override fun getPlayWhenReady() = if (cast.active) cast.playWhenReady else "
        "super.getPlayWhenReady()\n"
        "\n"
        "        override fun isPlaying() = if (cast.active) cast.isPlaying else super.isPlaying()\n"
        "\n"
        "        override fun getPlaybackState() = if (cast.active) cast.playbackState else "
        "super.getPlaybackState()\n"
        "\n"
        "        override fun getCurrentPosition() = if (cast.active) cast.positionMs else "
        "super.getCurrentPosition()\n"
        "\n"
        "        override fun getContentPosition() = if (cast.active) cast.positionMs else "
        "super.getContentPosition()\n"
        "\n"
        "        override fun getBufferedPosition() = if (cast.active) cast.positionMs else "
        "super.getBufferedPosition()\n"
        "\n"
        "        override fun getContentBufferedPosition() =\n"
        "            if (cast.active) cast.positionMs else super.getContentBufferedPosition()\n"
        "\n"
        "        override fun getDuration(): Long =\n"
        "            if (cast.active && cast.durationMs != C.TIME_UNSET) cast.durationMs else "
        "super.getDuration()\n"
        "\n"
        "        override fun getContentDuration(): Long =\n"
        "            if (cast.active && cast.durationMs != C.TIME_UNSET) cast.durationMs else "
        "super.getContentDuration()\n"
        "\n"
        "        // The receiver is a remote output with a volume of its own, which is\n"
        "        // what makes the hardware keys move it instead of the phone's.\n"),
        "SessionPlayer's receiver clock overrides")
    s = _swap_text(s,
                   "        override fun isDeviceMuted(): Boolean = if (cast.active || dac) false else "
                   "super.isDeviceMuted()",
                   "        override fun isDeviceMuted(): Boolean = if (dac) false else "
                   "super.isDeviceMuted()", "SessionPlayer.isDeviceMuted")
    s = _swap_text(s, "            if (!cast.active && !dac) super.setDeviceMuted(muted, flags)",
                   "            if (!dac) super.setDeviceMuted(muted, flags)",
                   "SessionPlayer.setDeviceMuted(flags)")
    s = _swap_text(s, "            if (!cast.active && !dac) super.setDeviceMuted(muted)",
                   "            if (!dac) super.setDeviceMuted(muted)", "SessionPlayer.setDeviceMuted")
    s = _drop_text(s, (
        "        private fun nudgeReceiverVolume(delta: Float) =\n"
        "            cast.setVolume(cast.deviceVolume / 100f + delta)\n"
        "\n"), "nudgeReceiverVolume")
    for gone in ("        override fun onRemotePlaybackChanged()",
                 "        override fun onRemoteRouteChanged()",
                 "        override fun onRemoteVolumeChanged()",
                 "        private fun castPrevious()"):
        s = _drop_decl(s, gone, gone.strip())
    # the doc that introduced it goes with it (a one-line KDoc is not skipped above)
    s = _drop_lines(s, "        /** Back, on a receiver: restart past the first seconds, else the "
                       "previous track. */", "the castPrevious doc comment")
    # the receiver's branches: its own clock, its own volume, its own transport
    s = _drop_lines(s, "cast.active ->", "SessionPlayer's receiver branches", count=8)
    s = _drop_text(s, (
        "            // The track already on the receiver: a position in it is the\n"
        "            // receiver's to seek, not the paused phone's.\n"
        "            if (cast.active && mediaItemIndex == wrappedPlayer.currentMediaItemIndex) {\n"
        "                cast.seekTo(positionMs)\n"
        "                return\n"
        "            }\n"), "SessionPlayer.seekTo on the receiver")
    n = 0
    while re.search(r"if \(cast\.active\)\s*\{", s):
        s = drop_block(s, r"if \(cast\.active\)\s*\{", "SessionPlayer's receiver branch")
        n += 1
    if n != 9:
        raise RuleError(f"SessionPlayer: expected 9 receiver branches, dropped {n}")
    if "cast." in s or "cast ==" in s or "CastController" in s or "WearBridge" in s:
        raise RuleError("PlaybackService.kt still names the receiver or the watch")
    # the blocks that went leave single blank lines behind, not gaps
    s = re.sub(r"\n{4,}", "\n\n", s)
    write(p, s)
    log("gms", "PlaybackService: Cast and watch gone — the speakers, their transitions, the "
               "resolver kept for a receiver, and the session player's receiver clock, volume "
               "and transport branches")

    # ── the player host: the cast and watch entries of the output sheet ──
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/player/AndroidPlayerHost.kt")
    s = read(p)
    for imp in ("import com.music.laya.wear.WearBridge",
                "import com.music.laya.playback.cast.CastController"):
        s = _drop_lines(s, imp, imp)
    s = _swap_text(s, (
        "    override val volume: SystemVolume by lazy { CastAwareVolume(InAppVolume("
        "MusicStreamVolume(app), scope), scope) }"),
        "    override val volume: SystemVolume by lazy { DacAwareVolume(InAppVolume("
        "MusicStreamVolume(app), scope), scope) }", "the volume wrapper")
    s = _swap_text(s, (
        "    @Composable\n"
        "    override fun rememberAudioOutputs(): List<AudioOutputDevice> {\n"
        "        val outputs = rememberAndroidAudioOutputs()\n"
        "        val cast by CastController.state.collectAsStateWithLifecycle()\n"
        "        val watch by WearBridge.watchOutput.collectAsStateWithLifecycle()\n"
        "        // While a receiver is the speaker no output of this phone is the one\n"
        "        // playing, so none of them is lit; the Cast or watch row is.\n"
        "        return if (cast.casting || watch.active) outputs.map { it.copy(isActive = false) } "
        "else outputs\n"
        "    }\n"),
        "    @Composable\n"
        "    override fun rememberAudioOutputs(): List<AudioOutputDevice> =\n"
        "        rememberAndroidAudioOutputs()\n", "rememberAudioOutputs' cast and watch reads")
    s = _swap_text(s, (
        "    override fun selectAudioOutput(id: Int?) {\n"
        "        // Picking an output of this phone is picking this phone: the receiver\n"
        "        // is let go of, and the music carries on here if it was playing.\n"
        "        if (CastController.state.value.casting) CastController.disconnect(resumeHere = true)\n"
        "        AudioRouting.select(id)\n"
        "        WearBridge.leaveWatchOutput()\n"
        "    }\n"
        "\n"
        "    override val watchOutput: StateFlow<WatchOutputUi> by lazy {\n"
        "        WearBridge.watchOutput\n"
        "            .map { WatchOutputUi(available = it.available, name = it.name, "
        "active = it.active) }\n"
        "            .stateIn(scope, SharingStarted.Eagerly, WatchOutputUi())\n"
        "    }\n"
        "\n"
        "    override fun refreshWatchOutput() = WearBridge.refreshWatchOutput(app)\n"
        "\n"
        "    override fun selectWatchOutput() {\n"
        "        // One speaker at a time: a receiver lets go first, quietly, and the\n"
        "        // watch picks the queue up from where the phone's player is.\n"
        "        if (CastController.state.value.casting) CastController.disconnect(resumeHere = false)\n"
        "        WearBridge.selectWatchOutput()\n"
        "    }\n"
        "\n"),
        "    override fun selectAudioOutput(id: Int?) {\n"
        "        AudioRouting.select(id)\n"
        "    }\n"
        "\n", "selectAudioOutput and the watch output overrides")
    s = _drop_text(s, (
        "    override val castState: StateFlow<CastUi> by lazy {\n"
        "        CastController.ensureStarted(app)\n"
        "        CastController.state\n"
        "            .map { CastUi(supported = it.supported, connectedName = it.connectedName, "
        "connecting = it.connecting) }\n"
        "            .stateIn(scope, SharingStarted.Eagerly, CastUi())\n"
        "    }\n"
        "\n"
        "    @Composable\n"
        "    override fun CastDialog(hazeState: HazeState, onDismiss: () -> Unit) =\n"
        "        com.music.laya.ui.components.CastDialog(hazeState = hazeState, onDismiss = onDismiss)\n"
        "\n"), "castState and CastDialog overrides")
    s = _swap_text(s, (
        "/**\n"
        " * The volume bar's level: the receiver's while the music is on one, the DAC's\n"
        " * own while direct USB output drives it, the music stream's otherwise. The two "
        "are different numbers on different devices, and\n"
        " * the bar must never show one while moving the other.\n"
        " */\n"
        "private class CastAwareVolume(\n"),
        "/**\n"
        " * The volume bar's level: the DAC's own while direct USB output drives it, the\n"
        " * music stream's otherwise. The two are different numbers on different devices,\n"
        " * and the bar must never show one while moving the other.\n"
        " */\n"
        "private class DacAwareVolume(\n", "the volume wrapper class and its doc")
    s = _swap_text(s, (
        "    override val level: StateFlow<Float> = combine(\n"
        "        system.level,\n"
        "        CastController.volume,\n"
        "        CastController.state.map { it.casting },\n"
        "        WearBridge.watchOutput,\n"
        "        DacVolume.level,\n"
        "    ) { phone, receiver, casting, watch, dac ->\n"
        "        when {\n"
        "            casting -> receiver\n"
        "            watch.active -> watch.volume\n"
        "            // Direct USB: the music stream no longer reaches the DAC, so its\n"
        "            // own hardware volume is the only one that means anything.\n"
        "            dac != null -> dac\n"
        "            else -> phone\n"
        "        }\n"
        "    }\n"),
        "    override val level: StateFlow<Float> = combine(\n"
        "        system.level,\n"
        "        DacVolume.level,\n"
        "    ) { phone, dac ->\n"
        "        when {\n"
        "            // Direct USB: the music stream no longer reaches the DAC, so its\n"
        "            // own hardware volume is the only one that means anything.\n"
        "            dac != null -> dac\n"
        "            else -> phone\n"
        "        }\n"
        "    }\n", "the volume bar's level")
    s = _swap_text(s, (
        "    override fun set(level: Float) {\n"
        "        when {\n"
        "            CastController.state.value.casting -> CastController.setVolume(level)\n"
        "            WearBridge.watchOutput.value.active -> WearBridge.setWatchVolume(level)\n"
        "            DacVolume.level.value != null -> DacVolume.set(level)\n"
        "            else -> system.set(level)\n"
        "        }\n"
        "    }\n"),
        "    override fun set(level: Float) {\n"
        "        when {\n"
        "            DacVolume.level.value != null -> DacVolume.set(level)\n"
        "            else -> system.set(level)\n"
        "        }\n"
        "    }\n", "the volume bar's setter")
    if "CastController" in s or "WearBridge" in s or "CastAwareVolume" in s:
        raise RuleError("AndroidPlayerHost.kt still names Cast or the watch")
    write(p, s)
    log("gms", "AndroidPlayerHost: no cast state, no CastDialog, no watch output — the host "
               "interface's own no-cast and no-watch defaults answer for them")

    # ── the volume keys: no receiver to leave alone ─────────────────────
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/DacVolumeHud.kt")
    s = read(p)
    for imp in ("import com.music.laya.playback.cast.CastController",
                "import com.music.laya.wear.WearBridge"):
        s = _drop_lines(s, imp, imp)
    s = _swap_text(s, (
        "    if (DacVolume.level.value == null || CastController.state.value.casting || "
        "WearBridge.watchOutput.value.active) {\n"),
        "    if (DacVolume.level.value == null) {\n", "handleDacVolumeKey's guard")
    write(p, s)
    log("gms", "DacVolumeHud: the volume keys no longer wait on a cast or watch session")

    # ── MainActivity: the cast guards, the Wear OS page and its settings row
    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.laya.playback.cast.CastController", "the CastController import")
    s = _drop_lines(s, "import com.music.laya.ui.screens.WearOsScreen", "the WearOsScreen import")
    s = _swap_text(s, (
        "                // A Cast session still owns the full queue on the phone so the\n"
        "                // receiver can follow its existing queue semantics. The bounded\n"
        "                // service path is local-player-only; the service repeats this\n"
        "                // guard for commands that race a newly connected receiver.\n"
        "                if (boundedContext && !CastController.state.value.casting) {\n"),
        "                if (boundedContext) {\n", "the bounded-context Cast guard")
    s = _swap_text(s, (
        "                                    val useBounded =\n"
        "                                        (page.type == BrowseType.ALBUM || "
        "page.type == BrowseType.PLAYLIST) &&\n"
        "                                            selected?.contextEntryKey()?.let("
        "pageSongKeys::contains) == true &&\n"
        "                                            !CastController.state.value.casting\n"),
        "                                    val useBounded =\n"
        "                                        (page.type == BrowseType.ALBUM || "
        "page.type == BrowseType.PLAYLIST) &&\n"
        "                                            selected?.contextEntryKey()?.let("
        "pageSongKeys::contains) == true\n", "useBounded")
    s = _drop_text(s, (
        "                                    onWearOs = { navigator.push(AppRoute.WearOs) }\n"
        "                                        .takeIf { com.music.laya.wear.WatchInstaller"
        ".available(LocalContext.current) },\n"), "the Wear OS settings row")
    i = s.find("} else if (pageRoute == AppRoute.WearOs) {")
    if i < 0:
        raise RuleError("the Wear OS page branch is not in MainActivity.kt")
    brace = s.index("{", i)
    end = match_brace(s, brace) + 1
    if s[end:end + 1] == "\n":
        end += 1
    # keep the leading '}': it closes the branch before this one
    s = s[:i + 1] + s[end:]
    s = _drop_lines(s, "AppRoute.WearOs -> stringResource(R.string.wear_os_page_title)",
                    "the Wear OS page title")
    if "AppRoute.WearOs" in s or "CastController" in s or "WatchInstaller" in s:
        raise RuleError("MainActivity.kt still names the Wear OS page or Cast")
    write(p, s)
    log("gms", "MainActivity: the Wear OS page, its route, its settings row and both Cast "
               "guards removed")

    # ── the route itself, its settings row and the watch's update check ──
    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/navigation/AppNavigator.kt")
    s = read(p)
    s = _drop_lines(s, "data object WearOs : AppRoute", "AppRoute.WearOs")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/AndroidSettingsHost.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.laya.ui.screens.WearOsSettingsRow",
                    "the WearOsSettingsRow import")
    s = _drop_text(s, (
        "    @Composable\n"
        "    override fun WearOsRow(onClick: () -> Unit) = WearOsSettingsRow(onClick)\n"
        "\n"), "the Wear OS settings row override")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    s = read(p)
    s = _drop_text(s, (
        "        // A phone that has just been updated carries a newer watch build; pass it on.\n"
        "        com.music.laya.wear.WatchInstaller.autoUpdate(getApplication())\n"),
        "the watch update check")
    write(p, s)
    log("gms", "the Wear OS route, its settings row and the watch's update check on launch "
               "removed")


def strip_compose_locales(root):
    """Keep only English Compose resources.

    The AGP locale filter covers resources.arsc; a Compose resource set is
    packaged from its own values-* folders, so those have to go by hand.
    """
    base = os.path.join(root, "sharedUi/src/commonMain/composeResources")
    if not os.path.isdir(base):
        return
    removed = []
    for d in sorted(os.listdir(base)):
        if d.startswith("values-"):
            shutil.rmtree(os.path.join(base, d))
            removed.append(d)
    if removed:
        log("res", f"removed {len(removed)} non-English Compose resource dir(s) under sharedUi")
    else:
        log("res", "no non-English Compose resource dir left under sharedUi")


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

def strip_launch_reads(root):
    """The two launch file reads that nothing at launch reads.

    `LayaApplication.onCreate` opens two files on the main thread before the
    first frame, and neither is read until the listener has played something:

    * **`YouTubeOriginals.init`** opens a SharedPreferences file, calls
      `prefs.all` — which blocks the calling thread until the file has been
      read and parsed — and copies up to MAX_REMEMBERED (2,000) entries into a
      map. Only a source row being matched to a YouTube upload reads it (the
      "revert to original" path and the stream fallback), and the record was
      opened on a `startup-records` thread that `onCreate` joined, so the main
      thread waited for it anyway.

    * **`LyricsPicks.install`** reads a text file and splits up to MAX_PICKS
      (2,000) lines into a map, on the main thread, at every cold start. Only a
      lyrics lookup reads it — the listener picking a source for a track's
      lyrics.

    Both record where the data lives and open it the first time it is asked
    for, on whichever thread asks. Nothing at launch asks.
    """
    # ── the remembered YouTube uploads ──
    p = os.path.join(root, "app/src/main/java/com/music/laya/playback/YouTubeOriginals.kt")
    s = read(p)
    s = _swap_text(s, (
        "    private lateinit var prefs: SharedPreferences\n"
        "\n"
        "    /** Track key → YouTube video id. */\n"
        "    private val ids = ConcurrentHashMap<String, String>()\n"
        "\n"
        "    fun init(context: Context) {\n"
        "        prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)\n"
        "        prefs.all.forEach { (key, value) -> (value as? String)?.let { ids[key] = it } }\n"
        "    }\n"
        "\n"
        "    fun of(trackKey: String?): String? = trackKey?.let { ids[it] }\n"), (
        "    private var appContext: Context? = null\n"
        "    private var prefs: SharedPreferences? = null\n"
        "    private var loaded = false\n"
        "\n"
        "    /** Track key → YouTube video id. */\n"
        "    private val ids = ConcurrentHashMap<String, String>()\n"
        "\n"
        "    /**\n"
        "     * Records the context, and nothing else. The file is opened the first time a\n"
        "     * source row is matched to an upload, which is the only thing that reads it:\n"
        "     * opening it in `onCreate` put a prefs read of up to 2,000 entries, and a join\n"
        "     * on the main thread, into every cold start for a map no launch path reads.\n"
        "     */\n"
        "    fun init(context: Context) {\n"
        "        appContext = context.applicationContext\n"
        "    }\n"
        "\n"
        "    /** Opens the file once, on whichever thread first needs it. */\n"
        "    @Synchronized\n"
        "    private fun ensureLoaded() {\n"
        "        if (loaded) return\n"
        "        loaded = true\n"
        "        val opened = appContext?.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE) ?: return\n"
        "        prefs = opened\n"
        "        opened.all.forEach { (key, value) -> (value as? String)?.let { ids[key] = it } }\n"
        "    }\n"
        "\n"
        "    fun of(trackKey: String?): String? {\n"
        "        ensureLoaded()\n"
        "        return trackKey?.let { ids[it] }\n"
        "    }\n"),
        "YouTubeOriginals lazy open")
    s = _swap_text(s, (
        "    fun startLookup(trackKey: String): Boolean =\n"
        "        ids[trackKey] == null && trackKey !in missed && lookingUp.add(trackKey)\n"), (
        "    fun startLookup(trackKey: String): Boolean {\n"
        "        ensureLoaded()\n"
        "        return ids[trackKey] == null && trackKey !in missed && lookingUp.add(trackKey)\n"
        "    }\n"),
        "YouTubeOriginals startLookup")
    s = _swap_text(s, (
        "    fun remember(trackKey: String?, videoId: String?) {\n"
        "        if (trackKey.isNullOrBlank() || videoId.isNullOrBlank() || ids[trackKey] == videoId) return\n"), (
        "    fun remember(trackKey: String?, videoId: String?) {\n"
        "        ensureLoaded()\n"
        "        if (trackKey.isNullOrBlank() || videoId.isNullOrBlank() || ids[trackKey] == videoId) return\n"),
        "YouTubeOriginals remember")
    s = _swap_text(s, (
        "            if (::prefs.isInitialized) prefs.edit().clear().apply()\n"
        "        }\n"
        "        ids[trackKey] = videoId\n"
        "        if (::prefs.isInitialized) prefs.edit().putString(trackKey, videoId).apply()\n"), (
        "            prefs?.edit()?.clear()?.apply()\n"
        "        }\n"
        "        ids[trackKey] = videoId\n"
        "        prefs?.edit()?.putString(trackKey, videoId)?.apply()\n"),
        "YouTubeOriginals remember write")
    write(p, s)

    # ── where it is opened: the context only, on the main thread, no join ──
    p = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    s = read(p)
    s = _swap_text(s, (
        "        // The YouTube upload each source row was matched to. Its prefs file is\n"
        "        // read and parsed on the calling thread and `prefs.all` copies every\n"
        "        // entry, so it opens here — off the main thread, and joined with it\n"
        "        // below before anything can read it.\n"
        "        val recordsInit = thread(name = \"startup-records\") {\n"
        "            com.music.laya.playback.YouTubeOriginals.init(this)\n"
        "        }\n"), (
        "        // The YouTube upload each source row was matched to. Only the context is\n"
        "        // recorded here: the file is opened the first time a source row is matched\n"
        "        // to an upload, which is the only thing that reads it. No thread, and\n"
        "        // nothing to join before the first frame.\n"
        "        com.music.laya.playback.YouTubeOriginals.init(this)\n"),
        "LayaApplication YouTubeOriginals init")
    s = _drop_text(s, "        recordsInit.join()\n", "LayaApplication records join")
    write(p, s)

    # ── the lyrics picks ──
    p = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/lyrics/LyricsPicks.kt")
    s = read(p)
    s = _swap_text(s, (
        "    /** Reads the saved picks from [path] and saves every later one there. */\n"
        "    fun install(path: Path) {\n"
        "        val saved = runCatching { fs.read(path) { readUtf8() } }.getOrNull().orEmpty()\n"
        "        synchronized(lock) {\n"
        "            file = path\n"
        "            saved.lineSequence().forEach { line ->\n"
        "                val id = line.substringBefore('\\t')\n"
        "                val source = LyricsSource.entries.firstOrNull { it.name == line.substringAfter('\\t', \"\") }\n"
        "                if (id.isNotEmpty() && source != null && id !in picks) picks[id] = source\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "\n"
        "    operator fun get(videoId: String): LyricsSource? = synchronized(lock) { picks[videoId] }\n"), (
        "    private var loaded = false\n"
        "\n"
        "    /**\n"
        "     * Records where the picks live, and saves every later one there. The file is\n"
        "     * read the first time a pick is asked for or written — after the listener has\n"
        "     * played a track and opened its lyrics. Reading it in `onCreate` was a file\n"
        "     * read and a split of up to 2,000 lines on the main thread before the first\n"
        "     * frame, for a map no launch path reads.\n"
        "     */\n"
        "    fun install(path: Path) {\n"
        "        synchronized(lock) {\n"
        "            file = path\n"
        "            loaded = false\n"
        "        }\n"
        "    }\n"
        "\n"
        "    /** Reads the saved picks once, on whichever thread first needs them. */\n"
        "    private fun ensureLoaded() {\n"
        "        if (loaded) return\n"
        "        loaded = true\n"
        "        val path = file ?: return\n"
        "        val saved = runCatching { fs.read(path) { readUtf8() } }.getOrNull().orEmpty()\n"
        "        saved.lineSequence().forEach { line ->\n"
        "            val id = line.substringBefore('\\t')\n"
        "            val source = LyricsSource.entries.firstOrNull { it.name == line.substringAfter('\\t', \"\") }\n"
        "            if (id.isNotEmpty() && source != null && id !in picks) picks[id] = source\n"
        "        }\n"
        "    }\n"
        "\n"
        "    operator fun get(videoId: String): LyricsSource? = synchronized(lock) {\n"
        "        ensureLoaded()\n"
        "        picks[videoId]\n"
        "    }\n"),
        "LyricsPicks lazy open")
    s = _swap_text(s, (
        "    operator fun set(videoId: String, source: LyricsSource) {\n"
        "        synchronized(lock) {\n"
        "            picks.remove(videoId)\n"), (
        "    operator fun set(videoId: String, source: LyricsSource) {\n"
        "        synchronized(lock) {\n"
        "            ensureLoaded()\n"
        "            picks.remove(videoId)\n"),
        "LyricsPicks set")
    write(p, s)
    log("launch", "the YouTube originals memory and the lyrics picks are opened on first use, "
                 "not on the main thread at launch")


def strip_presence_deferral(root):
    """The presence heartbeat waits for the listener to use the app.

    `AndroidPresence.install` registered a `ProcessLifecycleOwner` observer that
    set the state open the moment the process came on screen, so the first cold
    start put a POST to the presence endpoint (`together.layalisten.dpdns.org`)
    into the launch — with a prefs read for the install id on the main thread in
    `onCreate` ahead of it — to feed the server's public "apps open right now"
    count (`GET /api/stats/live`), which nothing in this app displays.

    The count stays, for a listener who is actually using Laya: `install` now
    only records the application, and `start` — which reads the install id and
    registers the observer — runs on the first gesture on the window
    (`MainActivity.onUserInteraction`) or the first track that plays
    (`PlaybackService`). A cold start sends nothing.
    """
    p = os.path.join(root, "app/src/main/java/com/music/laya/data/presence/AndroidPresence.kt")
    s = read(p)
    s = _swap_text(s, (
        "    /** Call once from [Application.onCreate], on the main thread. */\n"
        "    fun install(app: Application) {\n"
        "        val presence = Presence(PresencePlatform.Android, installId(app))\n"
        "        ProcessLifecycleOwner.get().lifecycle.addObserver(object : DefaultLifecycleObserver {\n"
        "            override fun onStart(owner: LifecycleOwner) = presence.setOpen(true)\n"
        "            override fun onStop(owner: LifecycleOwner) = presence.setOpen(false)\n"
        "        })\n"
        "    }\n"), (
        "    /** The application [install] was given. Nothing is opened until [start]. */\n"
        "    private var app: Application? = null\n"
        "    private var started = false\n"
        "\n"
        "    /**\n"
        "     * Call once from [Application.onCreate], on the main thread. It records the\n"
        "     * application and nothing else: the prefs read, the lifecycle observer and the\n"
        "     * first POST wait for [start], so a cold start sends nothing.\n"
        "     */\n"
        "    fun install(app: Application) {\n"
        "        this.app = app\n"
        "    }\n"
        "\n"
        "    /**\n"
        "     * Starts counting, on the first sign the listener is using the app: the first\n"
        "     * gesture on the window (MainActivity.onUserInteraction) or the first track\n"
        "     * that plays. Never at launch. Call it on the main thread: the observer is\n"
        "     * registered there, and ProcessLifecycleOwner syncs a late observer to the\n"
        "     * state the process is already in, so an app that is on screen announces\n"
        "     * itself at once.\n"
        "     */\n"
        "    @Synchronized\n"
        "    fun start() {\n"
        "        if (started) return\n"
        "        val application = app ?: return\n"
        "        started = true\n"
        "        val presence = Presence(PresencePlatform.Android, installId(application))\n"
        "        ProcessLifecycleOwner.get().lifecycle.addObserver(object : DefaultLifecycleObserver {\n"
        "            override fun onStart(owner: LifecycleOwner) = presence.setOpen(true)\n"
        "            override fun onStop(owner: LifecycleOwner) = presence.setOpen(false)\n"
        "        })\n"
        "    }\n"),
        "AndroidPresence.install deferred")
    write(p, s)
    log("presence", "AndroidPresence.install only records the application: no prefs read and "
                    "no observer at launch")

    # ── the first gesture on the window ──
    p = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    s = read(p)
    s = _swap_text(s, (
        "class MainActivity : AppCompatActivity() {\n"
        "    override fun onCreate(savedInstanceState: Bundle?) {\n"), (
        "class MainActivity : AppCompatActivity() {\n"
        "    /**\n"
        "     * The first gesture on the window is the first sign the listener is using the\n"
        "     * app, so the public \"apps open right now\" count starts here rather than at\n"
        "     * launch — see AndroidPresence.start.\n"
        "     */\n"
        "    override fun onUserInteraction() {\n"
        "        super.onUserInteraction()\n"
        "        com.music.laya.data.presence.AndroidPresence.start()\n"
        "    }\n"
        "\n"
        "    override fun onCreate(savedInstanceState: Bundle?) {\n"),
        "MainActivity onUserInteraction")
    write(p, s)
    log("presence", "the count starts on the first gesture on the window")

    # ── and on the first track that plays, for a launch with no gesture ──
    p = os.path.join(root, "app/src/main/java/com/music/laya/playback/PlaybackService.kt")
    s = read(p)
    s = _swap_text(s, (
        "        override fun onIsPlayingChanged(isPlaying: Boolean) {\n"
        "            // The player this fired on, which is by definition the one the\n"), (
        "        override fun onIsPlayingChanged(isPlaying: Boolean) {\n"
        "            // A track that plays is the listener using the app: the presence count\n"
        "            // starts here for a launch that began from a widget, the notification or\n"
        "            // Android Auto, with no gesture on the window.\n"
        "            if (isPlaying) com.music.laya.data.presence.AndroidPresence.start()\n"
        "            // The player this fired on, which is by definition the one the\n"),
        "PlaybackService onIsPlayingChanged")
    write(p, s)
    log("presence", "the count also starts on the first track that plays")


# Every file the rules edit or a verify check reads. A check guarded by
# `if os.path.exists(...)` passes without asserting anything when upstream moves
# or renames the file it is about, so the files are named here once and the run
# fails if one of them is gone. Files a rule deletes are not in the list.
REQUIRED_FILES = (
    "settings.gradle.kts",
    "app/build.gradle.kts",
    "app/src/main/AndroidManifest.xml",
    "app/src/main/baseline-prof.txt",
    "app/src/main/res/values/strings.xml",
    "sharedUi/src/commonMain/composeResources/values/strings.xml",
    "app/src/main/java/com/music/laya/LayaApplication.kt",
    "app/src/main/java/com/music/laya/MainActivity.kt",
    "app/src/main/java/com/music/laya/playback/PlaybackService.kt",
    "app/src/main/java/com/music/laya/playback/AudioCache.kt",
    "app/src/main/java/com/music/laya/playback/DynamicLruCacheEvictor.kt",
    "app/src/main/java/com/music/laya/playback/YouTubeOriginals.kt",
    "app/src/main/java/com/music/laya/playback/audio/bluetooth/BluetoothAudioTracker.kt",
    "app/src/main/java/com/music/laya/data/AppUpdateChecker.kt",
    "app/src/main/java/com/music/laya/data/canvas/CanvasCache.kt",
    "app/src/main/java/com/music/laya/data/presence/AndroidPresence.kt",
    "app/src/main/java/com/music/laya/data/sources/DeviceCodecs.kt",
    "app/src/main/java/com/music/laya/data/webdav/WebDavUploadNotifications.kt",
    "app/src/main/java/com/music/laya/download/Downloads.kt",
    "app/src/main/java/com/music/laya/ui/AndroidAppUiHost.kt",
    "app/src/main/java/com/music/laya/ui/AndroidSettingsHost.kt",
    "app/src/main/java/com/music/laya/ui/MainViewModel.kt",
    "app/src/main/java/com/music/laya/ui/navigation/AppNavigator.kt",
    "app/src/main/java/com/music/laya/ui/player/AndroidPlayerHost.kt",
    "app/src/main/java/com/music/laya/ui/player/MusicVideoPlayer.kt",
    "app/src/main/java/com/music/laya/ui/components/ArtistSignatureState.kt",
    "app/src/main/java/com/music/laya/ui/components/BrowseActionsSheet.kt",
    "app/src/main/java/com/music/laya/ui/components/DacVolumeHud.kt",
    "app/src/main/java/com/music/laya/ui/components/SongActionsSheet.kt",
    "app/src/main/java/com/music/laya/ui/screens/LibraryPhoneParts.kt",
    "app/src/main/java/com/music/laya/ui/screens/LocalFolder.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/YtMusicRepository.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/aifilter/AiSongs.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/bestpart/BestPart.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/bestpart/HeatmapStore.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/canvas/ArtistSignatures.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/innertube/InnerTubeXResolver.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/listentogether/ListenTogether.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/lyrics/LyricsPicks.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/presence/Presence.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/settings/AppSettings.kt",
    "shared/src/commonMain/kotlin/com/music/laya/data/settings/MusicVideoChoice.kt",
    "shared/src/commonMain/kotlin/com/music/laya/playback/ModelDownloads.kt",
    "shared/src/commonMain/kotlin/com/music/laya/playback/karaoke/KaraokeStems.kt",
    "sharedUi/src/commonMain/kotlin/com/music/laya/ui/components/Common.kt",
    "sharedUi/src/commonMain/kotlin/com/music/laya/ui/components/LiquidGlass.kt",
    "sharedUi/src/commonMain/kotlin/com/music/laya/ui/player/NowPlayingScreen.kt",
    "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/DetailScreen.kt",
    "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/HomeScreen.kt",
    "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt",
)


def verify(root):
    ok, bad = [], []

    def check(name, cond, detail=""):
        (ok if cond else bad).append(name + (f" - {detail}" if detail and not cond else ""))

    missing = [rel for rel in REQUIRED_FILES if not os.path.exists(os.path.join(root, rel))]
    check("every file the rules edit is still where they expect it", not missing,
          str(missing[:6]))

    g = read(os.path.join(root, "app/build.gradle.kts"))
    check("applicationId is com.broda.laya", f'applicationId = "{APP_ID}"' in g)
    check("no flavour dimension",
          "flavorDimensions" not in g and not re.search(r"productFlavors\s*\{", g))
    check("single arm64 abi filter", 'abiFilters += listOf("arm64-v8a")' in g)
    check("no abi splits", "isUniversalApk" not in g)
    check("release is signed", 'signingConfig = signingConfigs.getByName("debug")' in g)

    # ── the baseline profile is the narrow one: the app's own package ──
    # Builds 10 and 11 rewrote app/src/main/baseline-prof.txt into wildcard rules
    # over two dozen packages, and build 11 — the first build whose rules matched
    # a method — measured worse than build 9 on the same trace (30.49 s of app
    # CPU against 26.90 s). Build 16 writes a narrow profile instead: one
    # wildcard rule over com/music/laya, in the correct syntax, and nothing
    # from a library. Build 17 keeps that rule and drops its S flag: hot only,
    # HL, so AGP derives no startup-class set to preload. These checks hold it
    # there.
    bp = os.path.join(root, "app/src/main/baseline-prof.txt")
    check("the baseline profile exists", os.path.exists(bp))
    if os.path.exists(bp):
        rules = [l.strip() for l in read(bp).splitlines()
                 if l.strip() and not l.strip().startswith("#")]
        check("the baseline profile is the narrow one: the app's own package only",
              rules == NARROW_BASELINE_RULES, str(rules))
        # A rule is [flags]Lclass;->name(params)return. The trailing wildcard is
        # the return type; without it the rule matches no method at all, which
        # is the bug build 11 fixed.
        well_formed = re.compile(r"^[HSP]+L[a-z0-9_]+(/[a-z0-9_]+)*/\*\*->\*\*\(\*\*\)\*\*$")
        check("every baseline profile rule carries its return-type wildcard",
              bool(rules) and all(well_formed.match(r) for r in rules), str(rules))
        # Build 17's rule carries H alone: no S (startup) flag, so no
        # startup-class set, and no P. The prefix check is the flag assertion.
        check("every baseline profile wildcard rule targets the app's own package, "
              "hot only (HL, no S flag)",
              bool(rules) and all(r.startswith("HLcom/music/laya/") for r in rules),
              str(rules))
        check("the baseline profile names no library package",
              not [r for r in rules
                   if re.search(r"androidx/|com/google/|okhttp3/|okio/|io/ktor/|"
                                r"kotlin/|kotlinx/|coil3/|com/my/kizzy/|"
                                r"com/metrolist/|dev/chrisbanes/", r)], str(rules))
        # Compared on the class target, not the literal line: HL and HSPL name
        # the same package, and what this asserts is that the shipped file names
        # no target upstream's file does not, and carries fewer rules.
        def _bp_target(r):
            m = re.match(r"^[HSP]*L", r)
            return r[m.end() - 1:] if m else r
        check("the baseline profile is narrower than upstream's",
              set(map(_bp_target, rules)) <= set(map(_bp_target, UPSTREAM_BASELINE_RULES))
              and len(rules) < len(UPSTREAM_BASELINE_RULES), str(rules))
        check("the baseline profile has no startup class rule",
              not [r for r in rules if "->" not in r], str(rules))

    # ── liquid glass is off for good ──
    _lg = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/"
                             "AppSettings.kt")
    if os.path.exists(_lg):
        t = read(_lg)
        check("liquid glass stays off",
              "val liquidGlass = MutableStateFlow(false)" in t
              and "getBoolean(KEY_LIQUID_GLASS, true)" not in t
              and "fun setLiquidGlass(value: Boolean) {\n"
                  "        // Off for good: the glass is a backdrop capture, a blur and a lens\n"
                  "        // pass on every frame the bar is on screen.\n"
                  "        liquidGlass.value = false" in t)
        check("the liquid glass setting key is kept",
              'private const val KEY_LIQUID_GLASS = "liquid_glass"' in t)
    _lgrow = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/"
                                "SettingsSheet.kt")
    if os.path.exists(_lgrow):
        t = read(_lgrow)
        check("the liquid glass settings row is kept",
              'val liquidGlassTitle = stringResource(Res.string.liquid_glass)' in t
              and "AppSettings.liquidGlass.collectAsStateWithLifecycle()" in t)
    _lgcomp = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/components/"
                                 "LiquidGlass.kt")
    check("the liquid glass composables are kept", os.path.exists(_lgcomp))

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

    comp = os.path.join(root, "sharedUi/src/commonMain/composeResources")
    if os.path.isdir(comp):
        left = sorted(d for d in os.listdir(comp) if d.startswith("values-"))
        check("no non-English Compose resource dirs", not left, str(left[:4]))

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

    # music recognition: the package, the screen, the route and every way in
    rec_left = []
    for sub in ("app/src/main", "shared/src/commonMain", "shared/src/androidMain",
                "shared/src/jvmMain", "shared/src/jvmTest", "sharedUi/src/commonMain",
                "sharedUi/src/androidMain"):
        for b, _, fs in os.walk(os.path.join(root, sub)):
            for f in fs:
                if not f.endswith(".kt"):
                    continue
                t = read(os.path.join(b, f))
                for sym in ("com.music.laya.data.recognition", "com.music.laya.recognition",
                            "RecognitionScreen", "AppRoute.Recognize", "MusicRecognizer",
                            "RecognitionLink", "WatchRecognition", "recognizeShortcutIntents"):
                    if sym in t:
                        rec_left.append(f"{f}:{sym}")
    check("no recognition screen, route or client left", not rec_left, str(rec_left[:5]))
    check("recognition package deleted",
          not os.path.isdir(os.path.join(
              root, "shared/src/commonMain/kotlin/com/music/laya/data/recognition"))
          and not os.path.isdir(os.path.join(root, "app/src/main/java/com/music/laya/recognition")))
    man = read(os.path.join(root, "app/src/main/AndroidManifest.xml"))
    check("manifest has no recognition component", ".recognition." not in man)
    la_app = os.path.join(root, "app/src/main/java/com/music/laya/LayaApplication.kt")
    if os.path.exists(la_app):
        check("no launcher Recognize shortcut", "recognizeShortcutIntents" not in read(la_app))

    # the stripped features' entry points
    navr = read(os.path.join(root, "app/src/main/java/com/music/laya/ui/navigation/AppNavigator.kt"))
    check("no listen together route left", "ListenTogether" not in navr)
    check("the navigator still lists its other routes", navr.count(": AppRoute") >= 9,
          str(navr.count(": AppRoute")))
    ssheet = os.path.join(root,
                          "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    if os.path.exists(ssheet):
        t = read(ssheet)
        check("no listen together or best part settings row",
              "onListenTogether != null" not in t and "show_best_part" not in t)
    aset = read(os.path.join(root,
                             "shared/src/commonMain/kotlin/com/music/laya/data/settings/AppSettings.kt"))
    check("best part stays off",
          "showBestPart.value = value" not in aset and "getBoolean(KEY_BEST_PART" not in aset)

    # the settings row is gone, and so are the two strings only it used
    left = []
    for rel in ("sharedUi/src/commonMain/composeResources/values/strings.xml",
                "app/src/main/res/values/strings.xml"):
        f = os.path.join(root, rel)
        if os.path.exists(f) and "show_best_part" in read(f):
            left.append(rel)
    for sub in ("sharedUi/src/commonMain", "app/src/main"):
        for b, _, fs in os.walk(os.path.join(root, sub)):
            for f in fs:
                if f.endswith(".kt") and "show_best_part" in read(os.path.join(b, f)):
                    left.append(f"{f}:show_best_part")
    check("no best part setting strings left", not left, str(left[:4]))

    # the stripped features are inert where they live, not only at the launch call site
    ai2 = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/aifilter/AiSongs.kt")
    if os.path.exists(ai2):
        t = read(ai2)
        check("AiSongs.keep is a pass-through", "): List<T> { return items }" in t)
        check("AiSongs does no network work",
              "private suspend fun load() = Unit" in t
              and "fun request(videoIds: Collection<String>) { return }" in t
              and "suspend fun check(videoIds: Collection<String>) {  }" in t
              and "val hide = MutableStateFlow(false)" in t)

    md = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/playback/ModelDownloads.kt")
    if os.path.exists(md):
        t = read(md)
        check("ModelDownloads does no network work",
              "fun download(pack: Pack) { return }" in t
              and "prepareGet" not in t and "fetchMissing" not in t
              and "download(automix)" not in t and "download(karaoke)" not in t)

    ks = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/playback/karaoke/"
                            "KaraokeStems.kt")
    if os.path.exists(ks):
        t = read(ks)
        check("KaraokeStems install/wake/retainOnly are no-ops",
              "fun retainOnly(track: String?) {  }" in t
              and "fun wake() {  }" in t
              and "listOrNull" not in t.split("fun install(")[1][:200])

    ltp = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/listentogether/"
                             "ListenTogether.kt")
    if os.path.exists(ltp):
        t = read(ltp)
        check("ListenTogether opens no connection",
              "private fun connect() {  }" in t
              and "fun onNetworkAvailable() {  }" in t
              and "fun refreshServerHealth(showChecking: Boolean = false) {  }" in t
              and "suspend fun leaveParty() = Unit" in t)
        check("ListenTogether party entry points do not throw",
              t.count("Result.failure(IllegalStateException(") == 2
              and "fun createParty(nickname: String = nickname(), maxMembers: Int = 5): "
                  "Result<String> = Result.failure" in t
              and "fun joinParty(code: String, nickname: String = nickname()): "
                  "Result<String> = Result.failure" in t)

    bp = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/bestpart/BestPart.kt")
    hs = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/bestpart/"
                            "HeatmapStore.kt")
    if os.path.exists(bp) and os.path.exists(hs):
        t = read(bp)
        h = read(hs)
        check("Best Part fetches nothing",
              "suspend fun startFor(song: Song, lines: List<LyricLine>? = null): Long? { return null }" in t
              and "webNext" not in t.split("suspend fun startFor")[1][:400])
        check("HeatmapStore reads and writes nothing",
              "suspend fun get(id: String, allowStale: Boolean = false): Entry? = null" in h
              and "suspend fun put(id: String, heat: Heatmap?): Unit = Unit" in h)

    # Google Play Services: the dependency and everything that existed for it.
    gms = []
    for mod in sorted(os.listdir(root)):
        g = os.path.join(root, mod, "build.gradle.kts")
        if os.path.exists(g) and "com.google.android.gms" in read(g):
            gms.append(f"{mod}/build.gradle.kts")
    check("no play-services dependency in any module", not gms, str(gms))

    left = []
    for b, _, fs in os.walk(os.path.join(root, "app/src/main")):
        for f in fs:
            if not f.endswith((".kt", ".xml")):
                continue
            t = read(os.path.join(b, f))
            for needle in ("play-services", "cast.framework", "playback.cast", "music.laya.wear",
                           "CastController", "CastPlayback", "CastOptionsProvider", "CastDialog",
                           "RemoteSpeaker", "WearBridge", "WatchInstaller", "wearable"):
                if needle in t:
                    left.append(f"{f}:{needle}")
    check("no play-services, cast or wear source left", not left, str(left[:6]))
    app_src = os.path.join(root, "app/src/main/java/com/music/laya")
    check("cast and wear packages deleted",
          not os.path.exists(os.path.join(app_src, "playback/cast"))
          and not os.path.exists(os.path.join(app_src, "wear"))
          and not os.path.exists(os.path.join(app_src, "ui/components/CastDialog.kt"))
          and not os.path.exists(os.path.join(app_src, "ui/screens/WearOsSettings.kt")))
    check("manifest has no Cast options provider or watch service",
          "OPTIONS_PROVIDER_CLASS_NAME" not in man and "wearable" not in man)
    psvc = read(os.path.join(app_src, "playback/PlaybackService.kt"))
    check("the session player reports for no remote speaker",
          "cast.active" not in psvc and "castPlayback" not in psvc
          and "WearBridge" not in psvc and "CastController" not in psvc)
    check("PlaybackService still has its session player", "private class SessionPlayer(" in psvc)

    # songs only: the music video is never resolved, drawn or offered
    mv = os.path.join(root, "app/src/main/java/com/music/laya/ui/player/MusicVideoPlayer.kt")
    if os.path.exists(mv):
        t = read(mv)
        check("the music video engine never wants a picture",
              "private fun wanted(): Song? { return null }" in t)
        check("no music video stream is resolved or drawn",
              "suspend fun hasPicture(videoId: String): Boolean = false" in t
              and "fun prefetch(videoId: String) { return }" in t
              and "internal fun claim(view: TextureView, priority: Int): () -> Unit { return {} }" in t)
    mvc = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/"
                             "MusicVideoChoice.kt")
    if os.path.exists(mvc):
        check("the video choice is forced to audio-only",
              "fun pictureWanted(song: Song?, preferMusicOnly: Boolean, watching: String?, "
              "hiding: String?): Boolean =\n        false" in read(mvc))
    check("the stale music video choice test is gone",
          not os.path.exists(os.path.join(
              root, "shared/src/commonTest/kotlin/com/music/laya/data/settings/"
                    "MusicVideoChoiceTest.kt")))
    aph = os.path.join(root, "app/src/main/java/com/music/laya/ui/player/AndroidPlayerHost.kt")
    if os.path.exists(aph):
        check("the player host offers no music video",
              "override val musicVideoSupported: Boolean get() = false" in read(aph))
    ytr = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/"
                             "YtMusicRepository.kt")
    if os.path.exists(ytr):
        check("no music video version is looked up",
              "suspend fun resolveVideo(song: Song): Song? { return null }" in read(ytr))

    # the animated cover is a looping video: off, and its cache never opened
    if aset:
        check("animated canvas stays off",
              "val animatedCanvas = MutableStateFlow(false)" in aset
              and "getBoolean(KEY_ANIMATED_CANVAS, true)" not in aset
              and "fun setAnimatedCanvas(value: Boolean) {\n"
                  "        // Off for good: the cover's clip is a video, fetched and decoded "
                  "per track.\n"
                  "        animatedCanvas.value = false" in aset)
    cc = os.path.join(root, "app/src/main/java/com/music/laya/data/canvas/CanvasCache.kt")
    if os.path.exists(cc):
        t = read(cc)
        check("the canvas cache is never opened",
              "fun init(context: Context) {  }" in t
              and "SimpleCache(" not in t.split("fun init(")[1][:120]
              and "if (!::cache.isInitialized) upstream" in t)
    if os.path.exists(la_app):
        t = read(la_app)
        check("launch does not open the canvas cache", "CanvasCache.init(" not in t)
        check("launch does not wait on the startup thread",
              "backgroundInit.join()" not in t)

    # the cold-start allocation storm: the Bluetooth bind, and Home's tail
    btt = os.path.join(root, "app/src/main/java/com/music/laya/playback/audio/"
                             "bluetooth/BluetoothAudioTracker.kt")
    if os.path.exists(btt):
        t = read(btt)
        check("the Bluetooth tracker does not bind without the permission",
              "if (!hasBluetoothPermission()) return" in t
              and "private fun hasBluetoothPermission(): Boolean {" in t
              and t.index("if (!hasBluetoothPermission()) return")
                  < t.index("getProfileProxy("))
    mvm = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    if os.path.exists(mvm):
        t = read(mvm)
        lh = t.split("fun loadHome()")[1].split("private fun homeShelfRequestSettled")[0] \
            if "fun loadHome()" in t else ""
        check("Home's tail waits for the core feed", "waitForCoreFeed()" in lh
              and "private suspend fun waitForCoreFeed() {" in t)
        check("Home's second page is not parsed alongside the core feed",
              "val second = feed.continuation?.let { YtMusicRepository.moreHome(it).getOrNull() }"
              not in lh)
        check("Home's supplements are staggered",
              "HOME_SUPPLEMENT_BROWSE_IDS.forEachIndexed { index, browseId ->" in lh
              and "delay(index * HOME_TAIL_STAGGER_MS)" in lh)
        check("the listening history is deferred with the tail",
              "launch {\n                    waitForCoreFeed()\n"
              "                    if (!isCurrentHomeLoad(identity, generation)) return@launch\n"
              "                    YtMusicRepository.homeRecentlyPlayed()" in lh)
        check("Explore does not load at launch",
              "        loadHome()\n        loadExplore()" not in t
              and "fun onExploreShown() {\n        if (!exploreRequested) loadExplore()\n    }" in t
              and "private var exploreRequested = false" in t)
    ma = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    if os.path.exists(ma):
        check("the Explore tab asks for its own first load",
              "if (currentFeed == MainViewModel.Feed.EXPLORE) viewModel.onExploreShown()"
              in read(ma))
    itx = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/innertube/"
                             "InnerTubeXResolver.kt")
    if os.path.exists(itx):
        check("the InnerTubeX warm-up does not prewarm the BotGuard WebView",
              "extractor.prewarm()" not in read(itx))

    # the library: one page of each feed at launch, the rest when its tab is shown
    yr = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/YtMusicRepository.kt")
    if os.path.exists(yr):
        t = read(yr)
        check("the library's page loops take a page cap from the caller",
              "suspend fun library(pages: Int = MAX_PAGES): Result<LibraryPage>" in t
              and "maxPages: Int = MAX_PAGES," in t
              and "if (page++ >= maxPages) break" in t
              and "if (token == null || page++ >= maxPages) break" in t
              and "itemsPaged(browseId, null, maxPages)" in t)
        check("the library load asks for one page of each feed",
              "songsPaged(LIBRARY_SONGS, pages)" in t
              and "libraryItemsPaged(browseId, pages)" in t)
    if os.path.exists(mvm):
        t = read(mvm)
        check("the library's remaining pages wait for its tab",
              "fetchLibrary(identity, pages = 1)" in t
              and "private fun deepLibrary(identity: String?) {" in t
              and "if (_library.value is UiState.Success && !libraryDeep) {" in t
              and "if (libraryOnScreen) deepLibrary(identity)" in t
              and "private var libraryDeep = false" in t
              and "private var libraryOnScreen = false" in t)

    # the liked music walk: nothing follows Liked Music's continuation at launch
    if os.path.exists(yr):
        t = read(yr)
        check("the Liked Music continuation walk does not run",
              "while (next != null && seen.add(next))" not in t
              and "LikeState.seedLiked(page.songs.mapTo(HashSet()) { it.videoId })" not in t
              and "suspend fun syncLikedMusic(" in t
              and "Laya Cleaned: the Liked Music continuation walk does not run." in t)
        check("the library still reads its first page of Liked Music",
              "val liked = async { browseSongs(LIKED_MUSIC).getOrNull() }" in t
              and "likedSongs = likedSongs" in t
              and "LikeState.seedLiked(likedIds)" in t)
    if os.path.exists(mvm):
        t = read(mvm)
        check("the library load does not start the Liked Music walk",
              "syncLikedMusic(identity, token)" not in t
              and "page.likedContinuation?.let" not in t
              and "private fun syncLikedMusic(" not in t
              and "likedSyncJob" not in t)
    check("no test expects the Liked Music walk to page to exhaustion",
          not os.path.exists(os.path.join(
              root, "app/src/test/java/com/music/laya/LikedMusicSyncTest.kt")))

    # the lyrics: nothing is looked up until a track is playing or the player sheet is open
    ma = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    if os.path.exists(ma):
        t = read(ma)
        check("the lyrics lookup waits for playback or the now-playing sheet",
              "if (!player.isPlaying && !showNowPlaying) return@LaunchedEffect" in t
              and "        player.isPlaying,\n" in t
              and "        showNowPlaying,\n" in t)
        check("the lyrics lookup is still there once it runs",
              "viewModel.loadLyrics(" in t)

    # the last Laya-only launch inits: the YouTube originals memory and the models wipe
    if os.path.exists(la_app):
        t = read(la_app)
        ini = t.split('thread(name = "startup-init")')[1] \
                 .split("com.music.laya.playback.YouTubeOriginals.init(this)")[0] \
            if 'thread(name = "startup-init")' in t else ""
        check("the remembered YouTube uploads are opened on first use, not at launch",
              "        com.music.laya.playback.YouTubeOriginals.init(this)\n" in t
              and 'thread(name = "startup-records")' not in t
              and "recordsInit" not in t)
        yto = os.path.join(root, "app/src/main/java/com/music/laya/playback/YouTubeOriginals.kt")
        if os.path.exists(yto):
            y = read(yto)
            check("the YouTube originals file is read on first use",
                  "    @Synchronized\n"
                  "    private fun ensureLoaded() {\n"
                  "        if (loaded) return\n"
                  "        loaded = true\n" in y
                  and "    fun init(context: Context) {\n"
                      "        appContext = context.applicationContext\n"
                      "    }\n" in y)
            check("the YouTube originals are still remembered across launches",
                  "prefs?.edit()?.putString(trackKey, videoId)?.apply()" in y
                  and "opened.all.forEach" in y)
        lpk = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/lyrics/"
                                 "LyricsPicks.kt")
        if os.path.exists(lpk):
            y = read(lpk)
            check("the lyrics picks are read on first use, not at launch",
                  "    fun install(path: Path) {\n"
                  "        synchronized(lock) {\n"
                  "            file = path\n"
                  "            loaded = false\n"
                  "        }\n"
                  "    }\n" in y
                  and "    private fun ensureLoaded() {\n"
                      "        if (loaded) return\n" in y)
            check("a lyrics pick still loads the saved picks before it writes",
                  "        synchronized(lock) {\n"
                  "            ensureLoaded()\n"
                  "            picks.remove(videoId)\n" in y)
        check("the models folder is wiped off the main thread",
              "\n        java.io.File(filesDir, \"models\").deleteRecursively()\n" not in t
              and 'java.io.File(filesDir, "models").deleteRecursively()' in ini)
        check("the listening record and artist facts still open at launch",
              "        initListening(this)\n" in t
              and "        initArtistFacts(this)\n" in t)
    ls = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/stats/"
                            "ListeningStats.kt")
    if os.path.exists(ls):
        t = read(ls)
        check("the listening record is read off the main thread",
              "private val writer = CoroutineScope(SupervisorJob() + ioDispatcher)" in t
              and "writer.launch { synchronized(lock) { bucketFor(CivilMonth.of(CivilDate.today())) } }"
              in t)
    af = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/stats/"
                            "ArtistFacts.kt")
    if os.path.exists(af):
        t = read(af)
        check("the artist facts are read off the main thread",
              "private val scope = CoroutineScope(SupervisorJob() + ioDispatcher)" in t
              and "scope.launch {\n            load()\n            worker()\n        }" in t)

    # ── downloads: the feature is gone, not just inert at launch ─────────
    dl = os.path.join(root, "app/src/main/java/com/music/laya/download/Downloads.kt")
    if os.path.exists(dl):
        t = read(dl)
        check("no Downloads.init and no download JSON blobs",
              "fun init(" not in t
              and "downloaded_tracks" not in t
              and "downloaded_tracks_metadata" not in t
              and "downloaded_collections" not in t
              and "::prefs" not in t)
        check("Downloads.enqueue is a no-op",
              "fun enqueue(context: Context, song: Song, from: String? = null) {  }" in t
              and "startForegroundService" not in t
              and "DownloadSession.queued" not in t)
        check("the download record is never populated at launch",
              "_saved.value =" not in t and "_savedMetadata.value =" not in t)
    if os.path.exists(la_app):
        t = read(la_app)
        check("no Downloads.init at launch",
              "Downloads.init(" not in t
              and "com.music.laya.download.Downloads" not in t)
    man = os.path.join(root, "app/src/main/AndroidManifest.xml")
    if os.path.exists(man):
        t = read(man)
        check("the manifest has no download service",
              ".download.DownloadService" not in t and "dataSync" not in t)
    check("the download service and manager sheet are deleted",
          not os.path.exists(os.path.join(root, "app/src/main/java/com/music/laya/download/DownloadService.kt"))
          and not os.path.exists(os.path.join(root, "app/src/main/java/com/music/laya/ui/components/DownloadManagerSheet.kt")))
    sas = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/SongActionsSheet.kt")
    if os.path.exists(sas):
        t = read(sas)
        check("no download row in the song menu",
              "DownloadRow(" not in t and "fun DownloadRow(" not in t)
    bas = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/BrowseActionsSheet.kt")
    if os.path.exists(bas):
        t = read(bas)
        check("no download rows in a release menu",
              "onDownloadAll?.let" not in t and "onDeleteDownload != null" not in t)
    ds = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/DetailScreen.kt")
    if os.path.exists(ds):
        t = read(ds)
        check("no download button on a release header",
              "onDownloadAll?.let" not in t and "onDownloadAll = folder" not in t)
    ss = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/SettingsSheet.kt")
    if os.path.exists(ss):
        t = read(ss)
        check("no download settings rows",
              "host.hasDownloads" not in t and "pickingDownloadQuality" not in t)
    lp = os.path.join(root, "app/src/main/java/com/music/laya/ui/screens/LibraryPhoneParts.kt")
    if os.path.exists(lp):
        t = read(lp)
        check("no Downloads folder or downloaded shelf on the Library page",
              '"local:downloads"' not in t
              and "fun libraryDeviceItems(downloadedReleases: List<SavedCollection>): List<ShelfItem> { return emptyList() }" in t)
    lf = os.path.join(root, "app/src/main/java/com/music/laya/ui/screens/LocalFolder.kt")
    if os.path.exists(lf):
        t = read(lf)
        check("no download buttons in a device folder",
              "RowDownloadButton" not in t and "folder.onDownload?.let" not in t)
    cm = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/components/Common.kt")
    if os.path.exists(cm):
        t = read(cm)
        check("the downloaded badge draws nothing",
              "fun DownloadedBadge(videoId: String, tint: Color, modifier: Modifier = Modifier) {  }" in t)
    host = os.path.join(root, "app/src/main/java/com/music/laya/ui/AndroidAppUiHost.kt")
    if os.path.exists(host):
        t = read(host)
        check("no downloaded ids are answered",
              "override fun downloadedIds(): Set<String> = emptySet()" in t
              and "Downloads.saved" not in t)
    ma = os.path.join(root, "app/src/main/java/com/music/laya/MainActivity.kt")
    if os.path.exists(ma):
        t = read(ma)
        check("no download manager button or sheet",
              "TopBarDownloadButton" not in t
              and "DownloadManagerSheet" not in t
              and "showDownloadManager" not in t
              and "DownloadSession" not in t)
    pb = os.path.join(root, "app/src/main/java/com/music/laya/playback/PlaybackService.kt")
    if os.path.exists(pb):
        t = read(pb)
        check("Android Auto offers no Downloads folder",
              "createFolderItem(MEDIA_DOWNLOADS_ID, getString(R.string.downloads), folderType" not in t)

    # ── the remaining launch deferrals ───────────────────────────────────
    mvm = os.path.join(root, "app/src/main/java/com/music/laya/ui/MainViewModel.kt")
    if os.path.exists(mvm):
        t = read(mvm)
        check("the account and playlists do not load at launch",
              "        if (_signedIn.value) {\n            loadLibrary()\n            loadAccount()\n            loadPlaylists()\n        }\n" not in t
              and "        if (_signedIn.value) {\n            loadLibrary()\n        }\n" in t
              and "private var accountRequested = false" in t
              and "fun onAccountShown() {" in t
              and "private var playlistsRequested = false" in t
              and "fun onPlaylistsShown() {" in t)
    if os.path.exists(ma):
        t = read(ma)
        check("an account surface asks for the account",
              "viewModel.onAccountShown()" in t)
    if os.path.exists(la_app):
        t = read(la_app)
        check("no session-scope or signature health check at launch",
              "ensureSessionScope()" not in t and "refreshServer()" not in t)
    sig = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/canvas/ArtistSignatures.kt")
    if os.path.exists(sig):
        t = read(sig)
        check("the signature health check runs on first use",
              "suspend fun ensureServer()" in t
              and "if (!AppSettings.signatureApiEnabled.value || serverChecked) return" in t)
    ass = os.path.join(root, "app/src/main/java/com/music/laya/ui/components/ArtistSignatureState.kt")
    if os.path.exists(ass):
        check("the artist header asks for the signature server",
              "ArtistSignatureRepository.ensureServer()" in read(ass))
    itx = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/innertube/InnerTubeXResolver.kt")
    if os.path.exists(itx):
        t = read(itx)
        check("InnerTubeX does not warm up at launch",
              "warm(WARM_DELAY_MS)" not in t
              and "warm(0)" in t
              and "cipherService.setPreprocessedPlayerCache(::readPlayer, ::writePlayer)" in t)

    # ── no automatic catalog refresh at launch for a returning listener ──
    if os.path.exists(mvm):
        t = read(mvm)
        check("a returning listener's Home waits for a user action",
              "if (_signedIn.value) {\n            homeDeferredForProfile = true\n        } else {\n            loadHome()\n        }" in t
              and "private var homeDeferredForProfile = false" in t
              and t.index("private var homeDeferredForProfile = false") < t.index("    init {"))
        check("the launch composition does not refresh Home",
              "val launchComposition = !homeShownOnce" in t
              and "if (homeShownOnce) homeStale = true" in t)
    hs = os.path.join(root, "sharedUi/src/commonMain/kotlin/com/music/laya/ui/screens/HomeScreen.kt")
    if os.path.exists(hs):
        t = read(hs)
        check("Spotify's Home rows wait for a refresh gesture at launch",
              "if (spotifyFeedSeen || !spotifyConnected) SpotifyHomeFeed.refresh(spotifyConnected)" in t)

    # ── presence: the heartbeat waits for the listener to use the app ────
    ap = os.path.join(root, "app/src/main/java/com/music/laya/data/presence/AndroidPresence.kt")
    if os.path.exists(ap):
        t = read(ap)
        i = t.find("fun install(")
        install_body = t[i:match_brace(t, t.index("{", i)) + 1] if i >= 0 else ""
        check("presence install only records the application",
              install_body.rstrip().endswith("this.app = app\n    }")
              and "ProcessLifecycleOwner" not in install_body
              and "installId(" not in install_body, install_body)
        check("presence starts on first use, once, and still counts while open",
              "    @Synchronized\n    fun start() {\n        if (started) return\n" in t
              and "ProcessLifecycleOwner.get().lifecycle.addObserver" in t
              and "override fun onStart(owner: LifecycleOwner) = presence.setOpen(true)" in t
              and "override fun onStop(owner: LifecycleOwner) = presence.setOpen(false)" in t)
    if os.path.exists(la_app):
        t = read(la_app)
        check("launch installs presence but never starts it",
              "com.music.laya.data.presence.AndroidPresence.install(this)" in t
              and "AndroidPresence.start(" not in t)
    if os.path.exists(ma):
        t = read(ma)
        check("the first gesture on the window starts presence",
              "    override fun onUserInteraction() {\n        super.onUserInteraction()\n"
              "        com.music.laya.data.presence.AndroidPresence.start()\n    }\n" in t)
    if os.path.exists(pb):
        t = read(pb)
        check("the first track that plays starts presence",
              "            if (isPlaying) com.music.laya.data.presence.AndroidPresence.start()\n"
              in t)
    pr = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/presence/Presence.kt")
    if os.path.exists(pr):
        t = read(pr)
        check("the presence heartbeat itself is unchanged",
              "fun setOpen(isOpen: Boolean) {" in t and "open.collectLatest { isOpen ->" in t)

    # ── the cache limit floor, and the evictor that enforces it ──────────
    st = os.path.join(root, "shared/src/commonMain/kotlin/com/music/laya/data/settings/AppSettings.kt")
    if os.path.exists(st):
        t = read(st)
        check("the audio cache limit goes down to 256 MB",
              "const val MIN_CACHE_LIMIT_BYTES = 256L * 1024 * 1024" in t
              and "const val DEFAULT_CACHE_LIMIT_BYTES = 512L * 1024 * 1024" in t
              and "value.coerceAtLeast(MIN_CACHE_LIMIT_BYTES)" in t)
    if os.path.exists(ss):
        t = read(ss)
        check("the cache limit slider starts at 256 MB",
              "valueRange = (AppSettings.MIN_CACHE_LIMIT_BYTES / (1024 * 1024)).toFloat().." in t)
    ac = os.path.join(root, "app/src/main/java/com/music/laya/playback/AudioCache.kt")
    if os.path.exists(ac):
        t = read(ac)
        check("the cache evictor follows the limit and applies it at once",
              "evictor.maxBytes = AppSettings.audioCacheLimitBytes.value" in t
              and "AppSettings.audioCacheLimitBytes.collect { maxBytes ->" in t
              and "evictor.maxBytes = maxBytes" in t
              and "evictor.applyNow(cache)" in t
              and "SimpleCache(dir, evictor, databaseProvider)" in t)
    ev = os.path.join(root, "app/src/main/java/com/music/laya/playback/DynamicLruCacheEvictor.kt")
    if os.path.exists(ev):
        t = read(ev)
        check("the evictor evicts down to maxBytes, protected heads included",
              "while (currentSize + requiredSpace > maxBytes)" in t
              and "cache.removeSpan(leastRecentlyUsed.first())" in t
              and "val oldest = protectedHeads.pollFirst() ?: return" in t
              and "fun applyNow(cache: Cache) = evictCache(cache, 0)" in t)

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
    for fn in (strip_settings, strip_app_gradle, strip_baseline_profile, strip_liquid_glass, unlock_dolby, strip_update_check,
               neutralise_launch_work, strip_music_recognition, strip_cast_and_wear,
               strip_ui_entry_points,
               neutralise_feature_objects, strip_onnx_runtime, strip_play_lag,
               strip_cold_start_alloc, strip_launch_paging, strip_liked_music_walk,
               strip_launch_lyrics, strip_laya_only_launch,
               strip_downloads, strip_launch_reads, strip_presence_deferral, strip_launch_deferrals,
               strip_launch_refresh,
               strip_cache_floor,
               strip_foreign_abis, strip_resources, strip_compose_locales, filter_locales,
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
        # A RuleError is the pipeline saying upstream moved: the strip stops here
        # rather than shipping a build whose patches quietly did not apply.
        try:
            strip(root)
        except RuleError as e:
            print(f"\n  STRIP FAILED: {e}", file=sys.stderr)
            sys.exit(2)
        write_report(root, sha, started)

    if a.cmd in ("all", "verify"):
        print("verifying ...")
        if not verify(root):
            sys.exit(1)


if __name__ == "__main__":
    main()
