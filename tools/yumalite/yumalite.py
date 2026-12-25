#!/usr/bin/env python3
"""
yumalite - realtime strip pipeline for YumaPlayer.

Clones upstream, applies the removal rules, verifies, leaves a tree to build.

    python3 yumalite.py all            # fetch + strip + verify
    python3 yumalite.py all --ref v1.10.1
    python3 yumalite.py verify --dest ./x
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time

UPSTREAM = "https://github.com/MuwMx/YumaPlayer.git"
APP_ID = "com.broda.yuma"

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

    s, n = re.subn(r'applicationId = "re\.muwmix\.yumaplayer"',
                   f'applicationId = "{APP_ID}"', s)
    if n != 1:
        raise RuleError(f"applicationId anchor matched {n} times")

    # three dimensions (distribution / device / abi) collapse into one variant.
    s = re.sub(r"\n *flavorDimensions \+= [^\n]*", "", s)
    s = drop_block(s, r"productFlavors\s*\{", "productFlavors")

    # the fields those flavours provided have to keep existing for the code that
    # reads them; the values pick foss + mobile + arm64.
    fields = (
        '    ndk { abiFilters += listOf("arm64-v8a") }\n'
        '    buildConfigField("String", "DISTRIBUTION", "\\"foss\\"")\n'
        '    buildConfigField("boolean", "UPDATER_AVAILABLE", "false")\n'
        '    buildConfigField("String", "DEVICE", "\\"mobile\\"")\n'
        '    buildConfigField("String", "ARCHITECTURE", "\\"arm64\\"")\n'
        '    buildConfigField("String", "DISCORD_APPLICATION_ID", "\\"$discordApplicationId\\"")\n'
        '    buildConfigField("long", "DISCORD_APPLICATION_ID_LONG", "${discordApplicationIdLong}L")\n'
        '    buildConfigField("String", "DISCORD_REDIRECT_SCHEME", "\\"$discordRedirectScheme\\"")\n'
        '    manifestPlaceholders["discordRedirectScheme"] = discordRedirectScheme\n'
    )
    s = sub_once(s, r"(\n *minSdk = \d+\n)", "\\1" + fields, "minSdk anchor")

    # gms-only dependencies: their configuration disappears with the flavour
    s = re.sub(r'\n *add\("gms(?:Implementation|Api|CompileOnly)"[^\n]*', "", s)

    if s != orig:
        write(p, s)
        log("gradle", f"one variant, arm64-v8a only, applicationId {APP_ID}")


def promote_foss_sourceset(root):
    """main is typed against Cast classes only the foss source set defines."""
    foss = os.path.join(root, "app/src/foss/kotlin")
    main = os.path.join(root, "app/src/main/kotlin")
    promoted = 0
    if os.path.isdir(foss):
        for base, _, fs in os.walk(foss):
            for f in fs:
                src = os.path.join(base, f)
                rel = os.path.relpath(src, foss)
                dst = os.path.join(main, rel)
                if os.path.exists(dst):
                    continue
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                promoted += 1
    if promoted:
        log("flavours", f"promoted {promoted} FOSS cast file(s) into main")
    for d in ("app/src/gms", "app/src/foss", "app/src/tv"):
        if delete_path(root, d):
            log("flavours", f"deleted {d} source set")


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


def _drop_enclosing(s, needle, opener, what):
    """Delete the opener(...) or opener { ... } block that contains `needle`."""
    i = s.find(needle)
    if i < 0:
        raise RuleError(f"{what}: needle not found")
    start = s.rfind(opener, 0, i)
    if start < 0:
        raise RuleError(f"{what}: no enclosing {opener}")
    if opener.rstrip().endswith("{"):
        end = match_brace(s, s.index("{", start)) + 1
    else:
        end = _match_paren(s, start + len(opener) - 1) + 1
    k = start
    while k > 0 and s[k - 1] in " \t":
        k -= 1
    if k == 0 or s[k - 1] == "\n":
        start = k
    j = end
    while j < len(s) and s[j] in " \t,":
        j += 1
    if j < len(s) and s[j] == "\n":
        j += 1
    return s[:start] + s[j:]


def disable_ai_and_together(root):
    """Take the AI and Together screens out of the UI entirely."""
    nav = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/navigation/NavigationSettingsRoutes.kt")
    s = read(nav)
    for route in ("settings/ai_integration", "settings/music_together"):
        m = re.search(r'\n *yumaComposable\("%s"\)\s*\{' % re.escape(route), s)
        if not m:
            raise RuleError(f"route not found: {route}")
        end = match_brace(s, s.index("{", m.end() - 1)) + 1
        s = s[:m.start()] + s[end:]
    # the imports of the screens whose routes were just removed
    s = re.sub(r"\nimport re\.muwmix\.yuma\.ui\.screens\.settings\.AiIntegrationSettings", "", s)
    s = re.sub(r"\nimport re\.muwmix\.yuma\.ui\.screens\.settings\.MusicTogetherScreen", "", s)
    write(nav, s)

    # the settings row that opened the AI screen
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/screens/settings/SettingsDataBuilders.kt")
    t = read(p)
    t = _drop_enclosing(t, 'key = "ai_integration"', "add(", "ai settings row")
    write(p, t)

    # the Together row in the account settings list
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/screens/settings/account/sections/AccountPreferenceSections.kt")
    t = read(p)
    t = _drop_enclosing(t, "onNavigateMusicTogether", "item {", "together account row")
    write(p, t)

    # the player menu tile
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/menu/player/PlayerMenuActionGrid.kt")
    t = read(p)
    t = _drop_enclosing(t, "R.string.music_together", "add(", "together player tile")
    write(p, t)

    # the home toolbar action
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/player/host/NavigationToolbarBridge.kt")
    t = read(p)
    t2, n = re.subn(r"onMusicTogetherClick =\s*\n?\s*if \(shouldShowHomeShuffleButton\) \{.*?\} else \{\s*null\s*\},",
                    "onMusicTogetherClick = null,", t, flags=re.S)
    if n:
        write(p, t2)

    # the caller still passes a lambda for the removed row
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/screens/settings/account/AccountSettings.kt")
    t = read(p)
    t2 = t.replace('onNavigateMusicTogether = { navController.navigate("settings/music_together") }',
                   "onNavigateMusicTogether = {}")
    if t2 != t:
        write(p, t2)

    log("ai/together", "routes and UI entries removed")


def patch_ai_call_sites(root):
    """The two places that still called the deleted AI service."""
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/lyrics/language/LyricsTranslationUseCase.kt")
    if os.path.exists(p):
        t = read(p)
        a = t.index("override suspend fun translateAi(")
        b = t.index("override suspend fun onAiTranslationFailed()")
        t = t[:a] + ("override suspend fun translateAi(lyrics: String, targetLanguage: String): String = lyrics\n\n  ") + t[b:]
        t = t.replace("import re.muwmix.yuma.ai.AiLyricsTranslator\n", "")
        write(p, t)

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/library/RefreshLibraryTopMixesUseCase.kt")
    if os.path.exists(p):
        t = read(p)
        a = t.index("private suspend fun requestAiMixes(")
        b = t.index("private fun parseGeneratedMixes(")
        t = t[:a] + ("private suspend fun requestAiMixes(\n"
                     "            config: AiServiceConfig,\n"
                     "            candidates: List<ValidatedTopMixSong>,\n"
                     "        ): List<GeneratedLibraryTopMix> = emptyList()\n\n        ") + t[b:]
        t = t.replace("import re.muwmix.yuma.ai.AiTextService\n", "")
        write(p, t)
    log("ai", "remaining AI call sites patched to no-ops")


def delete_ai_and_together(root):
    """Delete the AI, AI content filter and Together packages outright."""
    removed = []
    for rel in (
        # AiLyricsDocument.kt and AiModels.kt stay: the standard lyrics translator
        # uses their segment/document and config types, which are plain data.
        "app/src/main/kotlin/re/muwmix/yuma/ai/AiTextService.kt",
        "app/src/main/kotlin/re/muwmix/yuma/ai/AiLyricsTranslator.kt",
        "app/src/main/kotlin/re/muwmix/yuma/ai/AiJsonUtils.kt",
        "app/src/main/kotlin/re/muwmix/yuma/ai/AiIntegrationSettingsViewModel.kt",
        # aicontentfilter stays: it is the "block AI-generated music" filter, and its
        # store is injected into about twenty classes through Hilt.
        "app/src/main/kotlin/re/muwmix/yuma/ui/screens/settings/integrations/AiIntegrationSettings.kt",
        "app/src/main/kotlin/re/muwmix/yuma/ui/screens/settings/together",
    ):
        if delete_path(root, rel):
            removed.append(rel.split("/")[-1])
    if removed:
        log("delete", f"removed {', '.join(removed)}")


# --------------------------------------------------------------------------
# v3 rules: music recognition, the launch-time work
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
    if "\r\n" in s:
        text = text.replace("\n", "\r\n")
    n = s.count(text)
    if n != 1:
        raise RuleError(f"{what}: anchor matched {n} times")
    return s.replace(text, "", 1)


def _swap_text(s, text, repl, what):
    if "\r\n" in s:
        text = text.replace("\n", "\r\n")
        repl = repl.replace("\n", "\r\n")
    n = s.count(text)
    if n != 1:
        raise RuleError(f"{what}: anchor matched {n} times")
    return s.replace(text, repl, 1)


def _stub_body(s, signature, body, what):
    """Replace the body of one function with `body`.

    `signature` is the exact text of the declaration up to its opening brace,
    or up to and including the '=' of an expression body. The body runs to the
    closing brace of the first braced block after the signature, which covers
    both a `{ ... }` body and a one-liner like `= withContext(Dispatchers.IO)
    { ... }`.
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


def prune_unused_imports(path):
    """Drop `import a.b.C` lines whose simple name is gone from the file."""
    s = read(path)
    lines = s.splitlines(keepends=True)
    body = "".join(l for l in lines if not l.lstrip().startswith("import "))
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


def strip_music_recognition(root):
    """Remove music recognition end to end.

    The `musicrecognition` package, its screens and history sheet, the
    `shazamkit` module, the Quick Settings tile, the launcher shortcut, the
    deep-link action and the microphone permission all go. The toolbar's
    recognition slot stays as a null callback, so the overflow menu shows it
    disabled rather than gone — the player and the queue are untouched.
    """
    for rel in (
        "app/src/main/kotlin/re/muwmix/yuma/musicrecognition",
        "app/src/main/kotlin/re/muwmix/yuma/ui/screens/musicrecognition",
        "shazamkit",
        "app/src/main/res/drawable/shortcut_music_recognition.xml",
    ):
        if delete_path(root, rel):
            log("recognition", f"deleted {rel.split('/')[-1]}")
    log("recognition", "musicrecognition package, its screens and the shazamkit module deleted")

    # the module leaves the build
    p = os.path.join(root, "settings.gradle.kts")
    s = read(p)
    s = _drop_lines(s, 'include(":shazamkit")', ":shazamkit include")
    write(p, s)
    p = os.path.join(root, "app/build.gradle.kts")
    s = read(p)
    s = _drop_lines(s, 'implementation(project(":shazamkit"))', "shazamkit dependency")
    write(p, s)
    log("recognition", ":shazamkit removed from the build")

    # the route and its screen
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/navigation/NavigationBuilder.kt")
    s = read(p)
    s = _drop_lines(s, "import re.muwmix.yuma.musicrecognition.MusicRecognitionRoute",
                    "MusicRecognitionRoute import")
    s = _drop_lines(s, "import re.muwmix.yuma.ui.screens.musicrecognition.MusicRecognitionScreen",
                    "MusicRecognitionScreen import")
    s = _drop_text(s, (
        "    yumaComposable(MusicRecognitionRoute) {\n"
        "        MusicRecognitionScreen(navController)\n"
        "    }\n"), "music recognition route")
    write(p, s)
    log("recognition", "music_recognition route unregistered")

    # the start destination that the shortcut used to open
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/navigation/NavigationHost.kt")
    s = read(p)
    s = _drop_lines(s, "import re.muwmix.yuma.musicrecognition.MusicRecognitionRoute",
                    "MusicRecognitionRoute import")
    s = _drop_lines(s, "launchMusicRecognitionFromShortcut: Boolean = false,",
                    "launchMusicRecognitionFromShortcut parameter")
    s = _swap_text(s, (
        "                startDestination =\n"
        "                    if (launchMusicRecognitionFromShortcut) {\n"
        "                        MusicRecognitionRoute\n"
        "                    } else {\n"
        "                        when (tabOpenedFromShortcut ?: defaultOpenTab) {\n"
        "                            NavigationTab.HOME -> Screens.Home.route\n"
        "                            NavigationTab.LIBRARY -> Screens.Library.route\n"
        "                            else -> Screens.Home.route\n"
        "                        }\n"
        "                    },\n"), (
        "                startDestination =\n"
        "                    when (tabOpenedFromShortcut ?: defaultOpenTab) {\n"
        "                        NavigationTab.HOME -> Screens.Home.route\n"
        "                        NavigationTab.LIBRARY -> Screens.Library.route\n"
        "                        else -> Screens.Home.route\n"
        "                    },\n"), "startDestination")
    write(p, s)
    log("recognition", "the shortcut no longer opens the app on the recognition route")

    # the shortcut flag threaded through the scaffold
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/scaffold/ScaffoldAppState.kt")
    s = read(p)
    s = _drop_lines(s, "import re.muwmix.yuma.musicrecognition.ACTION_MUSIC_RECOGNITION",
                    "ACTION_MUSIC_RECOGNITION import")
    s = _drop_lines(s, "val launchMusicRecognitionFromShortcut: Boolean,", "flag field")
    s = _drop_lines(s, "val launchMusicRecognitionFromShortcut = remember {",
                    "flag value")
    s = _swap_text(s, "        blurNavBar, blurRadius, tabOpenedFromShortcut, "
                      "launchMusicRecognitionFromShortcut, topLevelScreens,\n",
                   "        blurNavBar, blurRadius, tabOpenedFromShortcut, topLevelScreens,\n",
                   "flag remember key")
    s = _swap_text(s, "            tabOpenedFromShortcut = tabOpenedFromShortcut, "
                      "launchMusicRecognitionFromShortcut = launchMusicRecognitionFromShortcut,\n",
                   "            tabOpenedFromShortcut = tabOpenedFromShortcut,\n",
                   "flag constructor argument")
    write(p, s)

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/scaffold/ScaffoldBody.kt")
    s = read(p)
    s = _drop_lines(s, "launchMusicRecognitionFromShortcut = appState.launchMusicRecognitionFromShortcut,",
                    "flag argument")
    write(p, s)
    log("recognition", "launchMusicRecognitionFromShortcut removed from the scaffold state")

    # the deep link
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/models/ParsedIntentAction.kt")
    s = read(p)
    s = _drop_lines(s, "data object MusicRecognition : ParsedIntentAction", "MusicRecognition action")
    write(p, s)

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/utils/IntentParser.kt")
    s = read(p)
    s = _drop_lines(s, "import re.muwmix.yuma.musicrecognition.ACTION_MUSIC_RECOGNITION",
                    "ACTION_MUSIC_RECOGNITION import")
    s = _drop_text(s, (
        "        if (intent.action == ACTION_MUSIC_RECOGNITION) {\n"
        "            return ParsedIntentAction.MusicRecognition\n"
        "        }\n"
        "\n"), "ACTION_MUSIC_RECOGNITION branch")
    write(p, s)

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/navigation/MainIntentRouter.kt")
    s = read(p)
    s = _drop_lines(s, "import re.muwmix.yuma.musicrecognition.openMusicRecognition",
                    "openMusicRecognition import")
    s = _drop_text(s, (
        "            is ParsedIntentAction.MusicRecognition -> {\n"
        "                navController.openMusicRecognition()\n"
        "            }\n"), "MusicRecognition intent branch")
    write(p, s)
    log("recognition", "the recognition deep link is gone from the intent parser and router")

    # the toolbar entry point: the slot stays, with nothing behind it
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/player/host/NavigationToolbarBridge.kt")
    s = read(p)
    s = _drop_lines(s, "import re.muwmix.yuma.musicrecognition.MusicRecognitionRoute",
                    "MusicRecognitionRoute import")
    s = _swap_text(s, (
        "        onMusicRecognitionClick =\n"
        "            if (shouldShowHomeShuffleButton) {\n"
        "                { navController.navigate(MusicRecognitionRoute) }\n"
        "            } else {\n"
        "                null\n"
        "            },\n"), "        onMusicRecognitionClick = null,\n", "recognition toolbar action")
    s = _swap_text(s, (
        "        musicRecognitionContentDescription =\n"
        "            if (shouldShowHomeShuffleButton) {\n"
        "                stringResource(\n"
        "                    R.string.music_recognition,\n"
        "                )\n"
        "            } else {\n"
        "                \"\"\n"
        "            },\n"), "        musicRecognitionContentDescription = \"\",\n",
                   "recognition toolbar description")
    write(p, s)
    log("recognition", "the toolbar's recognition action is a null callback (shown disabled)")

    # the launcher shortcut
    p = os.path.join(root, "app/src/main/res/xml-v25/shortcuts.xml")
    s = read(p)
    s = _drop_text(s, (
        "    <shortcut\n"
        "        android:enabled=\"true\"\n"
        "        android:icon=\"@drawable/shortcut_music_recognition\"\n"
        "        android:shortcutId=\"music_recognition\"\n"
        "        android:shortcutShortLabel=\"@string/music_recognition\">\n"
        "        <intent\n"
        "            android:action=\"re.muwmix.yuma.action.MUSIC_RECOGNITION\"\n"
        "            android:targetClass=\"re.muwmix.yuma.MainActivity\"\n"
        "            android:targetPackage=\"re.muwmix.yuma\" />\n"
        "    </shortcut>\n"), "music_recognition launcher shortcut")
    write(p, s)
    log("recognition", "the launcher's Recognize shortcut removed")

    # the microphone the feature needed
    p = os.path.join(root, "app/src/main/AndroidManifest.xml")
    s = read(p)
    s = _drop_lines(s, 'android:name="android.permission.RECORD_AUDIO"', "RECORD_AUDIO permission")
    s = _drop_lines(s, 'android:name="android.permission.FOREGROUND_SERVICE_MICROPHONE"',
                    "FOREGROUND_SERVICE_MICROPHONE permission")
    s = _drop_text(s, (
        "        <service\n"
        "            android:name=\".musicrecognition.MusicRecognitionTileService\"\n"
        "            android:permission=\"android.permission.BIND_QUICK_SETTINGS_TILE\"\n"
        "            android:exported=\"true\"\n"
        "            android:icon=\"@drawable/mic\"\n"
        "            android:label=\"@string/music_recognition\">\n"
        "            <intent-filter>\n"
        "                <action android:name=\"android.service.quicksettings.action.QS_TILE\" />\n"
        "            </intent-filter>\n"
        "        </service>\n"
        "\n"), "recognition Quick Settings tile")
    write(p, s)

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/onboarding/OnboardingRepository.kt")
    s = read(p)
    s = _drop_lines(s, "OnboardingPermissionId.MICROPHONE, Manifest.permission.RECORD_AUDIO",
                    "onboarding microphone permission")
    write(p, s)
    log("recognition", "manifest: the tile and the microphone permissions removed; onboarding "
                       "no longer asks for the microphone")


def neutralise_launch_work(root):
    """Keep the launch path off the network and out of a WebView.

    BotGuardTokenGenerator.initialize only records the application context —
    the WebView, the BotGuard bootstrap and the token mint are all behind
    preWarm()/mintToken(), neither of which is called from App.onCreate — and
    PreferenceStore.start is a preferences read. Both stay, and a check below
    pins that: if upstream ever moves the WebView into initialize(), the build
    stops here instead of shipping a cold start that boots one.
    """
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/App.kt")
    s = read(p)
    # nothing in the launch path may warm the engine up or resolve a host
    for needle in ("preWarm(", "InetAddress", "searchSuggestions", "WebView"):
        if needle in s:
            raise RuleError(f"App.kt: launch work appeared: {needle}")
    log("launch", "App.onCreate still only initialises the token generator's context and reads "
                  "preferences (no WebView, no network)")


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


WORKFLOW = '''name: Build Yuma APK

# A yuma-v* tag starts a build. A scheduled run looks for a new upstream release
# first and only builds when there is one. Ordinary commits never start anything.
on:
  push:
    tags:
      - "yuma-v*"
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
            echo "tag=yuma-${{ inputs.upstream_ref }}" >> "$GITHUB_OUTPUT"
            exit 0
          fi
          # Newest upstream release that is an app version (skips tags like models-v1).
          TAG=$(gh api repos/MuwMx/YumaPlayer/releases --jq \\
            '[.[] | select(.tag_name | test("^v?[0-9]"))][0].tag_name')
          if [ -z "$TAG" ]; then echo "no upstream release found"; exit 1; fi
          VER="${TAG#v}"
          REL="yuma-v$VER"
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
        # Yuma compiles C++ through externalNativeBuild, so the NDK is required.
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
          key: yuma-gradle-${{ hashFiles('tools/yumalite/yumalite.py') }}
          restore-keys: yuma-gradle-

      - name: Python deps for the strip rules
        run: pip install --quiet fonttools pillow

      - name: Fetch upstream, strip it, check it
        run: |
          python3 tools/yumalite/yumalite.py all --dest "$UPSTREAM_DIR" --ref "${{ needs.check.outputs.ref }}"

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
          name: yuma-cleaned-arm64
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
          OUT="yuma-cleaned-${TAG}-arm64.apk"
          cp "$APK" "$OUT"
          gh release view "$TAG" > /dev/null 2>&1 || \\
            gh release create "$TAG" --title "Yuma Cleaned ${TAG}" \\
              --notes "Built from upstream ${{ needs.check.outputs.ref }}."
          gh release upload "$TAG" "$OUT" --clobber
          gh release edit "$TAG" --draft=false > /dev/null 2>&1 || true

      - name: Upload the strip report
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: yuma-strip-report
          path: ${{ env.UPSTREAM_DIR }}/YUMALITE_REPORT.md
          if-no-files-found: ignore
          retention-days: 14
'''


def install_workflow(root):
    wf = os.path.join(root, ".github/workflows")
    os.makedirs(wf, exist_ok=True)
    write(os.path.join(wf, "build-yuma.yml"), WORKFLOW)
    log("ci", "build-yuma.yml installed (yuma-v* tags or manual)")


def write_report(root, sha, started):
    lines = ["# Yuma Lite - strip report", "",
             f"- upstream commit: `{sha}`",
             f"- generated: {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
    for rule, detail in CHANGES:
        lines.append(f"- **{rule}** - {detail}")
    write(os.path.join(root, "YUMALITE_REPORT.md"), "\n".join(lines) + "\n")


# --------------------------------------------------------------------------
# verify
# --------------------------------------------------------------------------

def strip_play_lag(root):
    """Songs only: no video loaded or drawn at play, and a lighter first frame.

    Yuma plays a track through one audio player. Everything here is a *second*
    player that sat on top of it:

    * **The music video.** `MusicVideoResolver` looked the track up on YouTube
      Music's /next to find its music-video counterpart, `rememberResolvedTrackVideo`
      resolved that video's streams through InnerTube, and `YouTubeVideoSession`
      built a second ExoPlayer for it and drove it behind the audio. The
      resolver answers nothing, the per-track resolver returns an empty state (so
      no surface, toggle or fullscreen is offered), the session builds no player
      and video mode no longer opens. Audio playback and the audio-version swap
      are untouched: they never went through any of this.
    * **The animated cover (Canvas).** A looping clip looked up, downloaded and
      decoded per track and drawn on another ExoPlayer. The switch that turns it
      on is forced off at the source — it cannot be turned back on — and the
      cache is never opened at launch, so no clip is fetched and no disk index
      is read.
    * **The launch join.** Yuma has none: `App.onCreate` initialises the cipher,
      the canvas provider and the preferences, then launches its deferred work
      on a scope; no thread is waited on. The check in `verify` pins that, so if
      upstream ever joins a startup thread the run stops here.

    Read-ahead, the lossless/source probe and the sources are deliberately left
    alone.
    """
    # ── the music video: never looked up, never resolved, never drawn ───
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/playback/video/"
                           "MusicVideoResolver.kt")
    s = read(p)
    s = _stub_body(s, (
        "    suspend fun resolveMusicVideo(\n"
        "        songId: String,\n"
        "        title: String,\n"
        "        artists: List<String>,\n"
        "        durationSec: Int?,\n"
        "    ): ResolvedMusicVideoCounterpart? ="), "null",
                   "MusicVideoResolver.resolveMusicVideo")
    write(p, s)
    log("video", "MusicVideoResolver answers null without a /next lookup: no track is matched "
                 "to a music video")

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/player/video/"
                           "TrackVideoResolver.kt")
    s = read(p)
    s = _stub_body(s, (
        "internal fun rememberResolvedTrackVideo(\n"
        "    state: PlayerUiState,\n"
        "    forceTrackEnabled: Boolean = false,\n"
        "): ResolvedTrackVideo"), "return ResolvedTrackVideo()",
                   "rememberResolvedTrackVideo")
    write(p, s)
    prune_unused_imports(p)
    log("video", "rememberResolvedTrackVideo returns an empty state: no video stream is resolved "
                 "and no track offers a video surface or toggle")

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/playback/video/"
                           "YouTubeVideoSession.kt")
    s = read(p)
    s = _stub_body(s, "    fun load(streams: VideoStreams, quality: VideoQuality, autoCap: Int, "
                      "startMs: Long)", "return", "YouTubeVideoSession.load")
    write(p, s)
    log("video", "YouTubeVideoSession.load is a no-op: no second ExoPlayer is built for a video "
                 "and no video surface is prepared")

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/playback/video/"
                           "YouTubeVideoModeState.kt")
    s = read(p)
    s = _stub_body(s, "    fun enterFullscreen()", "", "YouTubeVideoModeState.enterFullscreen")
    write(p, s)
    log("video", "video mode no longer opens: no fullscreen video surface is shown")

    # ── the animated cover: off, and its cache never opened ─────────────
    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/utils/DataStore.kt")
    s = read(p)
    s = _swap_text(s, (
        "fun <T> rememberPreference(\n"
        "    key: Preferences.Key<T>,\n"
        "    defaultValue: T,\n"
        "): MutableState<T> {\n"
        "    if (LocalInspectionMode.current) {\n"), (
        "fun <T> rememberPreference(\n"
        "    key: Preferences.Key<T>,\n"
        "    defaultValue: T,\n"
        "): MutableState<T> {\n"
        "    // The animated cover (Canvas) is a looping video: looked up, downloaded and\n"
        "    // decoded for every track, then drawn on a second ExoPlayer. It is off for\n"
        "    // good — the switch that turns it on reads false and cannot be written, so\n"
        "    // no clip is fetched and none is played.\n"
        "    if (key.name == re.muwmix.yuma.constants.ArchiveTuneCanvasKey.name) {\n"
        "        return remember(key) {\n"
        "            object : MutableState<T> {\n"
        "                override var value: T\n"
        "                    get() = false as T\n"
        "                    set(_) {}\n"
        "\n"
        "                override fun component1() = value\n"
        "\n"
        "                override fun component2(): (T) -> Unit = { value = it }\n"
        "            }\n"
        "        }\n"
        "    }\n"
        "    if (LocalInspectionMode.current) {\n"), "rememberPreference canvas key")
    write(p, s)
    log("canvas", "animated canvas forced off at the source: the switch reads false and cannot be "
                  "turned back on, so no clip is looked up or drawn")

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/player/"
                           "CanvasArtworkPlaybackCache.kt")
    s = read(p)
    s = _stub_body(s, "    fun init(context: Context)", "", "CanvasArtworkPlaybackCache.init")
    write(p, s)
    log("canvas", "CanvasArtworkPlaybackCache.init is a no-op: its disk index is never opened at "
                  "launch, and a lookup finds no directory to read")

    p = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/App.kt")
    s = read(p)
    s = _drop_lines(s, "CanvasArtworkPlaybackCache.init(this)", "canvas cache init call")
    write(p, s)
    prune_unused_imports(p)
    log("launch", "the canvas cache is not opened at launch")


def verify(root):
    ok, bad = [], []

    def check(name, cond, detail=""):
        (ok if cond else bad).append(name + (f" - {detail}" if detail and not cond else ""))

    g = read(os.path.join(root, "app/build.gradle.kts"))
    check("applicationId is com.broda.yuma", f'applicationId = "{APP_ID}"' in g)
    check("no flavour dimension", "flavorDimensions" not in g and not re.search(r"productFlavors\s*\{", g))
    check("single arm64 abi filter", 'abiFilters += listOf("arm64-v8a")' in g)
    check("flavour fields kept", '"DISTRIBUTION"' in g and '"DEVICE"' in g and '"ARCHITECTURE"' in g)
    bad_routes = []
    for base, _, fs in os.walk(root):
        for f in fs:
            if f.endswith(".kt"):
                t = read(os.path.join(base, f))
                if 'navigate("settings/ai_integration")' in t or 'navigate("settings/music_together")' in t:
                    bad_routes.append(f)
    check("no route into AI or Together", not bad_routes, str(bad_routes[:3]))
    check("no flavour-scoped dependencies",
          not re.search(r'\bgms(?:Implementation|Api|CompileOnly)\b', g))

    for d in ("app/src/gms", "app/src/foss", "app/src/tv"):
        check(f"{d} removed", not os.path.isdir(os.path.join(root, d)))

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
    check("only arm64 native libs", abis <= {"arm64-v8a"}, str(sorted(abis)))
    check("english-only resources", not locales, str(locales[:4]))
    check("no ldpi/mdpi buckets", not buckets, str(buckets[:4]))

    wf = os.path.join(root, ".github/workflows")
    check("build-yuma.yml present", os.path.exists(os.path.join(wf, "build-yuma.yml")))

    # an import whose symbol is gone is a hard Kotlin error
    bodies = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if f.endswith(".kt"):
                t = read(os.path.join(base, f))
                bodies.append("\n".join(l for l in t.splitlines()
                                        if not l.lstrip().startswith("import ")))
    dangling = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith(".kt"):
                continue
            for line in read(os.path.join(base, f)).splitlines():
                m = re.match(r"import\s+([\w.]+)$", line.strip())
                if not m:
                    continue
                full = m.group(1)
                if not full.startswith(("re.muwmix.yuma", "com.muwmx")):
                    continue
                name = full.rsplit(".", 1)[-1]
                if not any(re.search(r"\b" + re.escape(name) + r"\b", b) for b in bodies):
                    dangling.append(f"{f}:{name}")
    check("no dangling imports", not dangling, str(dangling[:4]))

    # music recognition: package, screens, module, tile, shortcut, deep link
    rec_hits = []
    for base, _, fs in os.walk(root):
        if "/.git" in base:
            continue
        for f in fs:
            if not f.endswith((".kt", ".xml")):
                continue
            p2 = os.path.join(base, f)
            t = read(p2)
            for sym in ("musicrecognition", "MusicRecognitionRoute", "MusicRecognitionScreen",
                        "ACTION_MUSIC_RECOGNITION", "openMusicRecognition",
                        "launchMusicRecognitionFromShortcut", "shazamkit",
                        "shortcut_music_recognition"):
                if sym in t:
                    rec_hits.append(f"{os.path.relpath(p2, root)}:{sym}")
    check("no recognition screen, route or package left", not rec_hits, str(rec_hits[:4]))
    check("recognition package deleted",
          not os.path.isdir(os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/musicrecognition"))
          and not os.path.isdir(os.path.join(
              root, "app/src/main/kotlin/re/muwmix/yuma/ui/screens/musicrecognition")))
    check("no shazamkit module",
          not os.path.isdir(os.path.join(root, "shazamkit"))
          and "shazamkit" not in read(os.path.join(root, "settings.gradle.kts")))
    man = read(os.path.join(root, "app/src/main/AndroidManifest.xml"))
    check("manifest has no recognition tile or microphone permission",
          ".musicrecognition." not in man and "RECORD_AUDIO" not in man)
    sc = os.path.join(root, "app/src/main/res/xml-v25/shortcuts.xml")
    check("no recognition launcher shortcut",
          os.path.exists(sc) and "music_recognition" not in read(sc))
    ob = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/onboarding/OnboardingRepository.kt")
    if os.path.exists(ob):
        check("onboarding asks for no microphone permission",
              "OnboardingPermissionId.MICROPHONE" not in read(ob))

    # nothing warms a WebView or the network up at launch
    app_kt = read(os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/App.kt"))
    warmups = [c for c in ("preWarm(", "InetAddress", "searchSuggestions", "WebView")
               if c in app_kt]
    check("no network work at launch", not warmups, str(warmups))
    bg = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/utils/potoken/BotGuardTokenGenerator.kt")
    if os.path.exists(bg):
        t = read(bg)
        check("BotGuardTokenGenerator.initialize is inert",
              "fun initialize(context: Context) {\n        appContext = context.applicationContext"
              in t and "WebView(" not in t.split("fun initialize(")[1][:200])

    # songs only: no music video is matched, resolved, drawn or offered
    mvr = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/playback/video/"
                             "MusicVideoResolver.kt")
    if os.path.exists(mvr):
        t = read(mvr)
        check("no track is matched to a music video",
              ": ResolvedMusicVideoCounterpart? = null" in t
              and "/next" not in t.split("resolveUncoalesced(")[0])
    tvr = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/player/video/"
                             "TrackVideoResolver.kt")
    if os.path.exists(tvr):
        t = read(tvr)
        check("no video stream is resolved for a track",
              "): ResolvedTrackVideo { return ResolvedTrackVideo() }" in t
              and "resolveYouTubeVideoStreams" not in t)
    yvs = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/playback/video/"
                             "YouTubeVideoSession.kt")
    if os.path.exists(yvs):
        t = read(yvs)
        check("the video session builds no player",
              "fun load(streams: VideoStreams, quality: VideoQuality, autoCap: Int, "
              "startMs: Long) { return }" in t
              and "fun buildPlayer()" in t and "ExoPlayer.Builder" not in t.split("fun load(")[1][:400])
    vms = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/playback/video/"
                             "YouTubeVideoModeState.kt")
    if os.path.exists(vms):
        check("video mode never opens",
              "fun enterFullscreen() {  }" in read(vms))

    # the animated cover is a looping video: off, and its cache never opened
    ds = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/utils/DataStore.kt")
    if os.path.exists(ds):
        t = read(ds)
        check("the animated canvas is forced off",
              "if (key.name == re.muwmix.yuma.constants.ArchiveTuneCanvasKey.name) {" in t
              and "get() = false as T" in t and "set(_) {}" in t)
    cc = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/ui/player/"
                            "CanvasArtworkPlaybackCache.kt")
    if os.path.exists(cc):
        t = read(cc)
        check("the canvas cache is never opened",
              "fun init(context: Context) {  }" in t
              and "loadFromDisk()" not in t.split("fun init(")[1][:80])
    app_kt = os.path.join(root, "app/src/main/kotlin/re/muwmix/yuma/App.kt")
    if os.path.exists(app_kt):
        t = read(app_kt)
        check("launch does not open the canvas cache",
              "CanvasArtworkPlaybackCache.init(" not in t)
        # launch: nothing is waited on before the first frame
        on_create = t.split("override fun onCreate()")[-1].split("override fun onTrimMemory")[0]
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
    for fn in (strip_settings, strip_app_gradle, promote_foss_sourceset, disable_ai_and_together,
               delete_ai_and_together, patch_ai_call_sites, strip_music_recognition,
               neutralise_launch_work, strip_play_lag,
               strip_foreign_abis, strip_resources, filter_locales,
               optimise_images, subset_fonts, install_workflow):
        fn(root)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["all", "fetch", "strip", "verify"])
    ap.add_argument("--ref", default=None)
    ap.add_argument("--dest", default="yuma-lite")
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
