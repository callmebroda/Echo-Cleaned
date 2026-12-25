#!/usr/bin/env python3
"""
bitchordlite - realtime strip pipeline for BitChord.

Clones upstream, applies the removal rules, verifies, leaves a tree to build.

    python3 bitchordlite.py all            # fetch + strip + verify
    python3 bitchordlite.py all --ref v1.12
    python3 bitchordlite.py verify --dest ./x

BitChord is the project Laya is a fork of (Laya's README says so, and
github.com/kushagrasinghx/BitChord redirects to TeamBitChord/BitChord), so the
rules follow tools/layalite's: the same features go, anchored against this
tree's own names. Everything layalite removes that BitChord never had — the
Shazam music recognition, the AI blocklist — has nothing to remove here and
says so in the report rather than pretending.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

UPSTREAM = "https://github.com/TeamBitChord/BitChord.git"
APP_ID = "com.broda.bitchord"
PKG = "com.music.bitchord"
SRC = "app/src/main/java/com/music/bitchord"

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


def drop_else_branch(s, pattern, what):
    """Delete one `} else if (...) { ... }` branch, keeping its leading brace."""
    m = re.search(pattern, s)
    if not m:
        raise RuleError(f"anchor not found ({what}): /{pattern}/")
    brace = s.index("{", m.start())
    end = match_brace(s, brace) + 1
    if s[end:end + 1] == "\n":
        end += 1
    return s[:m.start()] + "}" + s[end:]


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


def _decl_end(s, i, signature, start):
    """Where the declaration whose signature starts at [i] ends.

    Scanned from the start of the declaration so that a multi-line parameter
    list balances. A brace body ends at its closing brace; an expression body
    (`= …`) ends at the first newline at depth zero that is followed by a line
    no deeper than the declaration itself — which is where the next member
    starts.
    """
    decl_indent = len(signature) - len(signature.lstrip(" \t"))
    depth, p, n = 0, i, len(s)
    while p < n:
        c = s[p]
        if c in "\"'":
            p = _skip_literal(s, p)
            continue
        if s.startswith("//", p):
            q = s.find("\n", p)
            p = n if q < 0 else q
            continue
        if s.startswith("/*", p):
            q = s.find("*/", p)
            p = n if q < 0 else q + 2
            continue
        if c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif c == "\n" and depth <= 0:
            q = p + 1
            while q < n and s[q] in " \t\r":
                q += 1
            if q >= n:
                return n
            if s[q] == "\n":
                p += 1
                continue
            if q - (s.rfind("\n", 0, q) + 1) <= decl_indent:
                return p
        p += 1
    return n


def _swap_decl(s, signature, replacement, what):
    """Replace one whole declaration (with its KDoc and annotations)."""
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
    end = _decl_end(s, i, signature, start)
    if s[end:end + 1] == "\n":
        end += 1
    if replacement and not replacement.endswith("\n"):
        replacement += "\n"
    return s[:start] + replacement + s[end:]


def _blank_body(s, signature, body, what):
    """Replace the body of one function with `body`."""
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


# --------------------------------------------------------------------------
# rules
# --------------------------------------------------------------------------

def strip_settings(root):
    """Phone only: drop the TV and Wear OS modules from the build."""
    p = os.path.join(root, "settings.gradle.kts")
    s = read(p)
    dropped = []
    for mod in (":tv", ":wearos"):
        pat = re.compile(r'\n *include\("%s"\)' % re.escape(mod))
        if pat.search(s):
            s = pat.sub("", s)
            dropped.append(mod)
    if dropped:
        write(p, s)
        log("modules", f"removed from the build: {', '.join(dropped)}")


def filter_locales(root):
    """Keep only English in resources.arsc.

    Deleting values-* folders only removes our own strings; the merged resource
    table still carries every language from the libraries. The AGP locale
    filter strips those too. It goes inside the androidResources block the app
    already has.
    """
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    if "localeFilters" in s:
        return
    anchor = ('        ignoreAssetsPattern = "!.svn:!.git:!.ds_store:!*.scc:.*:!CVS:'
              '!thumbs.db:!picasa.ini:!*~:!*.onnx"\n    }')
    s = sub_once(
        s,
        re.escape(anchor),
        anchor[:-len("\n    }")] + '\n        localeFilters += listOf("en")\n    }',
        "androidResources block")
    write(p, s)
    log("res", "locale filter: en only in resources.arsc")


def strip_app_gradle(root):
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    orig = s

    # install as com.broda.bitchord
    s, n = re.subn(r'applicationId = "com\.music\.bitchord"',
                   f'applicationId = "{APP_ID}"', s)
    if n != 1:
        raise RuleError(f"applicationId anchor matched {n} times")
    s = re.sub(r'\n *applicationId = "com\.dev\.bitchord"', "", s)

    # one variant: drop the dev/prod dimension
    s = re.sub(r"\n *// applicationId can only be overridden per flavor[^\n]*\n"
               r"(?: *//[^\n]*\n)*", "\n", s)
    s = re.sub(r"\n *flavorDimensions \+= [^\n]*", "", s)
    s = drop_block(s, r"productFlavors\s*\{", "productFlavors")

    # the watch APK bundling task goes with the watch module
    s = drop_block(s, r'if \(providers\.gradleProperty\("bitchord\.bundleWear"\)',
                   "bundleWearApk block")

    # arm64 only: replace the split block with a filter
    s = drop_block(s, r"splits\s*\{", "splits")
    s = sub_once(s, r"(\n *minSdk = \d+\n)",
                 "\\1        ndk { abiFilters += listOf(\"arm64-v8a\") }\n",
                 "minSdk anchor")

    # no keystore in CI: sign the release with the debug key so the APK installs.
    s = sub_once(s, r'signingConfig = signingConfigs\.findByName\("release"\)',
                 'signingConfig = signingConfigs.getByName("debug")',
                 "release signing")

    if s != orig:
        write(p, s)
        log("gradle", f"single variant, arm64-v8a only, applicationId {APP_ID}, debug-signed release")


# --------------------------------------------------------------------------
# Google Play Services: the Cast sender, the watch bridge and Drive sign-in
# --------------------------------------------------------------------------

CAST_STUB = '''package com.music.bitchord.playback.cast

import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import android.net.Uri
import androidx.media3.exoplayer.ExoPlayer
import kotlinx.coroutines.CoroutineScope

/**
 * A stream the receiver can open by itself: a URL and what it holds.
 */
class CastStream(val url: String, val mimeType: String)

/**
 * Told when the receiver changes something the session player reports as its own.
 */
interface CastSink {
    /** Play state, buffering, or the playhead moved. */
    fun onRemotePlaybackChanged()

    /** The music moved to a receiver, or back. */
    fun onRemoteRouteChanged()

    /** The receiver's volume changed, from here or from its own remote. */
    fun onRemoteVolumeChanged()
}

/**
 * What played on a Cast receiver.
 *
 * This build ships no Cast framework — it comes in with Google Play services —
 * so there is never a receiver: [active] is false for good and every call is a
 * no-op. The session player still asks, and still gets "no remote speaker", so
 * the queue, the notification and the widget keep reading the phone's own
 * player.
 */
class CastPlayback(
    private val scope: CoroutineScope,
    private val localPlayer: () -> ExoPlayer?,
    private val resolve: suspend (MediaItem) -> CastStream?,
    private val say: (Int) -> Unit,
) : RemoteSpeaker {
    override var sink: CastSink? = null

    /** Whether the receiver is the speaker. Never, in this build. */
    override val active: Boolean get() = false
    override val playWhenReady: Boolean get() = false
    override val isPlaying: Boolean get() = false
    override val playbackState: Int get() = Player.STATE_IDLE
    override val positionMs: Long get() = 0L
    override val durationMs: Long get() = C.TIME_UNSET
    override val deviceVolume: Int get() = 0

    /** Kept for the controller's sake; nothing reads it when nothing can cast. */
    var resumeHereOnEnd = false

    override fun play() = Unit
    override fun pause() = Unit
    override fun seekTo(positionMs: Long) = Unit
    override fun setVolume(fraction: Float) = Unit
    override fun onLocalTransition(item: MediaItem?, reason: Int) = Unit
    override fun onLocalQueueChanged() = Unit
    override fun onLocalRepeatChanged(repeatMode: Int) = Unit
    override fun onLocalStartedPlaying(player: Player) = Unit

    fun release() = Unit

    companion object {
        /** What a URL holds, from its query or its extension. */
        fun mimeTypeOf(uri: Uri): String {
            uri.getQueryParameter("mime")?.takeIf { it.isNotBlank() }?.let { return it }
            val path = uri.lastPathSegment?.lowercase().orEmpty()
            return when {
                path.endsWith(".flac") -> "audio/flac"
                path.endsWith(".m4a") || path.endsWith(".mp4") -> "audio/mp4"
                path.endsWith(".webm") -> "audio/webm"
                path.endsWith(".ogg") || path.endsWith(".opus") -> "audio/ogg"
                path.endsWith(".mp3") -> "audio/mpeg"
                else -> "audio/mp4"
            }
        }
    }
}
'''

CAST_CONTROLLER_STUB = '''package com.music.bitchord.playback.cast

import android.content.Context
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * The Cast sender, without Google Play services.
 *
 * There is no Cast framework to discover or connect with, so the state stays
 * "not supported, not casting" for good — which is exactly what the player
 * already draws for a phone that cannot cast.
 */
object CastController {

    data class Device(val id: String = "", val name: String = "")

    data class State(
        val supported: Boolean = false,
        val devices: List<Device> = emptyList(),
        val connectedName: String? = null,
        val connecting: Boolean = false,
    ) {
        val casting: Boolean get() = connectedName != null
    }

    private val _state = MutableStateFlow(State())
    val state: StateFlow<State> = _state.asStateFlow()

    private val _volume = MutableStateFlow(1f)
    val volume: StateFlow<Float> = _volume.asStateFlow()

    fun ensureStarted(context: Context) = Unit

    fun attach(target: CastPlayback) = Unit

    fun detach(target: CastPlayback) = Unit

    fun discover(active: Boolean): () -> Unit = {}

    fun connect(deviceId: String) = Unit

    fun disconnect(resumeHere: Boolean) = Unit

    fun setVolume(level: Float) = Unit
}
'''

WEAR_BRIDGE_STUB = '''package com.music.bitchord.wear

import android.content.Context
import androidx.media3.common.Player
import androidx.media3.datasource.DataSource
import androidx.media3.exoplayer.ExoPlayer
import com.music.bitchord.playback.cast.NoSpeaker
import com.music.bitchord.playback.cast.RemoteSpeaker
import com.music.bitchord.widget.MediaWidgetSnapshot
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow

/**
 * The watch bridge, without Google Play services.
 *
 * The Wear OS Data Layer arrives with Play services, and this build ships none,
 * so nothing is sent to a watch, no watch is looked for and no watch can be the
 * speaker. The shape stays: the player still publishes what it is playing, the
 * output sheet still asks what outputs there are, and both get "none".
 */
object WearBridge {

    private val _watchSession = MutableStateFlow(false)
    val watchSession: StateFlow<Boolean> = _watchSession.asStateFlow()

    private val _watchOutput = MutableStateFlow(WatchOutputState())
    val watchOutput: StateFlow<WatchOutputState> = _watchOutput.asStateFlow()

    fun attachStreams(factory: DataSource.Factory?) = Unit

    fun refreshWatchOutput(context: Context) = Unit

    fun selectWatchOutput() = Unit

    fun leaveWatchOutput() = Unit

    fun setWatchVolume(fraction: Float) = Unit

    fun createSpeaker(
        context: Context,
        scope: CoroutineScope,
        localPlayer: () -> ExoPlayer?,
        onChanged: () -> Unit,
    ): RemoteSpeaker = NoSpeaker

    fun releaseSpeaker() = Unit

    internal fun publish(context: Context, snapshot: MediaWidgetSnapshot, player: Player, playing: Boolean?) = Unit

    internal fun republish(context: Context, player: Player) = Unit
}
'''

PRIMARY_BUTTON = '''package com.music.bitchord.ui.screens

import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp

/** A page's one big action: full width, fully rounded. */
@Composable
internal fun PrimaryButton(text: String, enabled: Boolean, onClick: () -> Unit) {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(50.dp)
            .alpha(if (enabled) 1f else 0.35f)
            .clip(RoundedCornerShape(25.dp))
            .background(MaterialTheme.colorScheme.primary)
            .clickable(enabled = enabled, onClick = onClick),
        contentAlignment = Alignment.Center,
    ) {
        Text(
            text = text,
            style = MaterialTheme.typography.titleMedium.copy(fontWeight = FontWeight.SemiBold),
            color = MaterialTheme.colorScheme.onPrimary,
        )
    }
}
'''

DRIVE_AUTH_STUB = '''package com.music.bitchord.data.backup

import android.app.PendingIntent
import android.content.Context
import android.content.Intent

/**
 * Permission to keep one hidden folder in the listener's Google Drive.
 *
 * Without Google Play services there is no authorization sheet to ask with, so
 * there is no grant: [available] answers false — which is what the backup
 * screen already reads to say the feature is not usable here — and
 * [authorize] refuses instead of pretending a token exists. Everything else in
 * the backup code is plain OkHttp against Drive's REST API and is left as it
 * is.
 */
object DriveAuth {

    sealed interface Outcome {
        data class Granted(val accessToken: String) : Outcome

        /** The sheet has to be shown: only an activity can start [intent]. */
        data class NeedsConsent(val intent: PendingIntent) : Outcome
    }

    private const val UNAVAILABLE =
        "Google Drive backup needs Google Play services, which this build does not include"

    /** Whether this device has Google Play services to sign in with at all. */
    fun available(context: Context): Boolean = false

    suspend fun authorize(context: Context, account: String?): Outcome =
        throw IllegalStateException(UNAVAILABLE)

    fun fromIntent(context: Context, data: Intent?): Outcome =
        throw IllegalStateException(UNAVAILABLE)

    suspend fun clearToken(context: Context, token: String) = Unit

    suspend fun revoke(context: Context, account: String) = Unit
}
'''


def strip_gms(root):
    """Remove Google Play Services: Cast, the watch bridge and Drive sign-in.

    The dependency is what put `play-services*.properties` and
    `firebase-encoders*.properties` into the APK. What sat on it is replaced by
    stand-ins that answer "no receiver, no watch, no grant", so the player, the
    output sheet and the settings still compile and still draw — they simply
    have nothing to talk to. The ADB client the phone used to install the watch
    app goes with the watch.
    """
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    dropped = []

    for pat, what in (
        (r'\n[ \t]*implementation\("com\.google\.android\.gms:[^\n]*', "play-services"),
        (r'\n[ \t]*implementation\("androidx\.mediarouter:[^\n]*', "mediarouter"),
        (r'\n[ \t]*implementation\("androidx\.wear:[^\n]*', "wear-remote-interactions"),
        (r'\n[ \t]*implementation\("com\.github\.MuntashirAkon:libadb-android:[^\n]*', "libadb"),
        (r'\n[ \t]*implementation\("org\.conscrypt:conscrypt-android:[^\n]*', "conscrypt"),
        (r'\n[ \t]*implementation\("org\.bouncycastle:bcpkix-jdk18on:[^\n]*', "bcpkix"),
    ):
        s, n = re.subn(pat, "", s)
        if n:
            dropped.append(f"{what} x{n}")

    # the libadb block's closing brace and its exclude() line go with the call
    s = re.sub(r'\n[ \t]*exclude\(group = "org\.bouncycastle"\)\n[ \t]*\}\n', "\n", s)
    if dropped:
        write(p, s)
        log("gms", "dropped from :app: " + ", ".join(dropped))

    # the dev/prod flavour is gone, so the cleartext allowance that hung on it is
    policy = os.path.join(root, SRC, "data/sources/CleartextPolicy.kt")
    s2 = read(policy)
    s2 = _swap_text(s2, '    return BuildConfig.FLAVOR == "dev" || isLocalNetworkHost(host)',
                    "    return isLocalNetworkHost(host)", "CleartextPolicy BuildConfig.FLAVOR")
    write(policy, s2)
    log("gradle", "cleartext stays allowed on the local network only: no dev flavour to allow it everywhere")


    # the Cast options provider and the watch command service leave the manifest
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    s = _drop_text(s, (
        "        <!-- Where the Cast framework asks how this app wants to cast. -->\n"
        "        <meta-data\n"
        '            android:name="com.google.android.gms.cast.framework.OPTIONS_PROVIDER_CLASS_NAME"\n'
        '            android:value="com.music.bitchord.playback.cast.CastOptionsProvider" />\n'),
        "the Cast options provider meta-data")
    s = _drop_text(s, (
        "        <!--\n"
        "          Commands from the BitChord watch app (wearos/). Exported because Play\n"
        "          services binds it; only messages from the same package and signing key\n"
        "          on a paired watch are ever delivered, and only under this path.\n"
        "        -->\n"
        "        <service\n"
        '            android:name=".wear.WearCommandService"\n'
        '            android:exported="true">\n'
        "            <intent-filter>\n"
        '                <action android:name="com.google.android.gms.wearable.MESSAGE_RECEIVED" />\n'
        "                <data\n"
        '                    android:host="*"\n'
        '                    android:pathPrefix="/bitchord/command"\n'
        '                    android:scheme="wear" />\n'
        "            </intent-filter>\n"
        "            <!-- The watch's player reading a track through the phone. -->\n"
        "            <intent-filter>\n"
        '                <action android:name="com.google.android.gms.wearable.CHANNEL_EVENT" />\n'
        "                <data\n"
        '                    android:host="*"\n'
        '                    android:pathPrefix="/bitchord/stream"\n'
        '                    android:scheme="wear" />\n'
        "            </intent-filter>\n"
        "        </service>\n"),
        "the watch command service")
    write(p, s)
    log("gms", "manifest: the Cast options provider and the watch command service removed")

    # the sources that spoke to Play services
    write(os.path.join(root, SRC, "playback/cast/CastPlayback.kt"), CAST_STUB)
    write(os.path.join(root, SRC, "playback/cast/CastController.kt"), CAST_CONTROLLER_STUB)
    write(os.path.join(root, SRC, "wear/WearBridge.kt"), WEAR_BRIDGE_STUB)
    write(os.path.join(root, SRC, "data/backup/DriveAuth.kt"), DRIVE_AUTH_STUB)
    log("gms", "CastPlayback, CastController, WearBridge and DriveAuth replaced with inert stand-ins")

    # PrimaryButton was defined in the Wear OS page and is used by the backup
    # screen too, so it moves to a file of its own rather than going with it.
    write(os.path.join(root, SRC, "ui/screens/PrimaryButton.kt"), PRIMARY_BUTTON)

    for rel in (
        f"{SRC}/playback/cast/CastOptionsProvider.kt",
        f"{SRC}/wear/WatchInstaller.kt",
        f"{SRC}/wear/WatchInstallTypes.kt",
        f"{SRC}/ui/components/CastDialog.kt",
        f"{SRC}/ui/screens/WearOsSettings.kt",
    ):
        if not delete_path(root, rel):
            raise RuleError(f"gms: {rel} is missing")
    log("gms", "deleted CastOptionsProvider.kt, CastDialog.kt, WatchInstaller.kt, "
               "WatchInstallTypes.kt and WearOsSettings.kt")

    # the player host's Cast dialog is a no-op, and the Wear OS page has no route
    p = os.path.join(root, SRC, "ui/player/AndroidPlayerHost.kt")
    s = read(p)
    s = _swap_text(s, (
        "    @Composable\n"
        "    override fun CastDialog(hazeState: HazeState, onDismiss: () -> Unit) =\n"
        "        com.music.bitchord.ui.components.CastDialog(hazeState = hazeState, onDismiss = onDismiss)\n"),
        ("    @Composable\n"
         "    override fun CastDialog(hazeState: HazeState, onDismiss: () -> Unit) = Unit\n"),
        "AndroidPlayerHost.CastDialog")
    write(p, s)

    # the backup screen caught Play services' own exception type for the consent sheet
    p = os.path.join(root, SRC, "ui/screens/DriveBackupScreen.kt")
    s = read(p)
    s = _drop_lines(s, "import com.google.android.gms.common.api.ApiException", "ApiException import")
    s = _drop_lines(s, "import com.google.android.gms.common.api.CommonStatusCodes",
                    "CommonStatusCodes import")
    s = _drop_text(s, (
        "            } catch (e: ApiException) {\n"
        "                if (e.statusCode != CommonStatusCodes.CANCELED) {\n"
        "                    connectError = e.message ?: context.getString(R.string.unknown_error)\n"
        "                }\n"), "the Play services catch in the consent answer")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/bitchord/ui/navigation/AppNavigator.kt")
    s = read(p)
    s = _drop_lines(s, "data object WearOs : AppRoute", "AppRoute.WearOs")
    write(p, s)

    # the settings screen loses the watch row and its callback
    p = os.path.join(root, SRC, "ui/screens/SettingsSheet.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.bitchord.wear.WatchInstaller", "WatchInstaller import")
    s = _drop_lines(s, "onWearOs: () -> Unit,", "onWearOs parameter")
    s = _swap_text(s, "    val watchAvailable = remember { WatchInstaller.available(context) }",
                   "    val watchAvailable = false", "watchAvailable")
    s = _drop_text(s, (
        "                if (watchAvailable) {\n"
        "                    SettingsGroup {\n"
        "                        WearOsSettingsRow(onClick = onWearOs)\n"
        "                    }\n"
        "                }\n"), "the Wear OS settings row")
    s = _drop_text(s, (
        "        // Only in a build that carries the watch app — see app/build.gradle.kts.\n"
        "        // On the main page it is listed with the categories; here it answers\n"
        "        // a search.\n"
        "        if (searching && watchAvailable) {\n"
        "            SearchableSettingsGroup(search) {\n"
        '                row(stringResource(R.string.wear_os_section), "watch", "wear os", "galaxy watch", '
        '"pixel watch", "install") {\n'
        "                    WearOsSettingsRow(onClick = onWearOs)\n"
        "                }\n"
        "            }\n"
        "        }\n"), "the Wear OS search row")
    write(p, s)
    log("gms", "settings: the Wear OS row and its callback removed")

    # MainActivity: the watch page, its title and its settings callback
    p = os.path.join(root, "app/src/main/java/com/music/bitchord/MainActivity.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.bitchord.ui.screens.WearOsScreen", "WearOsScreen import")
    s = drop_else_branch(s, r"\} else if \(pageRoute == AppRoute\.WearOs\)\s*\{",
                         "the Wear OS page branch")
    s = _drop_lines(s, "onWearOs = { navigator.push(AppRoute.WearOs) },", "onWearOs callback")
    s = _drop_lines(s, "AppRoute.WearOs -> stringResource(R.string.wear_os_page_title)",
                    "the Wear OS page title")
    write(p, s)
    log("gms", "MainActivity: the Wear OS page, its title and its callback removed")


# --------------------------------------------------------------------------
# ONNX Runtime: the ~25 MB native library behind Automix and Karaoke
# --------------------------------------------------------------------------

def strip_onnx_runtime(root):
    """Drop the ONNX Runtime AAR and stub the three files that called it.

    Automix and karaoke keep their packages, their callers and their call sites;
    what goes is the native runtime and its Java API. Each stub answers "no
    model" — no grid, no mask, no stems — which is the answer every caller
    already handles for a model that has not been downloaded.
    """
    for mod in ("app", "shared", "tv"):
        f = os.path.join(root, mod, "build.gradle.kts")
        if not os.path.exists(f):
            continue
        t = read(f)
        t2 = re.sub(r'\n[ \t]*[a-z]*[Ii]mplementation\(files\("[^"]*onnxruntime[^"]*"\)\)', "", t)
        t2 = re.sub(r'\n[ \t]*[a-z]*[Ii]mplementation\("com\.microsoft\.onnxruntime[^\n]*', "", t2)
        t2 = re.sub(r"\n[ \t]*compileOnly\(\"com\.microsoft\.onnxruntime[^\n]*", "", t2)
        if t2 != t:
            write(f, t2)
            log("onnx", f"dropped the onnxruntime dependency from :{mod}")

    removed = False
    libs = os.path.join(root, "app/libs")
    if os.path.isdir(libs):
        for name in os.listdir(libs):
            if "onnxruntime" in name:
                os.remove(os.path.join(libs, name))
                removed = True
    if removed:
        log("onnx", "deleted the onnxruntime AAR from app/libs")

    # ── BeatTracker ─────────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/playback/smart/BeatTracker.kt")
    s = read(p)
    s = _drop_lines(s, "import ai.onnxruntime.OnnxTensor", "BeatTracker OnnxTensor import")
    s = _drop_lines(s, "import ai.onnxruntime.OrtEnvironment", "BeatTracker OrtEnvironment import")
    s = _drop_lines(s, "import ai.onnxruntime.OrtSession", "BeatTracker OrtSession import")
    s = _drop_decl(s, "    private fun session(): OrtSession? {", "BeatTracker.session")
    s = _drop_decl(s, "    private fun open(path: String, threads: Int, level: OrtSession.SessionOptions.OptLevel): OrtSession {",
                   "BeatTracker.open")
    s = _swap_decl(s, "    private fun infer(\n        session: OrtSession,", "", "BeatTracker.infer")
    s = _drop_text(s, (
        "    @Volatile private var session: OrtSession? = null\n"
        "    @Volatile private var sessionThreads = 0\n"
        "    private val lock = Any()\n\n"), "BeatTracker session fields")
    s = _blank_body(s, "    fun track(pcm: FloatArray, offsetSeconds: Double = 0.0): Grid?",
                    "return null", "BeatTracker.track")
    s = _blank_body(s, "    fun release()", "", "BeatTracker.release")
    write(p, s)
    log("onnx", "BeatTracker inert: no session, track() answers no grid")

    # ── VocalTracker ────────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/playback/smart/VocalTracker.kt")
    s = read(p)
    for imp in ("import ai.onnxruntime.OnnxTensor", "import ai.onnxruntime.OrtEnvironment",
                "import ai.onnxruntime.OrtSession"):
        s = _drop_lines(s, imp, f"VocalTracker {imp}")
    s = _drop_decl(s, "    private fun session(): OrtSession? {", "VocalTracker.session")
    s = _drop_decl(s, "    private fun open(path: String, threads: Int, level: OrtSession.SessionOptions.OptLevel): OrtSession {",
                   "VocalTracker.open")
    s = _swap_decl(s, "    private fun <T> infer(", "", "VocalTracker.infer")
    s = _drop_text(s, (
        "    @Volatile private var session: OrtSession? = null\n"
        "    @Volatile private var sessionThreads = 0\n"
        "    private val lock = Any()\n\n"), "VocalTracker session fields")
    s = _swap_decl(s, "    fun track(left: FloatArray, right: FloatArray, rate: Double): FloatArray? =",
                   "    fun track(left: FloatArray, right: FloatArray, rate: Double): FloatArray? = null",
                   "VocalTracker.track")
    s = _swap_decl(s, "    fun mask(left: FloatArray, right: FloatArray, rate: Double): VocalMask? =",
                   "    fun mask(left: FloatArray, right: FloatArray, rate: Double): VocalMask? = null",
                   "VocalTracker.mask")
    s = _blank_body(s, "    fun release()", "", "VocalTracker.release")
    write(p, s)
    log("onnx", "VocalTracker inert: track() and mask() answer null")

    # ── StemSeparator ───────────────────────────────────────────────────
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/playback/karaoke/StemSeparator.kt")
    s = read(p)
    for imp in ("import ai.onnxruntime.OnnxTensor", "import ai.onnxruntime.OrtEnvironment",
                "import ai.onnxruntime.OrtSession"):
        s = _drop_lines(s, imp, f"StemSeparator {imp}")
    s = _drop_decl(s, "    private fun session(threads: Int): OrtSession? {", "StemSeparator.session")
    s = _drop_decl(s, "    private fun open(path: String, threads: Int, level: OrtSession.SessionOptions.OptLevel): OrtSession {",
                   "StemSeparator.open")
    s = _drop_text(s, (
        "    @Volatile private var session: OrtSession? = null\n"
        "    @Volatile private var sessionThreads = 0\n"
        "    private val lock = Any()\n\n"), "StemSeparator session fields")
    s = _blank_body(s, "    fun close()", "", "StemSeparator.close")
    s = _blank_body(s, "    fun separate(left: FloatArray, right: FloatArray): Result?",
                    "return null", "StemSeparator.separate")
    write(p, s)
    log("onnx", "StemSeparator inert: no session, separate() answers null")


# --------------------------------------------------------------------------
# launch, canvas, video
# --------------------------------------------------------------------------

def neutralise_launch_work(root):
    """Stop the work that ran on the main thread at every cold start."""
    p = os.path.join(root, "app/src/main/java/com/music/bitchord/BitChordApplication.kt")
    s = read(p)
    s = _drop_lines(s, "            CanvasCache.init(this)", "CanvasCache.init call")
    s = _drop_lines(s, "com.music.bitchord.playback.karaoke.KaraokeDevice.install(this)",
                    "KaraokeDevice.install call")
    s = _drop_lines(s, "com.music.bitchord.playback.smart.AutomixModels.install(this)",
                    "AutomixModels.install call")
    s = _swap_text(s, "        backgroundInit.join()\n", (
        "        // The startup thread is left to finish on its own. It opens the source registry\n"
        "        // and InnerTubeX, and nothing the first frame draws waits on them.\n"),
        "backgroundInit.join")
    write(p, s)

    # TrackAnalyzer's init called AutomixModels.install(context) too, with the
    # PlaybackService as the context. The service is not attached yet when the
    # field is built, so applicationContext is null and the constructor throws:
    # the app died before the first screen. The Application call is gone above
    # and every other use of filesDir is null-safe, so the line goes.
    p = os.path.join(root, SRC, "playback/smart/TrackAnalyzer.kt")
    s = read(p)
    s = _drop_lines(s, "        AutomixModels.install(context)",
                    "TrackAnalyzer AutomixModels.install call")
    write(p, s)
    log("launch", "startup no longer runs CanvasCache.init, KaraokeDevice.install or "
                  "AutomixModels.install, the analyzer does not install the models with an "
                  "unattached service as context, and the main thread no longer joins the "
                  "startup thread")


def strip_play_lag(root):
    """Songs only: no music video loaded or drawn, and the animated cover off.

    The audio-version swap (a video row playing its official audio release) is
    left alone: it is about audio, not video.
    """
    p = os.path.join(root, SRC, "ui/player/MusicVideoPlayer.kt")
    s = read(p)
    s = _blank_body(s, "    private fun wanted(): Song?", "return null",
                    "MusicVideoEngine.wanted")
    write(p, s)
    log("video", "MusicVideoEngine wants no picture: no video stream is resolved and no "
                 "second ExoPlayer is built")

    p = os.path.join(root, SRC, "ui/player/AndroidPlayerHost.kt")
    s = read(p)
    s = _swap_text(s, "    override val musicVideoSupported: Boolean get() = true",
                   "    override val musicVideoSupported: Boolean get() = false",
                   "AndroidPlayerHost.musicVideoSupported")
    write(p, s)
    log("video", "the player host reports no music video support: no video surface, "
                 "toggle or PiP window is offered")

    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/YtMusicRepository.kt")
    s = read(p)
    s = _blank_body(s, "    suspend fun resolveVideo(song: Song): Song?", "return null",
                    "YtMusicRepository.resolveVideo")
    write(p, s)
    log("video", "YtMusicRepository.resolveVideo answers null without a search")

    # ── the animated cover ──────────────────────────────────────────────
    p = os.path.join(root, SRC, "data/settings/AppSettings.kt")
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

    p = os.path.join(root, SRC, "data/canvas/CanvasCache.kt")
    s = read(p)
    s = _blank_body(s, "    fun init(context: Context)", "", "CanvasCache.init")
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
    log("canvas", "CanvasCache.init is a no-op: its SimpleCache is not opened at launch")


def strip_ui_entry_points(root):
    """Take the stripped features out of the UI: routes, settings rows, player menus."""
    # The Listen Together route.
    p = os.path.join(root, "app/src/main/java/com/music/bitchord/ui/navigation/AppNavigator.kt")
    s = read(p)
    s = _drop_lines(s, "data object ListenTogether : AppRoute", "AppRoute.ListenTogether")
    write(p, s)

    p = os.path.join(root, "app/src/main/java/com/music/bitchord/MainActivity.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.bitchord.ui.screens.ListenTogetherScreen",
                    "ListenTogetherScreen import")
    s = _drop_lines(s, "AppRoute.ListenTogether -> stringResource(R.string.listen_together)",
                    "listen together page title")
    s = _swap_text(s, "        navigator.reset(AppRoute.Settings, AppRoute.ListenTogether)\n",
                   "        navigator.reset(AppRoute.Settings)\n", "reset to Listen Together")
    s = _drop_text(s, (
        "    LaunchedEffect(signedIn, activeJamInviteCode) {\n"
        "        if (signedIn && activeJamInviteCode != null) {\n"
        "            navigator.pushAll(AppRoute.Settings, AppRoute.ListenTogether)\n"
        "        }\n"
        "    }\n"), "the Jam invite effect")
    s = _drop_text(s, (
        "            onListenTogether = {\n"
        "                // The player is a sheet over the page, so it has to come down\n"
        "                // for the page to be read at all.\n"
        "                dismissPlayer()\n"
        "                navigator.pushAll(AppRoute.Settings, AppRoute.ListenTogether)\n"
        "            },\n"), "player onListenTogether callback")
    s = _drop_lines(s, "onListenTogether = { navigator.push(AppRoute.ListenTogether) },",
                    "settings onListenTogether callback")
    s = drop_else_branch(s, r"\} else if \(pageRoute == AppRoute\.ListenTogether\)\s*\{",
                         "the Listen Together page branch")
    s = drop_block(s, r"if \(route == AppRoute\.ListenTogether\)\s*\{",
                   "the Listen Together top-bar actions")
    if "AppRoute.ListenTogether" in s:
        raise RuleError("AppRoute.ListenTogether still referenced in MainActivity.kt")
    write(p, s)
    log("ui", "Listen Together route, page, player callback, settings callback and top-bar "
              "actions removed")

    # The Listen Together screens themselves, and the server editor only they
    # opened.
    for rel in (f"{SRC}/ui/screens/ListenTogetherScreen.kt",
                f"{SRC}/ui/screens/ListenTogetherSheets.kt",
                f"{SRC}/ui/screens/PartyServerEditor.kt"):
        if not delete_path(root, rel):
            raise RuleError(f"ui: {rel} is missing")
    p = os.path.join(root, "app/src/main/java/com/music/bitchord/MainActivity.kt")
    s = read(p)
    s = _drop_lines(s, "import com.music.bitchord.ui.screens.PartyServerEditor", "PartyServerEditor import")
    s = _drop_lines(s, "    var editingPartyServer by remember { mutableStateOf(false) }",
                    "editingPartyServer state")
    s = _drop_lines(s, "        BackHandler(enabled = editingPartyServer) { editingPartyServer = false }",
                    "the party server back handler")
    s = drop_block(s, r"if \(editingPartyServer\)\s*\{", "the party server editor card")
    if "editingPartyServer" in s:
        raise RuleError("editingPartyServer still referenced in MainActivity.kt")
    write(p, s)
    log("ui", "ListenTogetherScreen, ListenTogetherSheets and PartyServerEditor deleted, with the "
              "dialog MainActivity opened for them")

    # The player's Listen Together callback is gone from its caller, so the
    # parameter gets a default instead of being required.
    p = os.path.join(root, "sharedUi/src/jvmSharedMain/kotlin/com/music/bitchord/ui/player/NowPlayingScreen.kt")
    s = read(p)
    s = _swap_text(s, "\n    onListenTogether: () -> Unit,", "\n    onListenTogether: () -> Unit = {},",
                   "NowPlayingScreen onListenTogether default")
    write(p, s)
    log("ui", "the player's Listen Together callback defaults to doing nothing")

    # The settings rows.
    p = os.path.join(root, SRC, "ui/screens/SettingsSheet.kt")
    s = read(p)
    s = _drop_lines(s, "onListenTogether: () -> Unit,", "onListenTogether parameter")
    s = _drop_text(s, (
        "                row(listenTogetherTitle, \"jam\", \"party\", \"sync\", \"friends\") {\n"
        "                    SettingsRow(\n"
        "                        icon = SfIcons.Groups,\n"
        "                        title = listenTogetherTitle,\n"
        "                        subtitle = party.code?.let {\n"
        "                            stringResource(R.string.listen_together_in_party, it)\n"
        "                        } ?: stringResource(R.string.listen_together_subtitle),\n"
        "                        badge = party.members.size.takeIf { party.inParty && it > 1 }?.toString(),\n"
        "                        onClick = onListenTogether,\n"
        "                    )\n"
        "                }\n"), "the Listen Together settings row")
    s = _drop_lines(s, "val bestPart by AppSettings.showBestPart.collectAsStateWithLifecycle()",
                    "bestPart state")
    s = _drop_text(s, (
        "            val bestPartTitle = stringResource(R.string.show_best_part)\n"
        "            row(bestPartTitle, \"best part\", \"chorus\", \"skip\", \"replayed\", \"highlight\") {\n"
        "                SettingsRow(\n"
        "                    icon = SfIcons.MusicNote,\n"
        "                    title = bestPartTitle,\n"
        "                    subtitle = stringResource(R.string.show_best_part_subtitle),\n"
        "                    trailing = {\n"
        "                        IosSwitch(\n"
        "                            checked = bestPart,\n"
        "                            onCheckedChange = AppSettings::setShowBestPart,\n"
        "                        )\n"
        "                    },\n"
        "                    onClick = { AppSettings.setShowBestPart(!bestPart) },\n"
        "                )\n"
        "            }\n"), "the Best Part settings row")
    write(p, s)
    log("ui", "Listen Together and Best Part settings rows removed")

    # The two strings only that row used are left over.
    for rel in ("app/src/main/res/values/strings.xml",):
        p = os.path.join(root, rel)
        if not os.path.exists(p):
            continue
        t = read(p)
        t = _drop_lines(t, '<string name="show_best_part">', f"{rel} show_best_part")
        t = _drop_lines(t, '<string name="show_best_part_subtitle">',
                        f"{rel} show_best_part_subtitle")
        write(p, t)
    log("res", "dropped the orphaned show_best_part strings from the app's own strings")

    # Best Part is off for good: the switch that turned it on is gone.
    p = os.path.join(root, SRC, "data/settings/AppSettings.kt")
    s = read(p)
    s = _swap_text(s, "showBestPart.value = prefs.getBoolean(KEY_BEST_PART, true)",
                   "showBestPart.value = false", "showBestPart load")
    s = _swap_text(s, "    fun setShowBestPart(value: Boolean) {\n        showBestPart.value = value\n",
                   "    fun setShowBestPart(value: Boolean) {\n        showBestPart.value = false\n",
                   "showBestPart setter")
    write(p, s)
    log("ui", "Best Part forced off: no most-replayed fetch on the play path")

    # The curve itself is a network fetch per track: the object stays, its
    # fetches do not.
    p = os.path.join(root, SRC, "ui/replay/year/BestParts.kt")
    s = read(p)
    s = _blank_body(s, "    private suspend fun heatmapFor(song: Song): Heatmap?",
                    "return null", "BestParts.heatmapFor")
    s = _blank_body(s, "    private suspend fun syncedLines(context: Context, song: Song, durationMs: Long): List<LyricLine>?",
                    "return null", "BestParts.syncedLines")
    write(p, s)
    log("bestpart", "BestParts fetches nothing: no most-replayed curve, no lyrics lookup")


# --------------------------------------------------------------------------
# resources: English only, phone densities only
# --------------------------------------------------------------------------

KEEP_VALUES = {"values", "values-night", "values-v31"}


def strip_resources(root):
    res = os.path.join(root, "app/src/main/res")
    dropped = []
    for name in sorted(os.listdir(res)):
        p = os.path.join(res, name)
        if not os.path.isdir(p):
            continue
        if name.startswith("values-") and name not in KEEP_VALUES:
            shutil.rmtree(p)
            dropped.append(name)
        elif name in ("drawable-ldpi", "drawable-mdpi", "drawable-tvdpi", "mipmap-ldpi",
                      "mipmap-mdpi", "mipmap-tvdpi"):
            shutil.rmtree(p)
            dropped.append(name)
    if dropped:
        log("res", "deleted: " + ", ".join(dropped))

    compose = os.path.join(root, "sharedUi/src/commonMain/composeResources")
    if os.path.isdir(compose):
        dropped = []
        for name in sorted(os.listdir(compose)):
            p = os.path.join(compose, name)
            if os.path.isdir(p) and name.startswith("values-"):
                shutil.rmtree(p)
                dropped.append(name)
        if dropped:
            log("res", "composeResources: deleted " + ", ".join(dropped))


# --------------------------------------------------------------------------
# the workflow
# --------------------------------------------------------------------------

WORKFLOW = '''name: Build BitChord APK

# A bitchord-v* tag starts a build. A scheduled run looks for a new upstream
# release first and only builds when there is one. Ordinary commits never start
# anything.
on:
  push:
    tags:
      - "bitchord-v*"
  schedule:
    - cron: "0 5 * * *"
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
            echo "tag=bitchord-${{ inputs.upstream_ref }}" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          # Newest upstream release that is an app version (skips tags like models-v1).
          TAG=$(gh api repos/TeamBitChord/BitChord/releases --jq \\
            '[.[] | select(.tag_name | test("^v?[0-9]"))][0].tag_name')
          if [ -z "$TAG" ]; then echo "no upstream release found"; exit 1; fi
          VER="${TAG#v}"
          REL="bitchord-v$VER"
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
    timeout-minutes: 150

    steps:
      - name: Check out the recipe
        uses: actions/checkout@v4

      - name: JDK 21
        uses: actions/setup-java@v4
        with:
          java-version: '21'
          distribution: temurin

      - name: Install SDK, NDK and CMake
        # BitChord compiles C++ through externalNativeBuild, so the NDK is required.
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
          key: bitchord-gradle-${{ hashFiles('tools/bitchordlite/bitchordlite.py') }}
          restore-keys: bitchord-gradle-

      - name: Fetch upstream, strip it, check it
        run: |
          python3 tools/bitchordlite/bitchordlite.py all --dest "$UPSTREAM_DIR" --ref "${{ needs.check.outputs.ref }}"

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
          ./gradlew :app:assembleRelease --no-daemon --stacktrace

      - name: Show what came out
        if: always()
        run: |
          find "$UPSTREAM_DIR/app/build/outputs" -name "*.apk" -exec ls -lh {} \\; || true

      - name: Upload the APK
        if: success()
        uses: actions/upload-artifact@v4
        with:
          name: bitchord-cleaned-arm64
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
          OUT="bitchord-cleaned-${TAG}-arm64.apk"
          cp "$APK" "$OUT"
          gh release view "$TAG" > /dev/null 2>&1 || \\
            gh release create "$TAG" --title "BitChord Cleaned ${TAG}" \\
              --notes "Built from upstream ${{ needs.check.outputs.ref }}."
          gh release upload "$TAG" "$OUT" --clobber
          gh release edit "$TAG" --draft=false > /dev/null 2>&1 || true

      - name: Upload the strip report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: bitchord-strip-report
          path: ${{ env.UPSTREAM_DIR }}/BITCHORDLITE_REPORT.md
          if-no-files-found: ignore
          retention-days: 14
'''


def install_workflow(root):
    p = os.path.join(root, ".github/workflows/build-bitchord.yml")
    write(p, WORKFLOW)
    log("ci", "build-bitchord.yml installed: bitchord-v* tags, manual runs and a daily check")


def write_report(root, sha, started):
    lines = [
        "# bitchordlite report",
        "",
        f"- upstream: {UPSTREAM}",
        f"- commit: {sha or 'unknown'}",
        f"- package: {APP_ID}",
        f"- run: {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(started))} UTC",
        f"- rules applied: {len(CHANGES)}",
        "",
    ]
    for rule, detail in CHANGES:
        lines.append(f"- **{rule}**: {detail}")
    lines.append("")
    write(os.path.join(root, "BITCHORDLITE_REPORT.md"), "\n".join(lines))


# --------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------

def built_module(root, dirpath):
    """Whether [dirpath] is part of a module this build compiles.

    The TV and Wear OS modules are no longer included, so what they still
    contain is not built and is not checked.
    """
    rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
    return not (rel == "tv" or rel.startswith("tv/") or rel == "wearos"
                or rel.startswith("wearos/"))


def verify(root):
    """Check the stripped tree is the build this pipeline promises.

    Returns the number of checks that passed; raises RuleError on the first
    one that does not.
    """
    checks = []

    def ok(name):
        checks.append(name)

    def fail(name, detail):
        raise RuleError(f"verify failed ({name}): {detail}")

    # ── the build it is ─────────────────────────────────────────────────
    gradle = read(os.path.join(root, "app/build.gradle.kts"))
    if f'applicationId = "{APP_ID}"' not in gradle:
        fail("package", f"applicationId is not {APP_ID}")
    ok("package id is " + APP_ID)

    if "productFlavors {" in gradle or "flavorDimensions" in gradle:
        fail("variants", "the flavour dimension is still in app/build.gradle.kts")
    ok("one variant: no flavour dimension")

    if "splits" in gradle:
        fail("abis", "the abi splits block is still in app/build.gradle.kts")
    if 'abiFilters += listOf("arm64-v8a")' not in gradle:
        fail("abis", "no arm64-v8a abiFilter")
    ok("arm64-v8a only")

    if 'signingConfig = signingConfigs.getByName("debug")' not in gradle:
        fail("signing", "the release build is not debug-signed")
    ok("release signed with the debug key")

    settings = read(os.path.join(root, "settings.gradle.kts"))
    for mod in (":tv", ":wearos"):
        if f'include("{mod}")' in settings:
            fail("modules", f"{mod} is still included")
    ok("phone module only")

    # ── English only ────────────────────────────────────────────────────
    if "localeFilters" not in gradle:
        fail("locales", "no locale filter in app/build.gradle.kts")
    ok("locale filter: en only in resources.arsc")

    res = os.path.join(root, "app/src/main/res")
    extra = [n for n in os.listdir(res)
             if n.startswith("values-") and n not in KEEP_VALUES]
    if extra:
        fail("locales", f"non-English resource dirs remain: {', '.join(extra)}")
    ok("no non-English res/values-* directories")

    compose = os.path.join(root, "sharedUi/src/commonMain/composeResources")
    if os.path.isdir(compose):
        left = [n for n in os.listdir(compose) if n.startswith("values-")]
        if left:
            fail("locales", f"composeResources language dirs remain: {', '.join(left)}")
    ok("no composeResources values-* language directories")

    for name in ("drawable-ldpi", "drawable-mdpi", "drawable-tvdpi"):
        if os.path.isdir(os.path.join(res, name)):
            fail("densities", f"{name} is still there")
    ok("no low-density buckets")

    # ── no ONNX Runtime ─────────────────────────────────────────────────
    libs = os.path.join(root, "app/libs")
    if os.path.isdir(libs) and any("onnx" in n.lower() for n in os.listdir(libs)):
        fail("onnx", "an onnxruntime AAR is still in app/libs")
    for mod in ("app", "shared", "tv"):
        f = os.path.join(root, mod, "build.gradle.kts")
        if os.path.exists(f) and re.search(
                r'(implementation|compileOnly|api)\([^\n]*onnxruntime', read(f)):
            fail("onnx", f"onnxruntime is still a dependency of :{mod}")
    ok("no onnxruntime dependency and no AAR")

    for dirpath, _, files in os.walk(root):
        if "/build/" in dirpath or "/.git/" in dirpath or not built_module(root, dirpath):
            continue
        for name in files:
            if name.endswith(".kt"):
                text = read(os.path.join(dirpath, name))
                if "ai.onnxruntime" in text:
                    fail("onnx", f"{name} still imports ai.onnxruntime")
    ok("no Kotlin file imports ai.onnxruntime")

    # ── no Google Play Services ─────────────────────────────────────────
    for mod in ("app", "shared"):
        f = os.path.join(root, mod, "build.gradle.kts")
        if os.path.exists(f) and "com.google.android.gms" in read(f):
            fail("gms", f"play-services is still a dependency of :{mod}")
    ok("no play-services dependency")

    for dirpath, _, files in os.walk(root):
        if "/build/" in dirpath or "/.git/" in dirpath or not built_module(root, dirpath):
            continue
        for name in files:
            if name.endswith(".kt"):
                text = read(os.path.join(dirpath, name))
                for line in text.splitlines():
                    if line.strip().startswith("import com.google.android.gms"):
                        fail("gms", f"{name} still imports {line.strip()}")
    ok("no Kotlin file imports com.google.android.gms")

    manifest = read(os.path.join(root, "app/src/main/AndroidManifest.xml"))
    for needle in ("cast.framework.OPTIONS_PROVIDER_CLASS_NAME", "WearCommandService"):
        if needle in manifest:
            fail("gms", f"the manifest still declares {needle}")
    ok("manifest: no Cast options provider, no watch command service")

    for rel in (f"{SRC}/playback/cast/CastOptionsProvider.kt",
                f"{SRC}/wear/WatchInstaller.kt",
                f"{SRC}/ui/components/CastDialog.kt",
                f"{SRC}/ui/screens/WearOsSettings.kt"):
        if os.path.exists(os.path.join(root, rel)):
            fail("gms", f"{rel} is still there")
    ok("the Cast options provider, the watch installer, the Cast dialog and the Wear OS "
       "page are gone")

    # ── music recognition: BitChord has none to remove ──────────────────
    for dirpath, dirs, files in os.walk(root):
        if "/build/" in dirpath or "/.git/" in dirpath:
            continue
        for name in dirs + files:
            if "Recognition" in name or "recognition" in name:
                fail("recognition", f"a recognition file is in the tree: {name}")
    ok("no music recognition: no recognizer, screen, tile or launcher shortcut")

    # ── the features whose UI and network work is gone ──────────────────
    navigator = read(os.path.join(root, "app/src/main/java/com/music/bitchord/ui/navigation/AppNavigator.kt"))
    for route in ("ListenTogether", "WearOs"):
        if f"data object {route} : AppRoute" in navigator:
            fail("ui", f"AppRoute.{route} is still a route")
    ok("Listen Together and Wear OS routes removed")

    settings_sheet = read(os.path.join(root, SRC, "ui/screens/SettingsSheet.kt"))
    for needle in ("onListenTogether", "onWearOs", "WearOsSettingsRow", "show_best_part",
                   "showBestPart"):
        if needle in settings_sheet:
            fail("ui", f"SettingsSheet.kt still mentions {needle}")
    ok("settings: no Listen Together row, no Wear OS row, no Best Part switch")

    for rel in (f"{SRC}/ui/screens/ListenTogetherScreen.kt",
                f"{SRC}/ui/screens/ListenTogetherSheets.kt",
                f"{SRC}/ui/screens/PartyServerEditor.kt"):
        if os.path.exists(os.path.join(root, rel)):
            fail("ui", f"{rel} is still there")
    ok("Listen Together page, its sheets and the party server editor deleted")

    app_settings = read(os.path.join(root, SRC, "data/settings/AppSettings.kt"))
    if "val animatedCanvas = MutableStateFlow(true)" in app_settings:
        fail("canvas", "animatedCanvas still defaults to on")
    if "animatedCanvas.value = prefs.getBoolean(KEY_ANIMATED_CANVAS, true)" in app_settings:
        fail("canvas", "animatedCanvas still loads its stored value")
    ok("animated canvas forced off")

    if "val showBestPart = MutableStateFlow(true)" in app_settings:
        pass  # the flow may still start on; what matters is what is loaded and set
    if "showBestPart.value = prefs.getBoolean(KEY_BEST_PART, true)" in app_settings:
        fail("bestpart", "showBestPart still loads its stored value")
    ok("Best Part forced off")

    host = read(os.path.join(root, SRC, "ui/player/AndroidPlayerHost.kt"))
    if "override val musicVideoSupported: Boolean get() = true" in host:
        fail("video", "the player host still reports music video support")
    ok("the player host reports no music video support")

    video = read(os.path.join(root, SRC, "ui/player/MusicVideoPlayer.kt"))
    if "    private fun wanted(): Song? { return null }" not in video:
        fail("video", "MusicVideoEngine.wanted() is not inert")
    ok("the music video engine wants no picture")

    launch = read(os.path.join(root, "app/src/main/java/com/music/bitchord/BitChordApplication.kt"))
    for needle in ("CanvasCache.init(this)", "AutomixModels.install(this)",
                   "KaraokeDevice.install(this)", "backgroundInit.join()"):
        if needle in launch:
            fail("launch", f"BitChordApplication still runs {needle}")
    ok("no launch work: no canvas cache, no model downloads, no join")

    analyzer = read(os.path.join(root, SRC, "playback/smart/TrackAnalyzer.kt"))
    if "AutomixModels.install(" in analyzer:
        fail("launch", "TrackAnalyzer still calls AutomixModels.install(context) with the "
                       "service as context - it throws before onCreate")
    ok("the analyzer does not install the models with an unattached service as context")

    # ── the workflow ────────────────────────────────────────────────────
    wf = os.path.join(root, ".github/workflows/build-bitchord.yml")
    if not os.path.exists(wf):
        fail("ci", "build-bitchord.yml is missing")
    text = read(wf)
    if '"bitchord-v*"' not in text:
        fail("ci", "the workflow is not triggered by bitchord-v* tags")
    ok("build-bitchord.yml triggers on bitchord-v* tags")

    # ── no secrets in the tree ──────────────────────────────────────────
    for rel in ("tools/bitchordlite/bitchordlite.py",):
        if os.path.exists(os.path.join(root, rel)):
            fail("secrets", f"{rel} should not be inside the stripped tree")

    print(f"  verify: {len(checks)} checks passed")
    return len(checks)


# --------------------------------------------------------------------------
# driver
# --------------------------------------------------------------------------

def fetch(dest, ref):
    if os.path.exists(dest):
        shutil.rmtree(dest)
    print(f"clone {UPSTREAM} ...")
    subprocess.run(["git", "clone", "--quiet", UPSTREAM, dest], check=True)
    if ref:
        subprocess.run(["git", "-C", dest, "checkout", "--quiet", ref], check=True)
    sha = subprocess.run(["git", "-C", dest, "rev-parse", "HEAD"],
                         capture_output=True, text=True, check=True).stdout.strip()
    print(f"  at {sha}")
    return sha


def strip(root):
    strip_settings(root)
    filter_locales(root)
    strip_app_gradle(root)
    strip_gms(root)
    strip_onnx_runtime(root)
    neutralise_launch_work(root)
    strip_play_lag(root)
    strip_ui_entry_points(root)
    strip_resources(root)
    install_workflow(root)
    log("recognition", "nothing to remove: BitChord ships no music recognizer")
    log("aifilter", "nothing to remove: BitChord ships no AI blocklist")


def main():
    ap = argparse.ArgumentParser(description="bitchordlite strip pipeline")
    ap.add_argument("command", choices=["all", "strip", "verify", "fetch"])
    ap.add_argument("--dest", default="bitchord-work")
    ap.add_argument("--ref", default="")
    args = ap.parse_args()

    started = time.time()
    global UPSTREAM_SHA

    if args.command == "fetch":
        UPSTREAM_SHA = fetch(args.dest, args.ref)
        return

    if args.command in ("all",):
        UPSTREAM_SHA = fetch(args.dest, args.ref)

    if args.command in ("all", "strip"):
        print("strip:")
        strip(args.dest)
        write_report(args.dest, UPSTREAM_SHA, started)

    if args.command in ("all", "verify"):
        print("verify:")
        verify(args.dest)


if __name__ == "__main__":
    try:
        main()
    except RuleError as e:
        print(f"RuleError: {e}", file=sys.stderr)
        sys.exit(1)
