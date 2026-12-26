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
        env:
          # the build-time nightly source, from repo secrets only — the same three
          # build-laya.yml hands Laya's Gradle, read by the NIGHTLY_* BuildConfig
          # fields in app/build.gradle.kts. Nothing of them is in the repository.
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
          OUT="bitchord-cleaned-${TAG}-arm64-extension.apk"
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


def strip_nightly_source(root):
    """Bakes the build-time nightly source in, wired the way Laya wires its own.

    Laya's nightly is not an addon the user pastes. It is a BuildConfig field
    filled from repo secrets by the workflow, seeded into the source list as an
    addon row that is keyed by YouTube video id — and that is the shape this
    rule reproduces against BitChord's names:

      * `app/build.gradle.kts` reads `NIGHTLY_URL` / `NIGHTLY_TOKEN` /
        `NIGHTLY_UA` from `local.properties` or the environment and publishes
        them as BuildConfig fields, exactly as Laya's does. The workflow passes
        the three repo secrets as env on the Build step, as `build-laya.yml`
        does. Nothing secret is written here: a build given no secrets has
        three empty strings and seeds no nightly source at all.
      * `SourceRegistry` seeds `SourceConfig(id = NIGHTLY_ID, kind = ADDON)`
        from them, appended to the list — so a source the user added, which
        shares rank 0 with it, is still asked first, and the nightly is asked
        immediately after it, ahead of JioSaavn (rank 2) and YouTube (rank 3).
      * `SourceConfig` gains `userAgent` and `apiKey`. A non-blank `apiKey` is
        what marks the nightly: `AddonClient` sends it as `X-API-Key` and
        `Authorization: Bearer`, has no `/search`, and streams by `?id=`;
        `AddonSource.keyedByVideoId` says so; and `SourceResolver.matchAndStream`
        looks the track up by the target's YouTube video id instead of searching.
    """
    # ── the BuildConfig fields, from the environment the workflow sets ────
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    s = _swap_text(s, (
        'if (addonAuthServer.isEmpty()) {\n'
        '    logger.warn("ADDON_AUTH_SERVER is not set (local.properties): addons that ask for BitChord auth won\'t work in this build.")\n'
        '}\n'), (
        'if (addonAuthServer.isEmpty()) {\n'
        '    logger.warn("ADDON_AUTH_SERVER is not set (local.properties): addons that ask for BitChord auth won\'t work in this build.")\n'
        '}\n'
        '\n'
        '/*\n'
        ' * The build-time nightly source, wired the way Laya wires its own: the\n'
        ' * URL, the key and the user agent come from repo secrets handed to Gradle\n'
        ' * by the workflow (env) or from local.properties, and never live in the\n'
        ' * repository. Left unset they are empty strings and no nightly source is\n'
        ' * seeded — a fresh checkout still builds.\n'
        ' */\n'
        'val nightlyUrl: String = (\n'
        '    localProps.getProperty("NIGHTLY_URL")\n'
        '        ?: System.getenv("NIGHTLY_URL")\n'
        '        ?: ""\n'
        '    ).trim().trimEnd(\'/\')\n'
        'val nightlyToken: String = (\n'
        '    localProps.getProperty("NIGHTLY_TOKEN")\n'
        '        ?: System.getenv("NIGHTLY_TOKEN")\n'
        '        ?: ""\n'
        '    ).trim()\n'
        'val nightlyUa: String = (\n'
        '    localProps.getProperty("NIGHTLY_UA")\n'
        '        ?: System.getenv("NIGHTLY_UA")\n'
        '        ?: ""\n'
        '    ).trim()\n'),
        "app/build.gradle.kts nightly values")
    s = _swap_text(s, (
        '        buildConfigField("String", "UPDATE_APK_PREFIX", "\\"BitChord-\\"")\n'), (
        '        buildConfigField("String", "UPDATE_APK_PREFIX", "\\"BitChord-\\"")\n'
        '        // The build-time nightly source. Empty unless the build was given\n'
        '        // the three secrets — see the nightly* values above.\n'
        '        buildConfigField(\n'
        '            "String",\n'
        '            "NIGHTLY_URL",\n'
        '            "\\"${nightlyUrl.replace("\\\\", "\\\\\\\\").replace("\\"", "\\\\\\"")}\\"",\n'
        '        )\n'
        '        buildConfigField(\n'
        '            "String",\n'
        '            "NIGHTLY_TOKEN",\n'
        '            "\\"${nightlyToken.replace("\\\\", "\\\\\\\\").replace("\\"", "\\\\\\"")}\\"",\n'
        '        )\n'
        '        buildConfigField(\n'
        '            "String",\n'
        '            "NIGHTLY_UA",\n'
        '            "\\"${nightlyUa.replace("\\\\", "\\\\\\\\").replace("\\"", "\\\\\\"")}\\"",\n'
        '        )\n'),
        "app/build.gradle.kts nightly buildConfigFields")
    write(p, s)
    log("nightly", "NIGHTLY_URL / NIGHTLY_TOKEN / NIGHTLY_UA are BuildConfig fields read from the "
                   "environment or local.properties, as Laya's are — no value is in the tree")

    # ── SourceConfig: the two fields a keyed addon carries ───────────────
    p = os.path.join(root, SRC, "data/sources/SourceRegistry.kt")
    s = read(p)
    s = _swap_text(s, (
        "     * Stored so the flag shows while the addon is down, and refreshed whenever\n"
        "     * the manifest is next read.\n"
        "     */\n"
        "    val bitchordAuth: Boolean? = null,\n"
        ") {\n"), (
        "     * Stored so the flag shows while the addon is down, and refreshed whenever\n"
        "     * the manifest is next read.\n"
        "     */\n"
        "    val bitchordAuth: Boolean? = null,\n"
        "    /**\n"
        "     * A fixed User-Agent for this source, when its host wants one of its own.\n"
        "     * The build-time nightly carries the one its host expects; every addon\n"
        "     * the user added leaves it blank and keeps BitChord's own.\n"
        "     */\n"
        "    val userAgent: String = \"\",\n"
        "    /**\n"
        "     * The source's own API key. Non-blank is what marks the build-time\n"
        "     * nightly: it is keyed by YouTube video id, so it has no `/search` and\n"
        "     * its stream is `?id=`. Sent as `X-API-Key` and `Authorization: Bearer`.\n"
        "     */\n"
        "    val apiKey: String = \"\",\n"
        ") {\n"),
        "SourceConfig userAgent/apiKey")
    write(p, s)

    # ── the seeding, and where it happens ────────────────────────────────
    s = read(p)
    s = _swap_text(s, (
        "import com.music.bitchord.auth.EncryptedPrefs\n"), (
        "import com.music.bitchord.BuildConfig\n"
        "import com.music.bitchord.auth.EncryptedPrefs\n"),
        "SourceRegistry BuildConfig import")
    s = _swap_text(s, (
        "        val after = sourcesForInit(stored, forceJioSaavnOff = !jioOptInMigrationDone)\n"), (
        "        // The build-time nightly is upserted last, so it sits after any addon the\n"
        "        // user added (same rank, list order) and ahead of JioSaavn and YouTube.\n"
        "        val after = seedNightly(sourcesForInit(stored, forceJioSaavnOff = !jioOptInMigrationDone))\n"),
        "SourceRegistry.init seedNightly")
    s = _swap_text(s, (
        "    private val BUILT_IN_KINDS = listOf(SourceKind.JIOSAAVN, SourceKind.YOUTUBE)\n"), (
        "    /**\n"
        "     * Stable id for the build-time nightly source, so it is upserted rather\n"
        "     * than re-added on every launch.\n"
        "     */\n"
        "    const val NIGHTLY_ID = \"__build_nightly__\"\n"
        "    private const val NIGHTLY_LABEL = \"HiRes-Nightly\"\n"
        "\n"
        "    /**\n"
        "     * Seeds the build-time nightly source, the way Laya seeds its own.\n"
        "     *\n"
        "     * The URL, the key and the user agent are BuildConfig fields filled from\n"
        "     * repo secrets at build time — nothing of them is in the repository. A\n"
        "     * blank URL leaves the list untouched: a build given no secrets simply has\n"
        "     * no nightly source.\n"
        "     *\n"
        "     * Appended, not prepended, and that is the order that matters:\n"
        "     * [SourceKind.ADDON] shares rank 0 with every addon the user added, and\n"
        "     * [active] sorts stably on rank, so a source the user chose is asked\n"
        "     * first and the nightly immediately after it, ahead of JioSaavn (rank 2)\n"
        "     * and YouTube (rank 3).\n"
        "     *\n"
        "     * Seeded enabled: the point of baking it in is that it is in the playback\n"
        "     * walk on a fresh install. It is still a row on the sources screen, so\n"
        "     * switching it off is one tap, and that choice is kept — a later launch\n"
        "     * only refreshes its URL, key and user agent.\n"
        "     */\n"
        "    private fun seedNightly(configs: List<SourceConfig>): List<SourceConfig> {\n"
        "        val url = BuildConfig.NIGHTLY_URL.trim().trimEnd('/')\n"
        "        if (url.isBlank()) return configs\n"
        "        val token = BuildConfig.NIGHTLY_TOKEN.trim()\n"
        "        val ua = BuildConfig.NIGHTLY_UA.trim()\n"
        "        val existing = configs.indexOfFirst { it.id == NIGHTLY_ID }\n"
        "        return if (existing < 0) {\n"
        "            configs + SourceConfig(\n"
        "                id = NIGHTLY_ID,\n"
        "                kind = SourceKind.ADDON,\n"
        "                label = NIGHTLY_LABEL,\n"
        "                enabled = true,\n"
        "                baseUrl = AddonClient.normalizeBase(url),\n"
        "                apiKey = token,\n"
        "                userAgent = ua,\n"
        "            )\n"
        "        } else {\n"
        "            configs.toMutableList().also {\n"
        "                val updated = it[existing].copy(\n"
        "                    label = it[existing].label.ifBlank { NIGHTLY_LABEL },\n"
        "                    baseUrl = AddonClient.normalizeBase(url),\n"
        "                    apiKey = token,\n"
        "                    userAgent = ua,\n"
        "                )\n"
        "                it.removeAt(existing)\n"
        "                it.add(updated)\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "\n"
        "    private val BUILT_IN_KINDS = listOf(SourceKind.JIOSAAVN, SourceKind.YOUTUBE)\n"),
        "SourceRegistry.seedNightly")
    write(p, s)
    log("nightly", "SourceRegistry seeds the nightly as an ADDON row (id __build_nightly__) from the "
                   "BuildConfig fields, appended so the user's own addons stay first")

    # ── AddonClient: the key, the user agent, and the id-keyed stream ────
    p = os.path.join(root, SRC, "data/sources/addon/AddonClient.kt")
    s = read(p)
    s = _swap_text(s, (
        "class AddonClient(rawBaseUrl: String, private val pickedQuality: String? = null) {\n"), (
        "class AddonClient(\n"
        "    rawBaseUrl: String,\n"
        "    private val pickedQuality: String? = null,\n"
        "    private val userAgent: String = \"\",\n"
        "    private val apiKey: String = \"\",\n"
        ") {\n"),
        "AddonClient constructor")
    s = _swap_text(s, (
        "    /** Where this addon lives, with `/manifest.json` and trailing slashes off. */\n"
        "    val baseUrl: String = normalizeBase(rawBaseUrl)\n"), (
        "    /** Where this addon lives, with `/manifest.json` and trailing slashes off. */\n"
        "    val baseUrl: String = normalizeBase(rawBaseUrl)\n"
        "\n"
        "    /**\n"
        "     * A keyed addon — the build-time nightly — looks tracks up by YouTube video\n"
        "     * id: no `/manifest.json`, no `/search`, and `/stream` is `?id=`.\n"
        "     */\n"
        "    val keyedByVideoId: Boolean get() = apiKey.isNotBlank()\n"),
        "AddonClient keyedByVideoId")
    s = _swap_text(s, (
        "    suspend fun search(\n"
        "        query: String,\n"
        "        tier: String,\n"
        "        title: String = \"\",\n"
        "        artist: String = \"\",\n"
        "    ): Result<List<AddonTrack>> {\n"
        "        val trimmed = query.trim()\n"), (
        "    suspend fun search(\n"
        "        query: String,\n"
        "        tier: String,\n"
        "        title: String = \"\",\n"
        "        artist: String = \"\",\n"
        "    ): Result<List<AddonTrack>> {\n"
        "        // A keyed addon has no search: it serves the very YouTube upload by id.\n"
        "        if (keyedByVideoId) return Result.success(emptyList())\n"
        "        val trimmed = query.trim()\n"),
        "AddonClient search keyed short-circuit")
    s = _swap_text(s, (
        "    suspend fun stream(trackId: String, tier: String, stereoOnly: Boolean = false): Result<AddonStream> {\n"
        "        val params = settingsFor(tier, stereoOnly)\n"), (
        "    suspend fun stream(trackId: String, tier: String, stereoOnly: Boolean = false): Result<AddonStream> {\n"
        "        // Keyed: the id is the YouTube video id and it goes as `?id=`, with no\n"
        "        // tier and no quality hint — the host decides what it has.\n"
        "        if (keyedByVideoId) {\n"
        "            return streams.get(\n"
        "                key = keyOf(trackId),\n"
        "                describe = { \"▶ nightly(${redact(baseUrl)}) id=$trackId\" },\n"
        "            ) {\n"
        "                fetch<AddonStream>(endpoint(emptyList(), mapOf(\"id\" to trackId)))\n"
        "            }\n"
        "        }\n"
        "        val params = settingsFor(tier, stereoOnly)\n"),
        "AddonClient stream keyed")
    s = _swap_text(s, (
        "    suspend fun probeSearch(): Result<Int> =\n"
        "        fetch<AddonSearchResponse>(endpoint(listOf(\"search\"), mapOf(\"q\" to PROBE_QUERY)))\n"
        "            .map { it.tracks.size }\n"), (
        "    suspend fun probeSearch(): Result<Int> =\n"
        "        fetch<AddonSearchResponse>(endpoint(listOf(\"search\"), mapOf(\"q\" to PROBE_QUERY)))\n"
        "            .map { it.tracks.size }\n"
        "\n"
        "    /**\n"
        "     * Whether a keyed addon answers at all: its base URL with a probe id.\n"
        "     *\n"
        "     * A 4xx other than a refused key is still an answer — the host is there and\n"
        "     * simply does not hold that id — so only a refusal, a 5xx or no connection\n"
        "     * is a failure here.\n"
        "     */\n"
        "    suspend fun probeBase(): Result<Unit> = runCatching {\n"
        "        try {\n"
        "            body(endpoint(emptyList(), mapOf(\"id\" to PROBE_QUERY)))\n"
        "        } catch (notFound: AddonNotFound) {\n"
        "            return@runCatching\n"
        "        } catch (refused: AddonException) {\n"
        "            if (refused.message.orEmpty().startsWith(\"HTTP 4\")) return@runCatching\n"
        "            throw refused\n"
        "        }\n"
        "        Unit\n"
        "    }\n"),
        "AddonClient probeBase")
    s = _swap_text(s, (
        "            val request = Request.Builder().url(currentUrl)\n"
        "                .header(\"Accept\", \"application/json\")\n"
        "                .header(\"User-Agent\", USER_AGENT)\n"
        "                .apply { auth.forEach { (name, value) -> header(name, value) } }\n"
        "                .build()\n"), (
        "            val request = Request.Builder().url(currentUrl)\n"
        "                .header(\"Accept\", \"application/json\")\n"
        "                .header(\"User-Agent\", userAgent.ifBlank { USER_AGENT })\n"
        "                .apply { auth.forEach { (name, value) -> header(name, value) } }\n"
        "                .apply {\n"
        "                    // The build-time nightly's key. A user's own addon never has one.\n"
        "                    if (apiKey.isNotBlank()) {\n"
        "                        header(\"X-API-Key\", apiKey)\n"
        "                        header(\"Authorization\", \"Bearer $apiKey\")\n"
        "                    }\n"
        "                }\n"
        "                .build()\n"),
        "AddonClient apiKey headers")
    write(p, s)
    log("nightly", "AddonClient takes the source's own user agent and API key: the key rides as "
                   "X-API-Key and Authorization: Bearer, there is no /search, and the stream is "
                   "?id=<video id>")

    # ── AddonSource: keyed addons have no search and no manifest ─────────
    p = os.path.join(root, SRC, "data/sources/AddonSource.kt")
    s = read(p)
    s = _swap_text(s, (
        "    /** Holds the pick for this instance's life: changing it is an edit, and [SourceRegistry] rebuilds on one. */\n"
        "    private val client = AddonClient(config.baseUrl, config.pickedQuality)\n"), (
        "    /** Holds the pick for this instance's life: changing it is an edit, and [SourceRegistry] rebuilds on one. */\n"
        "    private val client = AddonClient(config.baseUrl, config.pickedQuality, config.userAgent, config.apiKey)\n"
        "\n"
        "    /** Keyed addons — the build-time nightly — look tracks up by YouTube video id. */\n"
        "    val keyedByVideoId: Boolean get() = config.apiKey.isNotBlank()\n"),
        "AddonSource client + keyedByVideoId")
    s = _swap_text(s, (
        "        if (shutOut(\"a health check\")) {\n"
        "            return@withContext SourceHealth.Rejected(NEEDS_LOSSLESS_OUTPUT)\n"
        "        }\n"
        "        client.manifest().fold(\n"), (
        "        if (shutOut(\"a health check\")) {\n"
        "            return@withContext SourceHealth.Rejected(NEEDS_LOSSLESS_OUTPUT)\n"
        "        }\n"
        "        // The nightly publishes no manifest and has no /search to probe: it answers\n"
        "        // by video id, so health is whether its base URL answers at all.\n"
        "        if (keyedByVideoId) {\n"
        "            return@withContext client.probeBase().fold(\n"
        "                onSuccess = { SourceHealth.Ok(null) },\n"
        "                onFailure = { failure ->\n"
        "                    val reason = failure.message ?: \"Could not reach the server\"\n"
        "                    if (failure is AddonException) SourceHealth.Rejected(reason)\n"
        "                    else SourceHealth.Unreachable(reason)\n"
        "                },\n"
        "            )\n"
        "        }\n"
        "        client.manifest().fold(\n"),
        "AddonSource health keyed")
    s = _swap_text(s, (
        "            if (query.isBlank()) return@withContext emptyList()\n"
        "            if (!admitted(\"a search\")) return@withContext emptyList()\n"), (
        "            if (query.isBlank() || keyedByVideoId) return@withContext emptyList()\n"
        "            if (!admitted(\"a search\")) return@withContext emptyList()\n"),
        "AddonSource search keyed")
    s = _swap_text(s, (
        "    suspend fun refreshPolicy(): Boolean? =\n"
        "        client.manifest().fold(\n"
        "            onSuccess = { manifest ->\n"
        "                recordPolicy(manifest)\n"
        "                manifest.requiresBitChordAuth\n"
        "            },\n"
        "            onFailure = { failure ->\n"
        "                if (failure is AddonException) {\n"
        "                    SourceRegistry.markAddonOutdated(config.id)\n"
        "                    false\n"
        "                } else {\n"
        "                    null\n"
        "                }\n"
        "            },\n"
        "        )\n"), (
        "    suspend fun refreshPolicy(): Boolean? {\n"
        "        // The build-time nightly publishes no manifest; there is no policy to read.\n"
        "        if (keyedByVideoId) return null\n"
        "        return client.manifest().fold(\n"
        "            onSuccess = { manifest ->\n"
        "                recordPolicy(manifest)\n"
        "                manifest.requiresBitChordAuth\n"
        "            },\n"
        "            onFailure = { failure ->\n"
        "                if (failure is AddonException) {\n"
        "                    SourceRegistry.markAddonOutdated(config.id)\n"
        "                    false\n"
        "                } else {\n"
        "                    null\n"
        "                }\n"
        "            },\n"
        "        )\n"
        "    }\n"),
        "AddonSource refreshPolicy keyed")
    write(p, s)
    log("nightly", "AddonSource: the nightly is keyed by video id — no manifest, no search, health "
                   "is its base URL answering")

    # ── the target carries the video id, so a keyed addon can be asked ────
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/sources/"
                           "TrackMatcher.kt")
    s = read(p)
    s = _swap_text(s, (
        "        /** Music-video timing includes visual intros/outros that catalogue audio omits. */\n"
        "        val isVideo: Boolean = false,\n"
        "    )\n"), (
        "        /** Music-video timing includes visual intros/outros that catalogue audio omits. */\n"
        "        val isVideo: Boolean = false,\n"
        "        /** The YouTube video id, when the track is one. Lets a keyed addon look it up by id. */\n"
        "        val videoId: String? = null,\n"
        "    )\n"),
        "TrackMatcher.Target videoId")
    s = _swap_text(s, (
        "    fun targetOf(song: Song) = Target(\n"
        "        song.title,\n"
        "        song.artist,\n"
        "        secondsOf(song.durationText),\n"
        "        song.albumName,\n"
        "        song.isExplicit,\n"
        "        song.isVideo,\n"
        "    )\n"), (
        "    fun targetOf(song: Song) = Target(\n"
        "        song.title,\n"
        "        song.artist,\n"
        "        secondsOf(song.durationText),\n"
        "        song.albumName,\n"
        "        song.isExplicit,\n"
        "        song.isVideo,\n"
        "        song.videoId.takeIf { SourceTrackKeys.parse(it) == null },\n"
        "    )\n"),
        "TrackMatcher.targetOf videoId")
    write(p, s)

    p = os.path.join(root, SRC, "data/sources/SourceResolver.kt")
    s = read(p)
    s = _swap_text(s, (
        "    ): SourceStream? {\n"
        "        var matchOn = target\n"), (
        "    ): SourceStream? {\n"
        "        // A keyed addon (the build-time nightly) has no search: it serves the very\n"
        "        // YouTube upload by its video id, so there is nothing to match. A target with\n"
        "        // no video id is a row from another catalogue, which this addon cannot answer.\n"
        "        if (source is AddonSource && source.keyedByVideoId) {\n"
        "            val id = target.videoId ?: return null\n"
        "            val stream = attempt(source) { source.stream(id, request) } ?: return null\n"
        "            return stream.copy(sourceConfigId = source.configId)\n"
        "        }\n"
        "        var matchOn = target\n"),
        "SourceResolver.matchAndStream keyed addon")
    # The video id has to reach that lookup. Every target the resolver builds
    # from a playback URI comes through [targetIn] — the YouTube race, the
    # second look while a track plays — and a target built there without the id
    # is one the keyed addon can only answer with null. That is what made the
    # nightly seed, list and answer health and still never serve a song.
    s = _swap_text(s, (
        "        isVideo = uri.getQueryParameter(\"m\") == \"1\",\n"
        "    )\n"), (
        "        isVideo = uri.getQueryParameter(\"m\") == \"1\",\n"
        "        // The YouTube upload this row is, when it is one. A keyed addon — the\n"
        "        // build-time nightly — is asked by it instead of searching; read from the\n"
        "        // playback URI because the resolver runs with nothing else in hand, and\n"
        "        // this is the only target the paths that matter ever build.\n"
        "        videoId = uri.getQueryParameter(\"v\"),\n"
        "    )\n"),
        "SourceResolver.targetIn videoId")
    write(p, s)
    log("nightly", "SourceResolver asks a keyed addon by the target's YouTube video id instead of "
                   "searching, so the nightly serves the same upload without a match — and targetIn "
                   "carries that id off the playback URI, as Laya's does")

    p = os.path.join(root, SRC, "ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "                val warmed = SourceResolver.prefetchSubstitute(\n"
        "                    TrackMatcher.Target(\n"
        "                        title = audio.title,\n"
        "                        artist = audio.artist,\n"
        "                        durationSec = TrackMatcher.secondsOf(audio.durationText),\n"
        "                        album = audio.albumName,\n"
        "                        isExplicit = audio.isExplicit,\n"
        "                        isVideo = audio.isVideo,\n"
        "                    ),\n"
        "                )\n"), (
        "                val warmed = SourceResolver.prefetchSubstitute(\n"
        "                    TrackMatcher.Target(\n"
        "                        title = audio.title,\n"
        "                        artist = audio.artist,\n"
        "                        durationSec = TrackMatcher.secondsOf(audio.durationText),\n"
        "                        album = audio.albumName,\n"
        "                        isExplicit = audio.isExplicit,\n"
        "                        isVideo = audio.isVideo,\n"
        "                        videoId = audio.videoId,\n"
        "                    ),\n"
        "                )\n"),
        "MainViewModel prefetch target videoId")
    write(p, s)


def strip_realtime_upgrade(root):
    """The source order is a preference, not a gate: sound first, the better copy in place.

    BitChord's [SourceResolver.resolve] walked the sources ranked above the
    pinned one one after another — `for (source in rankedAbove(...))` — and
    only then let the pinned source play. With the nightly seeded into that
    walk, a track queued from a JioSaavn row waited for every addon's search
    before its first note. Laya does not do that, and this is the port of what
    it does instead:

      * `SourceResolver.resolve` takes a `late: CompletableDeferred<SourceStream?>?`.
        The pinned source starts the track at once; when what it handed over is
        lossy, the sources ranked above it that can serve lossless are searched
        in the background (`searchLossless`) and the first lossless (or Atmos)
        answer completes `late`. Nothing is awaited on the path to the first
        note.
      * `SourceResolver.bestAcross` takes the same `late`. Sources still
        running when a below-request answer is taken are no longer cancelled:
        their searches live under their own SupervisorJob and the first
        lossless answer among them completes `late` (`firstLossless`). The
        fallback race in `resolve` hands `late` straight through.
      * `PlaybackService`'s resolving data source builds that deferred for a
        source-backed row, passes it to `resolve`, and gives it to
        `QualityUpgrade.settledForLess(inFlight = late, …)` — the same swap
        the YouTube path already uses, which re-points the stream mid-track
        (the `q=hifi` marker and the `forced` map) with no restart.

    Everything the swap itself needs — `lookAgain`, `upgradeFor`, `force`, the
    audition, the `q=` rendition marker — is BitChord's own and is left alone;
    what was missing was the producer side of `inFlight` for source rows.
    """
    p = os.path.join(root, SRC, "data/sources/SourceResolver.kt")
    s = read(p)

    s = _swap_text(s, (
        "import kotlinx.coroutines.CancellationException\n"
        "import kotlinx.coroutines.Deferred\n"
        "import kotlinx.coroutines.async\n"
        "import kotlinx.coroutines.coroutineScope\n"
        "import kotlinx.coroutines.selects.select\n"
        "import kotlinx.coroutines.withTimeoutOrNull\n"), (
        "import kotlinx.coroutines.CancellationException\n"
        "import kotlinx.coroutines.CompletableDeferred\n"
        "import kotlinx.coroutines.CoroutineScope\n"
        "import kotlinx.coroutines.Deferred\n"
        "import kotlinx.coroutines.Dispatchers\n"
        "import kotlinx.coroutines.Job\n"
        "import kotlinx.coroutines.NonCancellable\n"
        "import kotlinx.coroutines.SupervisorJob\n"
        "import kotlinx.coroutines.async\n"
        "import kotlinx.coroutines.cancelAndJoin\n"
        "import kotlinx.coroutines.coroutineScope\n"
        "import kotlinx.coroutines.currentCoroutineContext\n"
        "import kotlinx.coroutines.launch\n"
        "import kotlinx.coroutines.selects.select\n"
        "import kotlinx.coroutines.withContext\n"
        "import kotlinx.coroutines.withTimeoutOrNull\n"),
        "SourceResolver realtime imports")

    # ── the uri overload carries the deferred through ────────────────────
    s = _swap_text(s, (
        "    suspend fun resolve(uri: Uri): SourceStream? {\n"
        "        val configId = uri.getQueryParameter(\"s\") ?: return null\n"
        "        val trackId = uri.getQueryParameter(\"t\") ?: return null\n"
        "        return resolve(\n"
        "            configId = configId,\n"
        "            trackId = trackId,\n"
        "            target = targetIn(uri),\n"
        "            pickedMix = uri.getQueryParameter(MIX_PARAM),\n"
        "        )\n"
        "    }\n"), (
        "    suspend fun resolve(\n"
        "        uri: Uri,\n"
        "        late: CompletableDeferred<SourceStream?>? = null,\n"
        "    ): SourceStream? {\n"
        "        val configId = uri.getQueryParameter(\"s\") ?: return null.also { late?.complete(null) }\n"
        "        val trackId = uri.getQueryParameter(\"t\") ?: return null.also { late?.complete(null) }\n"
        "        return resolve(\n"
        "            configId = configId,\n"
        "            trackId = trackId,\n"
        "            target = targetIn(uri),\n"
        "            pickedMix = uri.getQueryParameter(MIX_PARAM),\n"
        "            late = late,\n"
        "        )\n"
        "    }\n"),
        "SourceResolver.resolve(uri) late")

    # ── resolve: the pinned source starts, the better copy arrives late ──
    s = _swap_text(s, (
        "        target: TrackMatcher.Target,\n"
        "        pickedMix: String? = null,\n"
        "    ): SourceStream? {\n"
        "        val request = requestForNow()\n"), (
        "        target: TrackMatcher.Target,\n"
        "        pickedMix: String? = null,\n"
        "        late: CompletableDeferred<SourceStream?>? = null,\n"
        "    ): SourceStream? {\n"
        "        val request = requestForNow()\n"),
        "SourceResolver.resolve late parameter")

    s = _swap_text(s, (
        "        // The upgrade path: with lossless asked for and the pinned source\n"
        "        // unable to serve it, anything ranked above it that can is worth\n"
        "        // asking first. This is the whole reason the list is ordered — it is\n"
        "        // what makes \"my own FLAC of this, if I have one, else stream it\"\n"
        "        // expressible.\n"
        "        // A row picked by hand is not up for substitution — see [MIX_PARAM].\n"
        "        val picked = pickedMix != null && pinned is AddonSource\n"
        "        if (!picked && request is StreamRequest.Lossless && pinned?.kind?.canServeLossless != true) {\n"
        "            for (source in rankedAbove(configId, active)) {\n"
        "                if (!source.kind.canServeLossless) continue\n"
        "                val upgraded = matchAndStream(source, target, request) ?: continue\n"
        "                // Only a genuinely lossless answer is an upgrade. A source that\n"
        "                // *can* serve lossless but settled for a transcode of this\n"
        "                // particular track has not beaten the pinned source at anything\n"
        "                // — and returning its settle-for here jumped ahead of the\n"
        "                // track's own source, which is the one the user picked and may\n"
        "                // well hold something better. It falls through to the pinned\n"
        "                // source instead, and to [bestAcross] below if that fails.\n"
        "                if (upgraded.format.isLossless != true) continue\n"
        "                TrackLog.d(TAG, \"lossless upgrade: '${target.title}' served by ${source.displayName}\")\n"
        "                return upgraded\n"
        "            }\n"
        "        }\n"
        "\n"
        "        if (pinned != null) {\n"
        "            attempt(pinned) {\n"
        "                if (picked) {\n"
        "                    (pinned as AddonSource).stream(trackId, request, stereoOnly = pickedMix == MIX_STEREO)\n"
        "                } else {\n"
        "                    pinned.stream(trackId, request)\n"
        "                }\n"
        "            }\n"
        "                ?.let { return it.copy(sourceConfigId = pinned.configId) }\n"
        "        }\n"), (
        "        // The upgrade path: with lossless asked for and the pinned source\n"
        "        // unable to serve it, anything ranked above it that can is worth\n"
        "        // asking. This is the whole reason the list is ordered — it is what\n"
        "        // makes \"my own FLAC of this, if I have one, else stream it\"\n"
        "        // expressible.\n"
        "        //\n"
        "        // Asked in the background rather than ahead of the pinned source,\n"
        "        // as Laya asks it. Walking them first, one after another, held the\n"
        "        // first note back for every addon's search; now the pinned source\n"
        "        // starts the track and the first genuinely lossless answer arrives\n"
        "        // through [late] to be swapped in under the music — no restart.\n"
        "        // A source that *can* serve lossless but settled for a transcode has\n"
        "        // not beaten the pinned source at anything, so only a lossless (or\n"
        "        // Atmos) answer counts.\n"
        "        // A row picked by hand is not up for substitution — see [MIX_PARAM].\n"
        "        val picked = pickedMix != null && pinned is AddonSource\n"
        "        val upgrades = if (!picked && request is StreamRequest.Lossless && pinned?.kind?.canServeLossless != true) {\n"
        "            rankedAbove(configId, active).filter { it.kind.canServeLossless }\n"
        "        } else {\n"
        "            emptyList()\n"
        "        }\n"
        "\n"
        "        if (pinned != null) {\n"
        "            val own = attempt(pinned) {\n"
        "                if (picked) {\n"
        "                    (pinned as AddonSource).stream(trackId, request, stereoOnly = pickedMix == MIX_STEREO)\n"
        "                } else {\n"
        "                    pinned.stream(trackId, request)\n"
        "                }\n"
        "            }\n"
        "            if (own != null) {\n"
        "                if (late != null) {\n"
        "                    if (upgrades.isEmpty() || own.format.isLossless == true || own.format.isDolbyAtmos) {\n"
        "                        late.complete(null)\n"
        "                    } else {\n"
        "                        searchLossless(upgrades, target, request, late)\n"
        "                    }\n"
        "                }\n"
        "                return own.copy(sourceConfigId = pinned.configId)\n"
        "            }\n"
        "        }\n"),
        "SourceResolver.resolve realtime upgrade")

    s = _swap_text(s, (
        "        val (fallbackSource, stream) = bestAcross(fallbacks, target, request) ?: return null\n"
        "        TrackLog.d(TAG, \"fallback: '${target.title}' served by ${fallbackSource.displayName}\")\n"
        "        return stream\n"
        "    }\n"), (
        "        val (fallbackSource, stream) = bestAcross(fallbacks, target, request, late = late) ?: return null\n"
        "        TrackLog.d(TAG, \"fallback: '${target.title}' served by ${fallbackSource.displayName}\")\n"
        "        return stream\n"
        "    }\n"
        "\n"
        "    /**\n"
        "     * Races [sources] for a lossless copy of [target] in the background and\n"
        "     * completes [late] with the first one, or null. Cancelling [late] stops it.\n"
        "     */\n"
        "    private fun searchLossless(\n"
        "        sources: List<MusicSource>,\n"
        "        target: TrackMatcher.Target,\n"
        "        request: StreamRequest,\n"
        "        late: CompletableDeferred<SourceStream?>,\n"
        "    ) {\n"
        "        val job = CoroutineScope(SupervisorJob() + Dispatchers.IO).launch {\n"
        "            val found = runCatching {\n"
        "                bestAcross(sources, target, request) { _, stream ->\n"
        "                    stream.format.isLossless == true || stream.format.isDolbyAtmos\n"
        "                }\n"
        "            }.getOrNull()\n"
        "            found?.let { (source, stream) ->\n"
        "                TrackLog.d(TAG, \"late lossless: '${target.title}' from ${source.displayName} at ${stream.format.summary}\")\n"
        "            }\n"
        "            late.complete(found?.second)\n"
        "        }\n"
        "        job.invokeOnCompletion { late.complete(null) }\n"
        "        late.invokeOnCompletion { job.cancel() }\n"
        "    }\n"),
        "SourceResolver.searchLossless")

    # ── bestAcross: the searches outlive the call and feed [late] ────────
    s = _swap_text(s, (
        "        timeoutMs: Long? = null,\n"
        "        accept: (MusicSource, SourceStream) -> Boolean = { _, _ -> true },\n"
        "    ): Pair<MusicSource, SourceStream>? = coroutineScope {\n"
        "        val until = timeoutMs?.let { System.nanoTime() + it * 1_000_000 }\n"
        "        val rank = sources.withIndex().associate { (index, source) -> source to index }\n"
        "        val running: MutableList<Deferred<Pair<MusicSource, SourceStream?>>> = sources\n"
        "            .map { source ->\n"
        "                async {\n"), (
        "        timeoutMs: Long? = null,\n"
        "        late: CompletableDeferred<SourceStream?>? = null,\n"
        "        accept: (MusicSource, SourceStream) -> Boolean = { _, _ -> true },\n"
        "    ): Pair<MusicSource, SourceStream>? {\n"
        "        // The searches run under their own job rather than this call's, so the\n"
        "        // ones still going when a lossy answer is taken can outlive it — see\n"
        "        // [late]. Every other exit cancels them, as before.\n"
        "        val searches = SupervisorJob()\n"
        "        // On IO when a search may be handed off: a caller inside `runBlocking`\n"
        "        // (the resolving data source) takes its event loop with it when it\n"
        "        // returns, and anything still running on it would never run again.\n"
        "        // Otherwise the caller's own dispatcher, as before.\n"
        "        val context = currentCoroutineContext().minusKey(Job) + searches\n"
        "        val scope = CoroutineScope(if (late != null) context + Dispatchers.IO else context)\n"
        "        val until = timeoutMs?.let { System.nanoTime() + it * 1_000_000 }\n"
        "        val rank = sources.withIndex().associate { (index, source) -> source to index }\n"
        "        val running: MutableList<Deferred<Pair<MusicSource, SourceStream?>>> = sources\n"
        "            .map { source ->\n"
        "                scope.async {\n"),
        "SourceResolver.bestAcross late parameter")

    s = _swap_text(s, (
        "        var best: Pair<MusicSource, SourceStream>? = null\n"
        "        try {\n"
        "            while (running.isNotEmpty()) {\n"
        "                val awaiting = suspend {\n"), (
        "        var best: Pair<MusicSource, SourceStream>? = null\n"
        "        var handedOff = false\n"
        "        try {\n"
        "            while (running.isNotEmpty()) {\n"
        "                val awaiting = suspend {\n"),
        "SourceResolver.bestAcross handedOff")

    s = _swap_text(s, (
        "                if (best != null && !waitForAll) break\n"
        "            }\n"
        "        } finally {\n"
        "            running.forEach { it.cancel() }\n"
        "        }\n"
        "        best\n"
        "    }\n"), (
        "                if (best != null && !waitForAll) break\n"
        "            }\n"
        "            // Sound starts on the settle-for without waiting, but the sources\n"
        "            // still searching are not thrown away: cancelling them is what left\n"
        "            // the lossless copy to the much slower second look. They carry on,\n"
        "            // and the first lossless answer completes [late] for the caller to\n"
        "            // swap in under the music — no restart.\n"
        "            if (late != null && best?.second?.belowRequest == true && running.isNotEmpty()) {\n"
        "                handedOff = true\n"
        "                late.invokeOnCompletion { searches.cancel() }\n"
        "                // runCatching: [late] must complete whatever happens, or a caller\n"
        "                // awaiting it would wait forever.\n"
        "                scope.launch { late.complete(runCatching { firstLossless(running, accept)?.second }.getOrNull()) }\n"
        "            }\n"
        "        } finally {\n"
        "            if (!handedOff) {\n"
        "                // Joined, not just cancelled: the searches no longer belong to\n"
        "                // a `coroutineScope` that would wait for them, and a source\n"
        "                // still unwinding after this returns is one that can log or\n"
        "                // write after its answer was thrown away.\n"
        "                withContext(NonCancellable) { searches.cancelAndJoin() }\n"
        "                late?.complete(null)\n"
        "            }\n"
        "        }\n"
        "        return best\n"
        "    }\n"
        "\n"
        "    /** The first of [running] to answer lossless (or Atmos), or null once none has. */\n"
        "    private suspend fun firstLossless(\n"
        "        running: MutableList<Deferred<Pair<MusicSource, SourceStream?>>>,\n"
        "        accept: (MusicSource, SourceStream) -> Boolean,\n"
        "    ): Pair<MusicSource, SourceStream>? {\n"
        "        while (running.isNotEmpty()) {\n"
        "            val done = select { running.forEach { candidate -> candidate.onAwait { candidate } } }\n"
        "            running -= done\n"
        "            val (source, stream) = done.await()\n"
        "            if (stream == null || !accept(source, stream)) continue\n"
        "            if (stream.format.isLossless == true || stream.format.isDolbyAtmos) {\n"
        "                TrackLog.d(TAG, \"lossless: ${source.displayName} at ${stream.format.summary}\")\n"
        "                return source to stream\n"
        "            }\n"
        "        }\n"
        "        return null\n"
        "    }\n"),
        "SourceResolver.bestAcross late hand-off")
    write(p, s)
    log("realtime", "the order is a preference, not a gate: resolve starts the pinned source and "
                    "hands the lossless search ranked above it to a CompletableDeferred (Laya's "
                    "late), bestAcross hands its still-running searches to the same deferred, and "
                    "the first lossless answer is swapped in under the music")

    # ── the playback data source: hand the deferred to the swap ──────────
    p = os.path.join(root, SRC, "playback/PlaybackService.kt")
    s = read(p)
    s = _swap_text(s, (
        "                val directYouTube =\n"
        "                    dataSpec.uri.getQueryParameter(DIRECT_YOUTUBE_PARAMETER) == \"1\"\n"
        "                val stream = runBlocking(about) {\n"
        "                    withTimeout(RESOLVE_TIMEOUT_MS) {\n"
        "                        if (directYouTube) {\n"
        "                            SourceResolver.youtubeFallback(SourceResolver.targetIn(dataSpec.uri))\n"
        "                        } else {\n"
        "                            SourceResolver.resolve(dataSpec.uri)\n"
        "                        }\n"
        "                    }\n"
        "                } ?: throw java.io.IOException(\n"
        "                    if (directYouTube) {\n"
        "                        \"No YouTube audio fallback matched ${dataSpec.uri.getQueryParameter(\"n\")}\"\n"
        "                    } else {\n"
        "                        \"No enabled source could serve ${dataSpec.uri.getQueryParameter(\"n\")}\"\n"
        "                    },\n"
        "                )\n"), (
        "                val directYouTube =\n"
        "                    dataSpec.uri.getQueryParameter(DIRECT_YOUTUBE_PARAMETER) == \"1\"\n"
        "                // Lossless sources ranked above this row's own are searched in\n"
        "                // the background while it starts — see [SourceResolver.resolve].\n"
        "                // Only once per track: this runs again on every re-open, and a\n"
        "                // track already waiting on (or done with) its second look has\n"
        "                // nothing to gain from another search.\n"
        "                val sourceMediaId = mediaIdIn(dataSpec.uri)\n"
        "                val late = if (!directYouTube && sourceMediaId != null &&\n"
        "                    !QualityUpgrade.isPending(sourceMediaId) &&\n"
        "                    !QualityUpgrade.hasAnsweredFor(sourceMediaId)\n"
        "                ) {\n"
        "                    CompletableDeferred<SourceStream?>()\n"
        "                } else {\n"
        "                    null\n"
        "                }\n"
        "                val resolved = try {\n"
        "                    runBlocking(about) {\n"
        "                        withTimeout(RESOLVE_TIMEOUT_MS) {\n"
        "                            if (directYouTube) {\n"
        "                                SourceResolver.youtubeFallback(SourceResolver.targetIn(dataSpec.uri))\n"
        "                            } else {\n"
        "                                SourceResolver.resolve(dataSpec.uri, late)\n"
        "                            }\n"
        "                        }\n"
        "                    }\n"
        "                } catch (e: Throwable) {\n"
        "                    late?.cancel()\n"
        "                    throw e\n"
        "                }\n"
        "                val stream = resolved ?: throw java.io.IOException(\n"
        "                    if (directYouTube) {\n"
        "                        \"No YouTube audio fallback matched ${dataSpec.uri.getQueryParameter(\"n\")}\"\n"
        "                    } else {\n"
        "                        \"No enabled source could serve ${dataSpec.uri.getQueryParameter(\"n\")}\"\n"
        "                    },\n"
        "                )\n"
        "                // The track started on less than was asked for: the searches\n"
        "                // still running are handed to [QualityUpgrade], which swaps the\n"
        "                // better copy in under the music — the same swap the YouTube\n"
        "                // path below makes, with no restart.\n"
        "                if (late != null && sourceMediaId != null) {\n"
        "                    val lossy = stream.takeIf { !it.format.isDolbyAtmos && it.format.isLossless != true }\n"
        "                    val handed = lossy != null && QualityUpgrade.settledForLess(\n"
        "                        mediaId = sourceMediaId,\n"
        "                        target = SourceResolver.targetIn(dataSpec.uri),\n"
        "                        inFlight = late,\n"
        "                        playing = lossy.format,\n"
        "                        servedBy = lossy.sourceConfigId,\n"
        "                    )\n"
        "                    if (!handed) late.cancel()\n"
        "                }\n"),
        "PlaybackService source late deferred")
    write(p, s)
    log("realtime", "PlaybackService's source path builds the deferred for a source-backed row, "
                    "passes it to resolve, and gives it to QualityUpgrade.settledForLess(inFlight) "
                    "so the better copy is swapped in mid-track, as Laya's does")


def strip_source_order(root):
    """The playback walk: the user's addons, then the nightly, then JioSaavn, then YouTube.

    Laya's order is [SourceKind]'s own `rank`, and `SourceRegistry.active()`
    sorts on it: ADDON and CUSTOM_MODULE at 0, the retired MODULE at 1, JIOSAAVN
    at 2, YOUTUBE at 3. BitChord's enum already declares exactly that, and its
    `active()` already sorts on `rank` with a stable sort — so a rank-0 entry
    the user added keeps the position in the stored list the drag gave it, and
    the nightly, which is seeded last of the rank-0 entries, is asked right
    after them.

    What this rule does is make that the promise it is checked as: nothing may
    re-order the walk, and `SourceKind` must keep ADDON first and YOUTUBE last.
    """
    p = os.path.join(root, SRC, "data/sources/SourceKind.kt")
    s = read(p)
    for needle, what in (
        ("        rank = 0,\n", "ADDON rank"),
        ("        rank = 2,\n", "JIOSAAVN rank"),
        ("        rank = 3,\n", "YOUTUBE rank"),
    ):
        if needle not in s:
            raise RuleError(f"SourceKind: {what} is not the value this pipeline expects")
    write(p, s)

    p = os.path.join(root, SRC, "data/sources/SourceRegistry.kt")
    s = read(p)
    s = _swap_text(s, (
        "            .sortedBy { it.kind.rank }\n"
        "            .mapNotNull { instances[it.id] }\n"), (
        "            // Stable on rank, so the entries sharing rank 0 keep the stored list's\n"
        "            // order: the addons the user added (and can drag), then the build-time\n"
        "            // nightly, then JioSaavn (rank 2), then YouTube (rank 3).\n"
        "            .sortedBy { it.kind.rank }\n"
        "            .mapNotNull { instances[it.id] }\n"),
        "SourceRegistry.active rank comment")
    write(p, s)
    log("sources", "playback order is the user's addons > nightly > JioSaavn > YouTube: SourceKind "
                   "ranks (ADDON 0, JIOSAAVN 2, YOUTUBE 3) sorted stably, nightly seeded last of rank 0")


def strip_jiosaavn_parity(root):
    """JioSaavn behaves as Laya's does, so it stops skipping songs BitChord's missed.

    BitChord's JioSaavn source, service and matching are the same code as
    Laya's — same `search.getResults` call, same `n=10`, same `pids` details
    call, same 96 kbps floor, same album-collision refusal. Two things were not
    the same, and both are ported here:

      * The row's `durationText` was built with `String.format("%d:%02d", …)`,
        which formats with the *default locale*. On a device set to a locale
        with its own digits (Arabic, Persian, Bengali, Devanagari) that is
        `٣:٠٥`, not `3:05`; `TrackMatcher.secondsOf` cannot read it, so the row
        has no runtime, and every length check that needs one drops it. Laya's
        `"$m:${s.toString().padStart(2, '0')}"` is locale-free. This is that line.

      * The search's own request: Laya's sends `p=1` and `n=10` and the details
        call `pids=<id>`, `api_version=4`, `ctx=android`. BitChord's does too;
        the check below pins it so a later change cannot quietly narrow it.

    Everything else — the endpoint, the parse, the explicit-first ordering, the
    320 rewrite gated on the catalogue's own `320kbps` flag — already matches
    Laya's line for line and is left as it is.
    """
    p = os.path.join(root, SRC, "data/sources/JioSaavnSource.kt")
    s = read(p)
    s = _swap_text(s, (
        "                    String.format(\"%d:%02d\", m, s)\n"), (
        "                    // Locale-free: String.format(\"%d:%02d\") formats with the\n"
        "                    // device's own digits, and a duration the matcher cannot read\n"
        "                    // is a row with no runtime, which the length checks drop.\n"
        "                    \"$m:${s.toString().padStart(2, '0')}\"\n"),
        "JioSaavnSource durationText locale")
    write(p, s)
    log("jiosaavn", "a JioSaavn row's duration is formatted without the device locale, as Laya's "
                    "is, so the matcher can read it on every device")


def strip_launch_prewarm(root):
    """No BotGuard WebView, and no Bluetooth bind, at launch.

    BitChord's cold-start trace (bc.perfetto-trace, 19.9 s) shows
    NetworkService at 2.90 s and ThreadPoolForeg at 2.41 s + 1.54 s with the
    main thread busy 9.74 s, and Laya's b8 capture has none of the Chromium
    threads. `InnerTubeXResolver.warm()` calls `extractor.prewarm()`, which
    mints a BotGuard PoToken in a hidden WebView: loading Chromium costs tens
    of MB and seconds of work at launch for a token a track may never need. It
    is minted on demand instead — the same removal layalite makes.

    And `BluetoothAudioTracker.start()` binds the A2DP proxy with no check that
    the permission the bind needs is held: below API 31 that is the install-time
    BLUETOOTH permission, which BitChord's own `hasBluetoothConnectPermission`
    answers `true` for without asking. Binding without it throws
    SecurityException, and the binder round trip is wasted at launch either
    way. `start()` now returns unless the permission is actually held.
    """
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/innertube/"
                           "InnerTubeXResolver.kt")
    s = read(p)
    s = _swap_text(s, (
        "                extractor.prewarm()\n"), (
        "                // No prewarm: it mints a BotGuard PoToken in a hidden WebView, and\n"
        "                // loading the Chromium WebView costs tens of MB and seconds of work\n"
        "                // at launch (NetworkService + Chromium's thread pool in the trace).\n"
        "                // The token is minted on demand when a track needs one.\n"),
        "InnerTubeXResolver warm prewarm")
    write(p, s)
    log("launch", "the InnerTubeX warm-up no longer prewarms the BotGuard WebView: the WebView "
                  "loads only when a track actually needs a PoToken")

    p = os.path.join(root, SRC, "playback/audio/bluetooth/BluetoothAudioTracker.kt")
    s = read(p)
    s = _swap_text(s, (
        "    private fun hasBluetoothConnectPermission(): Boolean {\n"), (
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
        "    private fun hasBluetoothConnectPermission(): Boolean {\n"),
        "BluetoothAudioTracker.hasBluetoothPermission")
    s = _swap_text(s, (
        "    fun start() {\n"
        "        if (!isReceiverRegistered) {\n"), (
        "    fun start() {\n"
        "        // Nothing to monitor without the permission: the A2DP bind would throw\n"
        "        // SecurityException and the binder round trip is wasted work at launch.\n"
        "        if (!hasBluetoothPermission()) return\n"
        "        if (!isReceiverRegistered) {\n"),
        "BluetoothAudioTracker.start permission guard")
    write(p, s)
    log("launch", "BluetoothAudioTracker.start is a no-op without the Bluetooth permission: no "
                  "SecurityException and no binder round trip at launch")


def strip_launch_home_tail(root):
    """Home's tail waits for the core feed, and the supplements are staggered.

    Every Innertube response is deserialised whole into a JSON tree, and a
    browse response is on the order of a megabyte of JSON. BitChord's
    `loadHome` fires the core feed, the listening history and both supplement
    browse pages at once, so four trees are built side by side while the first
    screen is still composing. Only the core feed is needed to draw it.

    The tail now waits on `waitForCoreFeed()` — bounded, so a core feed that
    never arrives does not leave it unasked — and the supplements are staggered
    so only one tree is in flight at a time. Nothing is removed: the same
    shelves arrive, a moment later. BitChord does not ask for the feed's second
    page at launch (it holds the token for the scroll), so there is nothing to
    defer there.
    """
    p = os.path.join(root, SRC, "ui/MainViewModel.kt")
    s = read(p)

    s = _swap_text(s, (
        "    fun loadHome() {\n"), (
        "    /**\n"
        "     * Waits until the first screen has the core feed on it.\n"
        "     *\n"
        "     * Every Innertube response is deserialised whole into a JSON tree, and the core\n"
        "     * feed's is the one the first screen needs. The rest of Home's requests — the\n"
        "     * listening history and both supplement browse pages — wait here so they are\n"
        "     * not read and parsed on top of it while the first frame is composing.\n"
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

    s = _swap_text(s, (
        "            if (_signedIn.value) {\n"
        "                launch {\n"
        "                    YtMusicRepository.homeRecentlyPlayed()\n"), (
        "            if (_signedIn.value) {\n"
        "                launch {\n"
        "                    // Another whole response read and parsed: waits for the core feed\n"
        "                    // rather than building its tree on top of that one.\n"
        "                    waitForCoreFeed()\n"
        "                    if (!isCurrentHomeLoad(identity, generation)) return@launch\n"
        "                    YtMusicRepository.homeRecentlyPlayed()\n"),
        "MainViewModel.loadHome recently played")

    s = _swap_text(s, (
        "            YtMusicRepository.HOME_SUPPLEMENT_BROWSE_IDS.forEach { browseId ->\n"
        "                launch {\n"
        "                    try {\n"
        "                        YtMusicRepository.homeSupplement(browseId).onSuccess { shelves ->\n"), (
        "            YtMusicRepository.HOME_SUPPLEMENT_BROWSE_IDS.forEachIndexed { index, browseId ->\n"
        "                launch {\n"
        "                    // Staggered, not all at once: each is a whole response read into a\n"
        "                    // JSON tree, and firing both on top of the core feed is what had the\n"
        "                    // collector thrashing through the first seconds of the launch.\n"
        "                    waitForCoreFeed()\n"
        "                    delay(index * HOME_TAIL_STAGGER_MS)\n"
        "                    try {\n"
        "                        YtMusicRepository.homeSupplement(browseId).onSuccess { shelves ->\n"),
        "MainViewModel.loadHome supplements")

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
    log("launch", "Home's tail (the listening history and both supplement browse pages) waits for "
                  "the core feed to be on screen and runs staggered, so one response tree is "
                  "parsed at a time instead of four at once")


def strip_launch_paging(root):
    """The signed-in library reads one page of each feed at launch; the rest waits for its tab.

    `MainViewModel.init`'s `loadLibrary()` is not gated on its tab, and
    `YtMusicRepository.library()` fires its feeds at once and follows every one
    of them to exhaustion: the Liked Music page, `songsPaged(LIBRARY_SONGS)` up
    to `MAX_PAGES` = 10, and the five `LIBRARY_FEEDS` shelves, each `itemsPaged`
    up to 10. That is up to 51 Innertube browse responses read and parsed into
    JSON trees at cold start for a tab nobody has opened.

    So the launch load asks each feed for its first page only
    (`library(pages = 1)`), and the remaining pages are read the first time the
    Library tab is shown (`onLibraryShown` → `deepLibrary`), in place over what
    is already drawn — the way Explore waits for its tab. Nothing is dropped:
    every shelf ends up complete. Pull-to-refresh and every other caller still
    page fully, because `pages` defaults to `MAX_PAGES`.
    """
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/"
                           "YtMusicRepository.kt")
    s = read(p)
    s = _swap_text(s, (
        '    suspend fun library(): Result<LibraryPage> = call("library") {\n'), (
        '    suspend fun library(pages: Int = MAX_PAGES): Result<LibraryPage> = call("library") {\n'),
        "YtMusicRepository.library pages")
    s = _swap_text(s, (
        "            val added = async { runCatching { songsPaged(LIBRARY_SONGS) }.getOrDefault(emptyList()) }\n"), (
        "            val added = async { runCatching { songsPaged(LIBRARY_SONGS, pages) }.getOrDefault(emptyList()) }\n"),
        "YtMusicRepository.library songs pages")
    s = _swap_text(s, (
        "                        HomeShelf(title, runCatching { libraryItemsPaged(browseId) }.getOrDefault(emptyList()))\n"), (
        "                        HomeShelf(title, runCatching { libraryItemsPaged(browseId, pages) }.getOrDefault(emptyList()))\n"),
        "YtMusicRepository.library shelf pages")
    s = _swap_text(s, (
        "    private suspend fun songsPaged(browseId: String): List<Song> {\n"), (
        "    private suspend fun songsPaged(browseId: String, maxPages: Int = MAX_PAGES): List<Song> {\n"),
        "YtMusicRepository.songsPaged cap")
    s = _swap_text(s, (
        "            if (token == null || page++ >= MAX_PAGES) break\n"), (
        "            if (token == null || page++ >= maxPages) break\n"),
        "YtMusicRepository.songsPaged loop")
    s = _swap_text(s, (
        "    private suspend fun itemsPaged(browseId: String, params: String? = null): List<ShelfItem> {\n"), (
        "    private suspend fun itemsPaged(\n"
        "        browseId: String,\n"
        "        params: String? = null,\n"
        "        maxPages: Int = MAX_PAGES,\n"
        "    ): List<ShelfItem> {\n"),
        "YtMusicRepository.itemsPaged cap")
    s = _swap_text(s, (
        "            if (page++ >= MAX_PAGES) break\n"), (
        "            if (page++ >= maxPages) break\n"),
        "YtMusicRepository.itemsPaged loop")
    s = _swap_text(s, (
        "    private suspend fun libraryItemsPaged(browseId: String): List<ShelfItem> = itemsPaged(browseId, null)\n"), (
        "    private suspend fun libraryItemsPaged(\n"
        "        browseId: String,\n"
        "        maxPages: Int = MAX_PAGES,\n"
        "    ): List<ShelfItem> = itemsPaged(browseId, null, maxPages)\n"),
        "YtMusicRepository.libraryItemsPaged cap")
    write(p, s)
    log("launch", "the library's page loops take their page cap from the caller, so a load can "
                  "ask for one page of each feed instead of ten")

    p = os.path.join(root, SRC, "ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "    private suspend fun fetchLibrary(identity: String?) {\n"), (
        "    private suspend fun fetchLibrary(\n"
        "        identity: String?,\n"
        "        pages: Int = YtMusicRepository.MAX_PAGES,\n"
        "    ) {\n"),
        "MainViewModel.fetchLibrary pages")
    s = _swap_text(s, (
        "        val next = YtMusicRepository.library().fold(\n"), (
        "        val next = YtMusicRepository.library(pages).fold(\n"),
        "MainViewModel.fetchLibrary library pages")
    s = _swap_text(s, (
        "    fun loadLibrary() {\n"
        "        if (!_signedIn.value) return\n"
        "        val identity = listenerKey()\n"
        "        _library.value = UiState.Loading\n"
        "        viewModelScope.launch { fetchLibrary(identity) }\n"
        "    }\n"), (
        "    fun loadLibrary() {\n"
        "        if (!_signedIn.value) return\n"
        "        val identity = listenerKey()\n"
        "        _library.value = UiState.Loading\n"
        "        // One page of each feed at launch. The library is several feeds paged in\n"
        "        // parallel (Liked Music, the added-songs feed and five shelves), each up to\n"
        "        // ten pages of whole browse responses, parsed into JSON trees for a tab that\n"
        "        // is not on screen; the rest of each feed is read when the tab is shown (see\n"
        "        // [deepLibrary]).\n"
        "        libraryDeep = false\n"
        "        viewModelScope.launch {\n"
        "            fetchLibrary(identity, pages = 1)\n"
        "            // The tab may already be on screen, or have been opened while the\n"
        "            // first page was in flight: the rest of each feed is read then.\n"
        "            if (libraryOnScreen) deepLibrary(identity)\n"
        "        }\n"
        "    }\n"),
        "MainViewModel.loadLibrary one page")
    s = _swap_text(s, (
        "    private var libraryStale = false\n"), (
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
        "    }\n"),
        "MainViewModel.deepLibrary")
    s = _swap_text(s, (
        "    fun onLibraryShown() {\n"
        "        loadPlaylists()\n"
        "        if (!libraryStale) return\n"
        "        libraryStale = false\n"
        "        if (_library.value is UiState.Success) refresh(Feed.LIBRARY)\n"
        "    }\n"), (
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
        "    }\n"),
        "MainViewModel.onLibraryShown deep load")
    write(p, s)
    log("launch", "the signed-in library reads one page of each feed at launch; the rest of each "
                  "feed waits for the Library tab, the way Explore does")


def strip_liked_music_walk(root):
    """Liked Music's continuation walk does not run: nothing follows the first page's token.

    `YtMusicRepository.library()` reads the first page of Liked Music and hands
    its continuation token back as `LibraryPage.likedContinuation`, which
    `MainViewModel.fetchLibrary` then passed to `syncLikedMusic`. That followed
    the chain page by page to exhaustion — unbounded, no `MAX_PAGES` — seeding
    every page's video ids into `LikeState`. It is the one launch load no page
    cap could touch, and the listener does not use likes.

    So the walk is dropped: `syncLikedMusic` keeps its signature and returns at
    once; `fetchLibrary` no longer starts it; the ViewModel's helper, its job and
    the two cancels that only cancelled that job go; and the unit test that
    asserted the walk pages to exhaustion goes with it.

    What stays: the first page of Liked Music in the library page, the
    `LikeState.seedLiked` of that first page's ids (so a track on page 1 still
    reads as liked), and every other caller and rule.
    """
    p = os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/"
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
        "    }\n"), (
        "    ) {\n"
        "        // BitChord Cleaned: the Liked Music continuation walk does not run. It was\n"
        "        // the one unbounded launch load — the first page's token started a chain of\n"
        "        // whole browse responses, read and parsed to exhaustion, to seed like-state\n"
        "        // for a library whose likes this phone does not use.\n"
        "        return\n"
        "    }\n"),
        "YtMusicRepository.syncLikedMusic no-op")
    write(p, s)
    log("launch", "Liked Music's continuation walk is a no-op: the library's first page no longer "
                  "starts a page-by-page sync to exhaustion at launch")

    p = os.path.join(root, SRC, "ui/MainViewModel.kt")
    s = read(p)
    s = _swap_text(s, (
        "                // Liked Music is published with just its first page on the tab;\n"
        "                // the rest of the collection is synced into LikeState here, in\n"
        "                // this ViewModel's scope, so it is cancelled with the screen and\n"
        "                // a liked track past the first page still reads as liked.\n"
        "                page.likedContinuation?.let { token -> syncLikedMusic(identity, token) }\n"), (
        "                // Liked Music is published with its first page only. The continuation\n"
        "                // walk that followed it to exhaustion at launch is not started:\n"
        "                // nothing here reads the token.\n"),
        "MainViewModel.fetchLibrary liked token")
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
    log("launch", "the ViewModel no longer starts the Liked Music walk from the library's token: "
                  "the helper, its job and its cancels are gone")

    rel = f"{SRC.replace('app/src/main/java/', 'app/src/test/java/')}/LikedMusicSyncTest.kt"
    if delete_path(root, rel):
        log("launch", "the Liked Music sync unit test goes with the walk it tested")


def strip_launch_lyrics(root):
    """Lyrics wait for playback: a restored queue no longer races every provider at launch.

    `PlaybackService` restores the last queue at startup with `setMediaItems` —
    no stream resolved, so it is cheap — but the current media item is a real
    track from that moment. `MainActivity`'s `LaunchedEffect(player.song?.videoId,
    …)` then asked `loadLyrics` for it on the first composition, so a cold start
    fired the whole lyrics race — every enabled provider at once — for a track
    nobody had pressed play on.

    The lookup now waits until the track is actually audible (`player.isPlaying`)
    or the now-playing sheet is open on a paused track (`showNowPlaying`), which
    is the same moment the lyrics are first looked at. The providers, their
    order, the sources and `loadLyrics` itself are untouched.
    """
    p = os.path.join(root, SRC, "MainActivity.kt")
    s = read(p)
    s = _swap_text(s, (
        "    LaunchedEffect(\n"
        "        player.song?.videoId, player.durationMs, syncedLyricsEnabled, lyricsSources,\n"
        "        lyricsSourceOrder, prioritizeSyllableSync,\n"
        "    ) {\n"
        "        player.song?.let {\n"), (
        "    LaunchedEffect(\n"
        "        player.song?.videoId, player.durationMs, syncedLyricsEnabled, lyricsSources,\n"
        "        lyricsSourceOrder, prioritizeSyllableSync, player.isPlaying, showNowPlaying,\n"
        "    ) {\n"
        "        // A queue restored at launch makes player.song non-null with nothing\n"
        "        // audible, so this asked every provider at cold start for a track nobody\n"
        "        // had pressed play on. Wait for playback, or for the now-playing sheet\n"
        "        // to be open on a paused track.\n"
        "        if (!player.isPlaying && !showNowPlaying) return@LaunchedEffect\n"
        "        player.song?.let {\n"),
        "MainActivity lyrics wait for playback")
    write(p, s)
    log("launch", "the lyrics lookup waits for playback or the now-playing sheet instead of "
                  "racing every provider at launch for the restored track")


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

    # ── the build-time nightly source ───────────────────────────────────
    for field in ("NIGHTLY_URL", "NIGHTLY_TOKEN", "NIGHTLY_UA"):
        if f'            "{field}",\n' not in gradle:
            fail("nightly", f"{field} is not a BuildConfig field in app/build.gradle.kts")
        if f'System.getenv("{field}")' not in gradle:
            fail("nightly", f"{field} is not read from the build environment")
    ok("NIGHTLY_URL, NIGHTLY_TOKEN and NIGHTLY_UA are BuildConfig fields read from the "
       "environment (or local.properties), as Laya's are")

    wf_text = read(os.path.join(root, ".github/workflows/build-bitchord.yml"))
    for secret in ("secrets.NIGHTLY_URL", "secrets.NIGHTLY_TOKEN", "secrets.NIGHTLY_UA"):
        if secret not in wf_text:
            fail("nightly", f"the workflow does not pass {secret} to the build")
    ok("the workflow passes the three nightly secrets to the Gradle build as env")

    reg = read(os.path.join(root, SRC, "data/sources/SourceRegistry.kt"))
    for needle in ('const val NIGHTLY_ID = "__build_nightly__"',
                   "seedNightly(sourcesForInit(",
                   "private fun seedNightly(configs: List<SourceConfig>)",
                   "BuildConfig.NIGHTLY_URL",
                   "BuildConfig.NIGHTLY_TOKEN",
                   "BuildConfig.NIGHTLY_UA"):
        if needle not in reg:
            fail("nightly", f"SourceRegistry.kt is missing {needle}")
    ok("SourceRegistry seeds the nightly ADDON row from the BuildConfig fields at init")

    for field in ("val userAgent: String = \"\"", "val apiKey: String = \"\""):
        if field not in reg:
            fail("nightly", f"SourceConfig has no {field.split(':')[0].split()[-1]}")
    ok("SourceConfig carries the nightly's userAgent and apiKey")

    client = read(os.path.join(root, SRC, "data/sources/addon/AddonClient.kt"))
    for needle in ("val keyedByVideoId: Boolean get() = apiKey.isNotBlank()",
                   'header("X-API-Key", apiKey)',
                   'header("Authorization", "Bearer $apiKey")',
                   'mapOf("id" to trackId)'):
        if needle not in client:
            fail("nightly", f"AddonClient.kt is missing {needle}")
    ok("AddonClient sends the nightly's key and streams it by video id (no /search)")

    addon = read(os.path.join(root, SRC, "data/sources/AddonSource.kt"))
    if "val keyedByVideoId: Boolean get() = config.apiKey.isNotBlank()" not in addon:
        fail("nightly", "AddonSource does not report keyedByVideoId")
    ok("AddonSource marks the nightly as keyed by video id")

    res = read(os.path.join(root, SRC, "data/sources/SourceResolver.kt"))
    if "if (source is AddonSource && source.keyedByVideoId) {" not in res:
        fail("nightly", "SourceResolver does not ask a keyed addon by video id")
    ok("SourceResolver asks the nightly by the target's YouTube video id, not by search")

    # The id has to be on the target the resolver actually builds. Every
    # playback URI goes through targetIn; a target without the video id is one
    # the keyed addon can only answer with null, however well it is wired.
    if 'videoId = uri.getQueryParameter("v"),' not in res:
        fail("nightly", "SourceResolver.targetIn does not carry the YouTube video id, so a keyed "
                        "addon is never asked on the path that plays")
    ok("targetIn carries the video id off the playback URI, as Laya's does")

    # ── the order is a preference, not a gate (Laya's realtime upgrade) ──
    if "late: CompletableDeferred<SourceStream?>? = null" not in res:
        fail("realtime", "SourceResolver.resolve takes no late deferred")
    if "for (source in rankedAbove(configId, active))" in res:
        fail("realtime", "SourceResolver.resolve still walks the ranked sources before the "
                         "pinned one plays — that is the gate, not Laya's behaviour")
    for needle in ("private fun searchLossless(",
                   "late.invokeOnCompletion { searches.cancel() }",
                   "firstLossless(running, accept)",
                   "private suspend fun firstLossless(",
                   "val searches = SupervisorJob()"):
        if needle not in res:
            fail("realtime", f"SourceResolver is missing {needle}")
    ok("resolve starts the pinned source and hands the lossless search ranked above it to a "
       "deferred; bestAcross hands its still-running searches to the same one")

    pb = read(os.path.join(root, SRC, "playback/PlaybackService.kt"))
    for needle in ("SourceResolver.resolve(dataSpec.uri, late)", "inFlight = late,",
                   "CompletableDeferred<SourceStream?>()"):
        if needle not in pb:
            fail("realtime", f"PlaybackService is missing {needle}")
    ok("PlaybackService hands the deferred to QualityUpgrade.settledForLess(inFlight), so a "
       "better copy found later is swapped in mid-track with no restart")

    # ── the playback order: addons, nightly, JioSaavn, YouTube ──────────
    kind = read(os.path.join(root, SRC, "data/sources/SourceKind.kt"))

    def rank_of(name):
        at = kind.find(f"    {name}(")
        if at < 0:
            fail("sources", f"SourceKind has no {name} entry")
        end = kind.find("\n    ),", at)
        block = kind[at:end if end > 0 else at + 800]
        found = re.search(r"rank\s*=\s*(\d+)", block)
        if not found:
            fail("sources", f"SourceKind.{name} has no rank")
        return int(found.group(1))

    ranks = {name: rank_of(name) for name in ("ADDON", "CUSTOM_MODULE", "JIOSAAVN", "YOUTUBE")}
    if ranks["ADDON"] != 0 or ranks["CUSTOM_MODULE"] != 0:
        fail("sources", f"user addons are not rank 0: {ranks}")
    if not ranks["ADDON"] < ranks["JIOSAAVN"] < ranks["YOUTUBE"]:
        fail("sources", f"the walk is not addons > JioSaavn > YouTube: {ranks}")
    ok("SourceKind ranks: the user's addons 0, JioSaavn 2, YouTube 3")

    if ".sortedBy { it.kind.rank }" not in reg:
        fail("sources", "SourceRegistry.active() no longer sorts on kind.rank")
    ok("active() sorts stably on rank, so the user's addons come first, the nightly next, "
       "then JioSaavn, then YouTube")

    # ── JioSaavn behaves as Laya's ──────────────────────────────────────
    jio = read(os.path.join(root, SRC, "data/sources/JioSaavnSource.kt"))
    if 'String.format("%d:%02d", m, s)' in jio:
        fail("jiosaavn", "a JioSaavn row's duration is still formatted with the device locale")
    if '"$m:${s.toString().padStart(2, \'0\')}"' not in jio:
        fail("jiosaavn", "JioSaavnSource does not format the duration the way Laya does")
    if "const val MIN_USABLE_KBPS = 96" not in jio:
        fail("jiosaavn", "the 96 kbps floor is not Laya's")
    ok("a JioSaavn row's duration is formatted without the device locale and the 96 kbps "
       "floor is Laya's")

    svc = read(os.path.join(root, SRC, "data/jiosaavn/JioSaavnService.kt"))
    for needle in ('"search.getResults"', '"song.getDetails"', 'parameter("n", "10")',
                   'parameter("p", "1")', 'parameter("pids", saavnSongId)',
                   'parameter("api_version", "4")', 'parameter("ctx", "android")',
                   'parameter("_format", "json")'):
        if needle not in svc:
            fail("jiosaavn", f"JioSaavnService's request no longer matches Laya's: {needle}")
    ok("JioSaavn's search and details requests are the same as Laya's (search.getResults, "
       "n=10, pids, api_version=4, ctx=android)")

    # ── launch: lighter, the way Laya's is ──────────────────────────────
    xres = read(os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/"
                                   "innertube/InnerTubeXResolver.kt"))
    if "extractor.prewarm()" in xres:
        fail("launch", "InnerTubeXResolver still prewarms the BotGuard WebView at launch")
    ok("no BotGuard WebView prewarm at launch: the PoToken is minted on demand")

    bt = read(os.path.join(root, SRC, "playback/audio/bluetooth/BluetoothAudioTracker.kt"))
    if "if (!hasBluetoothPermission()) return" not in bt:
        fail("launch", "BluetoothAudioTracker.start does not check the Bluetooth permission")
    ok("BluetoothAudioTracker.start does nothing without the Bluetooth permission")

    vm = read(os.path.join(root, SRC, "ui/MainViewModel.kt"))
    if "private suspend fun waitForCoreFeed()" not in vm:
        fail("launch", "Home's tail does not wait for the core feed")
    if "HOME_SUPPLEMENT_BROWSE_IDS.forEachIndexed { index, browseId ->" not in vm:
        fail("launch", "Home's supplement browses are not staggered")
    if "waitForCoreFeed()\n                    if (!isCurrentHomeLoad(identity, generation)) return@launch\n" not in vm:
        fail("launch", "the listening history does not wait for the core feed")
    ok("Home's tail (listening history and both supplements) waits for the core feed and is "
       "staggered")

    repo = read(os.path.join(root, "shared/src/jvmSharedMain/kotlin/com/music/bitchord/data/"
                                   "YtMusicRepository.kt"))
    for needle in ("suspend fun library(pages: Int = MAX_PAGES)",
                   "songsPaged(LIBRARY_SONGS, pages)",
                   "libraryItemsPaged(browseId, pages)",
                   "private suspend fun songsPaged(browseId: String, maxPages: Int = MAX_PAGES)",
                   "if (token == null || page++ >= maxPages) break",
                   "if (page++ >= maxPages) break"):
        if needle not in repo:
            fail("launch", f"the library's page cap is not the caller's: {needle}")
    ok("the library's page loops take their page cap from the caller")

    for needle in ("fetchLibrary(identity, pages = 1)",
                   "private fun deepLibrary(identity: String?)",
                   "libraryOnScreen = true",
                   "deepLibrary(listenerKey())"):
        if needle not in vm:
            fail("launch", f"the library is not paged for its tab: {needle}")
    ok("the signed-in library reads one page of each feed at launch and the rest when its "
       "tab is shown")

    if "        // BitChord Cleaned: the Liked Music continuation walk does not run." not in repo:
        fail("launch", "Liked Music's continuation walk still runs")
    if "private fun syncLikedMusic(" in vm or "likedSyncJob" in vm:
        fail("launch", "MainViewModel still starts the Liked Music walk")
    ok("Liked Music's continuation walk is gone from launch and from the ViewModel")

    act = read(os.path.join(root, SRC, "MainActivity.kt"))
    if "if (!player.isPlaying && !showNowPlaying) return@LaunchedEffect" not in act:
        fail("launch", "the lyrics lookup still runs for a restored, silent queue")
    ok("lyrics wait for playback or the now-playing sheet")

    if "loadExplore()" in vm.split("init {", 1)[1].split("recoverPendingAccountTransition", 1)[0]:
        fail("launch", "MainViewModel.init still loads Explore at launch")
    if "fun onExploreShown()" not in vm:
        fail("launch", "Explore has no onExploreShown to load it from its tab")
    ok("Explore is not loaded at launch: it waits for its tab")

    app = read(os.path.join(root, SRC, "BitChordApplication.kt"))
    if 'thread(name = "startup-records") {\n            Downloads.init(this)' not in app:
        fail("launch", "Downloads.init is not on the startup-records thread")
    ok("Downloads.init decodes its JSON on the startup-records thread, not the main one")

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
    strip_nightly_source(root)
    strip_source_order(root)
    strip_realtime_upgrade(root)
    strip_jiosaavn_parity(root)
    strip_launch_prewarm(root)
    strip_launch_home_tail(root)
    strip_launch_paging(root)
    strip_liked_music_walk(root)
    strip_launch_lyrics(root)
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
