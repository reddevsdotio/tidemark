#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Builds the Play Store graphics into fastlane/metadata/android/<locale>/images/.

1. Runs StoreScreenshotTest (Robolectric) to render the raw app screens, the 512 px icon and
   the bare waves, with the static Shoreline theme and sample data.
2. Frames each screen with a caption, and draws the 1024 x 500 feature graphic, as HTML pages
   rendered by a headless Chrome.
3. With --push <version>, sends the raw renders to the Capture Intake store pass
   <version>/android/store, then the composed images to the finished pass
   <version>/android/finished, each screenshot naming the renders it was built from.

Usage: scripts/build-store-graphics.py [--skip-gradle] [--push <version>]

Needs JDK 17 and the Android SDK, like the build, plus Chrome or Chromium. Set CHROME to the
browser binary if it isn't found on PATH. --push also needs the intake CLI (0.9.0 or later) on
PATH, with CAPTURE_INTAKE_URL and a token that can write to the tidemark project.
"""

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "build" / "store-graphics"
FONT = ROOT / "app" / "src" / "main" / "res" / "font" / "manrope.ttf"
METADATA = ROOT / "fastlane" / "metadata" / "android"
# The Capture Intake definitions, named by intake.config.json. Slot file names match the
# render names in SCREENS and the fastlane image names.
DEFINITIONS = ROOT / "fastlane" / "intake-definitions.json"
INTAKE_PLATFORM = "android"
INTAKE_MIN_VERSION = (0, 9, 0)
# Capture Intake refuses the same file twice in one pass, and the icon is one file for every
# locale, so it goes to the finished pass in this language only.
ICON_LANGUAGE = "en"

# Shoreline palette (app/src/main/java/io/reddevs/tidemark/ui/theme/Theme.kt).
SAND = "#F5F3EE"
DEEP_TEAL = "#123F45"
TEAL = "#1F6670"
FOAM = "#F5EBD8"

LOCALES = {
    "en-US": {
        "raw": "en",
        "tagline": "Your Health Connect data. Offline and read-only.",
        "captions": [
            "Your day at a glance",
            "Every stage of last night's sleep",
            "Trends by day, week, month and year",
            "Resting heart rate, with each day's range",
            "Browse every record, by app",
            "Every field, formatted and raw",
            "Light or dark, always offline",
        ],
    },
    "fr-FR": {
        "raw": "fr",
        "tagline": "Vos données Connexion Santé. Hors ligne, en lecture seule.",
        "captions": [
            "Votre journée en un coup d’œil",
            "Chaque phase de votre nuit",
            "Tendances par jour, semaine, mois et année",
            "Fréquence cardiaque au repos et écarts du jour",
            "Tous vos enregistrements, par application",
            "Chaque champ, formaté et brut",
            "Clair ou sombre, toujours hors ligne",
        ],
    },
}

SCREENS = [
    "1-dashboard",
    "2-sleep-day",
    "3-steps-month",
    "4-resting-heart-rate-month",
    "5-exercise-list",
    "6-exercise-detail",
    "7-dashboard-dark",
]

STYLE = f"""
@font-face {{ font-family: Manrope; src: url("{FONT.as_uri()}"); font-weight: 200 800; }}
* {{ margin: 0; box-sizing: border-box; }}
html, body {{ overflow: hidden; }}
body {{ font-family: Manrope, sans-serif; -webkit-font-smoothing: antialiased; }}
"""

SCREENSHOT = """<!doctype html>
<html><head><meta charset="utf-8"><style>{style}
body {{ width: 1080px; height: 1920px; background: {sand}; position: relative; }}
h1 {{ position: absolute; top: 96px; left: 90px; right: 90px; text-align: center;
     font-size: 64px; line-height: 1.2; font-weight: 700; color: {deep}; letter-spacing: -0.5px;
     text-wrap: balance; }}
.rule {{ position: absolute; top: 300px; left: 390px; width: 300px; height: 14px;
        border-top: 3px solid {teal}; border-bottom: 3px solid {teal}; opacity: .35; }}
.phone {{ position: absolute; top: 360px; left: 120px; width: 840px; height: 1700px;
         padding: 14px; border-radius: 64px; background: #1B2B2D;
         box-shadow: 0 24px 60px rgba(18, 63, 69, .18); }}
.phone img {{ display: block; width: 812px; border-radius: 52px; }}
</style></head><body>
<h1>{caption}</h1>
<div class="rule"></div>
<div class="phone"><img src="{screen}"></div>
</body></html>
"""

FEATURE = """<!doctype html>
<html><head><meta charset="utf-8"><style>{style}
body {{ width: 1024px; height: 500px; background: {teal}; position: relative; overflow: hidden; }}
img {{ position: absolute; top: -60px; right: -40px; width: 620px; opacity: .95; }}
.text {{ position: absolute; left: 72px; top: 0; bottom: 0; width: 470px;
        display: flex; flex-direction: column; justify-content: center; }}
h1 {{ font-size: 96px; font-weight: 800; color: {foam}; letter-spacing: -2px; }}
p {{ margin-top: 18px; font-size: 30px; line-height: 1.3; font-weight: 500; color: #CFE6E8; }}
</style></head><body>
<img src="{waves}">
<div class="text"><h1>Tidemark</h1><p>{tagline}</p></div>
</body></html>
"""


def find_chrome() -> str:
    candidates = [os.environ.get("CHROME")]
    candidates += [shutil.which(name) for name in ("chromium", "chromium-browser", "google-chrome", "chrome-headless-shell")]
    candidates += [str(p) for p in sorted(Path.home().glob(".cache/ms-playwright/chromium_headless_shell-*/chrome-headless-shell-linux64/chrome-headless-shell"))]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    sys.exit("build-store-graphics: no Chrome found; set CHROME to its binary")


def render(chrome: str, page: str, size: tuple[int, int], target: Path, workdir: Path) -> None:
    source = workdir / (target.stem + ".html")
    source.write_text(page, encoding="utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [chrome, "--headless", "--no-sandbox", "--hide-scrollbars", "--allow-file-access-from-files",
         "--force-device-scale-factor=1", f"--window-size={size[0]},{size[1]}",
         "--virtual-time-budget=5000", f"--screenshot={target}", source.as_uri()],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if not target.is_file():
        sys.exit(f"build-store-graphics: Chrome wrote no {target}")


def pass_version(value: str) -> str:
    """A Capture Intake pass version for a release: 1.0 or 1.0.1."""
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", value):
        raise argparse.ArgumentTypeError(f"expected a version such as 1.0.1, got {value!r}")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--skip-gradle", action="store_true", help="reuse the screens already in build/store-graphics")
    parser.add_argument("--push", metavar="VERSION", type=pass_version,
                        help="after building, push the renders and the composed images to Capture Intake "
                             "(passes VERSION/android/store and VERSION/android/finished)")
    return parser.parse_args(argv)


def intake(*args: str, capture: bool = False) -> subprocess.CompletedProcess:
    """Runs the intake CLI from the repository root, where it finds intake.config.json."""
    return subprocess.run(["intake", *args], check=False, cwd=ROOT, text=True,
                          stdout=subprocess.PIPE if capture else None,
                          stderr=subprocess.PIPE if capture else None)


def check_intake() -> None:
    """Stops unless the intake CLI is on PATH, at INTAKE_MIN_VERSION or later, and reaches the server."""
    if shutil.which("intake") is None:
        sys.exit("build-store-graphics: --push needs the intake CLI on PATH (Capture Intake 0.9.0 or later)")
    result = intake("--version", capture=True)
    found = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout or "")
    if result.returncode != 0 or not found:
        sys.exit(f"build-store-graphics: intake --version failed: {(result.stderr or result.stdout).strip()}")
    if tuple(int(part) for part in found.groups()) < INTAKE_MIN_VERSION:
        minimum = ".".join(str(part) for part in INTAKE_MIN_VERSION)
        sys.exit(f"build-store-graphics: intake {found.group(0)} is too old; --push needs {minimum} or later")
    result = intake("status", "--json", capture=True)
    if result.returncode != 0:
        sys.exit(f"build-store-graphics: intake status failed, so nothing can be pushed: {result.stderr.strip()}")


def load_slots() -> tuple[dict[str, str], dict[str, str]]:
    """Maps each render name in SCREENS to its store slot, and each fastlane image name to its finished slot.

    The finished slots of the screenshots are found through their sources, so a screenshot always
    lands next to the render it was built from.
    """
    document = json.loads(DEFINITIONS.read_text(encoding="utf-8"))

    def entry(kind: str) -> dict:
        for candidate in document["passes"]:
            if candidate["kind"] == kind and candidate["platform"] == INTAKE_PLATFORM and "appliesTo" not in candidate:
                return candidate
        sys.exit(f"build-store-graphics: {DEFINITIONS.name} has no {kind}/{INTAKE_PLATFORM} pass")

    store = {slot.get("fileName", slot["slug"]): slot["slug"] for slot in entry("store")["slots"]}
    if sorted(store) != sorted(SCREENS):
        sys.exit(f"build-store-graphics: the store slots of {DEFINITIONS.name} ({', '.join(store)}) "
                 f"don't match SCREENS ({', '.join(SCREENS)})")
    finished: dict[str, str] = {}
    for slot in entry("finished")["slots"]:
        sources = slot.get("sources", {}).get("slots", [])
        if len(sources) == 1 and sources[0] in store.values():
            screen = next(name for name, slug in store.items() if slug == sources[0])
            finished[screen] = slot["slug"]
        else:
            finished[slot.get("fileName", slot["slug"])] = slot["slug"]
    missing = [name for name in [*SCREENS, "featureGraphic", "icon"] if name not in finished]
    if missing:
        sys.exit(f"build-store-graphics: the finished pass of {DEFINITIONS.name} has no slot for {', '.join(missing)}")
    return store, finished


def open_pass(key: str) -> int:
    """Opens the pass unless it is already open; returns its revision. Stops on a closed pass."""
    result = intake("pass", "list", "--all", "--json", capture=True)
    if result.returncode != 0:
        sys.exit(f"build-store-graphics: intake pass list failed: {result.stderr.strip()}")
    revisions = [row for row in json.loads(result.stdout) if row["key"] == key]
    if revisions:
        latest = max(revisions, key=lambda row: row["revision"])
        if latest["state"] != "open":
            sys.exit(f"build-store-graphics: {key} is closed. Open a revision in Capture Intake, "
                     "or push to a new version")
        print(f"{key}: open, revision {latest['revision']}")
        return latest["revision"]
    result = intake("pass", "open", key, "--json", capture=True)
    if result.returncode != 0:
        sys.exit(f"build-store-graphics: intake pass open {key} failed: {result.stderr.strip()}")
    opened = json.loads(result.stdout)
    print(f"{key}: opened, revision {opened['revision']}")
    return opened["revision"]


def push_file(key: str, language: str, slot: str, file: Path, provenance: Path | None = None) -> None:
    """Pushes one file into a slot. Pushing the same file again is a no-op on the server."""
    args = ["push", key, "--language", language, "--slot", slot, str(file)]
    if provenance is not None:
        args += ["--provenance", str(provenance)]
    if intake(*args).returncode != 0:
        sys.exit(f"build-store-graphics: pushing {file.relative_to(ROOT)} to {key} failed. "
                 "Fix the cause, then run again with --skip-gradle --push; files already sent are kept")


def sha256(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()


def push(version: str, built: dict[str, dict]) -> None:
    """Pushes the raw renders to the store pass, then the composed images to the finished pass."""
    store_slots, finished_slots = load_slots()
    store_key = f"{version}/{INTAKE_PLATFORM}/store"
    finished_key = f"{version}/{INTAKE_PLATFORM}/finished"

    store_revision = open_pass(store_key)
    for outputs in built.values():
        for screen, (raw, _shot) in outputs["screens"].items():
            push_file(store_key, outputs["language"], store_slots[screen], raw)

    open_pass(finished_key)
    with tempfile.TemporaryDirectory() as tmp:
        for locale, outputs in built.items():
            language = outputs["language"]
            for screen, (raw, shot) in outputs["screens"].items():
                provenance = Path(tmp) / f"{locale}-{screen}.provenance.json"
                provenance.write_text(json.dumps({
                    "rawPass": store_key,
                    "rawRevision": store_revision,
                    "sources": [{"language": language, "slot": store_slots[screen], "sha256": sha256(raw)}],
                }), encoding="utf-8")
                push_file(finished_key, language, finished_slots[screen], shot, provenance)
            push_file(finished_key, language, finished_slots["featureGraphic"], outputs["featureGraphic"])
            if language == ICON_LANGUAGE:
                push_file(finished_key, language, finished_slots["icon"], outputs["icon"])
    print(f"Pushed to {store_key} and {finished_key}. Review and close the finished pass in Capture Intake.")


def main() -> None:
    args = parse_args()
    # Keeps these lines in order with Gradle's and intake's output when stdout is a pipe.
    sys.stdout.reconfigure(line_buffering=True)
    if args.push:
        check_intake()
        load_slots()

    if not args.skip_gradle:
        if RAW.exists():
            shutil.rmtree(RAW)
        subprocess.run(
            ["./gradlew", ":app:testDebugUnitTest", "--tests", "io.reddevs.tidemark.store.*", "--rerun"],
            cwd=ROOT, check=True, env={**os.environ, "TIDEMARK_STORE_OUT": str(RAW)},
        )

    chrome = find_chrome()
    icon = RAW / "icons" / "icon-512.png"
    waves = RAW / "icons" / "waves-1080.png"
    # Per locale: the Capture Intake language, each screen's render and screenshot, and the
    # feature graphic and icon files.
    built: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        for locale, text in LOCALES.items():
            images = METADATA / locale / "images"
            shots = images / "phoneScreenshots"
            if shots.exists():
                shutil.rmtree(shots)
            screens: dict[str, tuple[Path, Path]] = {}
            for index, (screen, caption) in enumerate(zip(SCREENS, text["captions"]), start=1):
                raw = RAW / "screens" / text["raw"] / f"{screen}.png"
                if not raw.is_file():
                    sys.exit(f"build-store-graphics: missing {raw}")
                page = SCREENSHOT.format(style=STYLE, sand=SAND, deep=DEEP_TEAL, teal=TEAL,
                                         caption=html.escape(caption), screen=raw.as_uri())
                shot = shots / f"{index}_{locale}.png"
                render(chrome, page, (1080, 1920), shot, workdir)
                screens[screen] = (raw, shot)
            page = FEATURE.format(style=STYLE, teal=TEAL, foam=FOAM, waves=waves.as_uri(),
                                  tagline=html.escape(text["tagline"]))
            render(chrome, page, (1024, 500), images / "featureGraphic.png", workdir)
            shutil.copyfile(icon, images / "icon.png")
            built[locale] = {"language": text["raw"], "screens": screens,
                             "featureGraphic": images / "featureGraphic.png", "icon": images / "icon.png"}
            print(f"{locale}: {len(SCREENS)} screenshots, feature graphic, icon -> {images.relative_to(ROOT)}")

    if args.push:
        push(args.push, built)


if __name__ == "__main__":
    main()
