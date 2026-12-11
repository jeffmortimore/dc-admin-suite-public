"""
Dependency checking.

Every module declares the pip packages it needs in its MANIFEST
("requires": ["selenium", "beautifulsoup4", ...]). The shell aggregates the
requirements of ALL currently installed modules — re-scanning module files
each time, so newly added or edited modules are always accounted for — and
verifies each package is importable in the current Python environment.

Modules may also name programs that are not pip packages in
MANIFEST["tools"] (shell 1.14.0): Java, veraPDF, Tesseract, Ghostscript.
Each is found and asked its version by the DC-TOOLS block below, which
those modules carry verbatim. Programs are optional: an absent one is
listed with what to do, and never makes the check fail.
"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys

# pip install name  →  import name (only entries that differ need a mapping)
IMPORT_NAME_MAP = {
    "beautifulsoup4": "bs4",
    "pymupdf": "fitz",
    "python-docx": "docx",
    "python-pptx": "pptx",
    "webdriver-manager": "webdriver_manager",
    "google-api-python-client": "googleapiclient",
    "google-auth-oauthlib": "google_auth_oauthlib",
    "pillow": "PIL",
    "pyyaml": "yaml",
    "python-dateutil": "dateutil",
    "attrs": "attr",
}


def import_name_for(pip_name: str) -> str:
    key = pip_name.strip().lower()
    return IMPORT_NAME_MAP.get(key, key.replace("-", "_"))


def is_installed(pip_name: str) -> bool:
    try:
        return importlib.util.find_spec(import_name_for(pip_name)) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


# ---------------------------------------------------------------------------
# chromedriver — an external binary, not a pip package, and the one piece of
# the toolchain that goes stale on its own, because Chrome updates itself.
#
# Selenium 4.6+ ships Selenium Manager, which fetches a driver matching the
# installed browser on demand. A chromedriver sitting on PATH SHADOWS that,
# so the suite keeps using a binary that was correct when it was installed
# and refuses the browser some weeks later with SessionNotCreatedException.
# Selenium's own advice, printed in that very failure, is to remove the
# hand-installed driver.
#
# So the healthy state here is ABSENT. This check therefore says nothing
# when it finds nothing, warns when it finds a driver whose major version
# matches (correct today, stale at the next Chrome update), and calls it a
# problem when the majors already disagree.
# ---------------------------------------------------------------------------
_CD_VERSION_RE = re.compile(r"(\d+(?:\.\d+)+)")


def _major(version: str) -> str:
    """The leading version component, or "" when there isn't one."""
    m = re.match(r"\s*(\d+)", version or "")
    return m.group(1) if m else ""


def browser_major(browser: str) -> str:
    """Major version from a DevTools Browser string ('Chrome/141.0.7390.54')."""
    m = _CD_VERSION_RE.search(browser or "")
    return _major(m.group(1)) if m else ""


def chromedriver_on_path(timeout: float = 10.0) -> dict:
    """Locate a chromedriver on PATH and ask it its version.

    Returns {"present", "path", "version", "major", "error"}. A driver that
    is present but will not answer --version is reported as present WITH an
    error, never as absent: absent is the healthy state here, and it must
    not be claimed on the strength of a subprocess call that failed.
    """
    info = {"present": False, "path": "", "version": "", "major": "",
            "error": ""}
    found = shutil.which("chromedriver")
    if not found:
        return info
    info["present"] = True
    info["path"] = found
    try:
        proc = subprocess.run([found, "--version"], capture_output=True,
                              text=True, timeout=timeout)
        text = (proc.stdout or "") + (proc.stderr or "")
        m = _CD_VERSION_RE.search(text)
        if m:
            info["version"] = m.group(1)
            info["major"] = _major(m.group(1))
        else:
            lines = [ln for ln in text.strip().splitlines() if ln.strip()]
            info["error"] = (lines[0][:200] if lines
                             else "it printed no version")
    except (OSError, subprocess.SubprocessError) as e:
        info["error"] = "{}: {}".format(e.__class__.__name__, e)
    return info


def chromedriver_advice(info: dict, browser: str = "") -> list:
    """Troubleshooting lines about a chromedriver on PATH. [] when healthy."""
    if not info.get("present"):
        return []                      # the healthy state — say nothing
    where = info.get("path") or "chromedriver"
    remove = ("Remove it (or take its folder off your PATH) and let Selenium "
              "Manager fetch a driver matching whatever Chrome is installed. "
              "That is Selenium's own advice, and it keeps working when "
              "Chrome updates itself.")
    if info.get("error"):
        return ["A chromedriver is on your PATH at {} but would not report "
                "its version ({}).".format(where, info["error"]), remove]
    bmaj = browser_major(browser)
    cmaj = info.get("major", "")
    if bmaj and cmaj and bmaj != cmaj:
        return ["The chromedriver on your PATH is version {} but Chrome is "
                "version {}. Modules will fail to attach."
                .format(info["version"], bmaj), remove]
    return ["A chromedriver (version {}) is on your PATH at {}. It matches "
            "Chrome today, but it shadows Selenium Manager, so modules will "
            "start failing the next time Chrome updates itself."
            .format(info.get("version") or "unknown", where), remove]


# ---- DC-TOOLS 1 ------------------------------------------------------------
# Programs a module runs that are not pip packages (Java, veraPDF,
# Tesseract, Ghostscript): where each is and what version it says it is.
# The shell's dependency check and every module that names programs in
# MANIFEST["tools"] carry this block verbatim; _verify_pages.py holds the
# copies to one text and drives each alike. Standard library only (os, re,
# shutil, subprocess, sys). Every program is optional: an absent one is a
# result, never an error, and the module that uses it says what it cannot
# do without it. A program found that will not answer is reported as found
# WITH an error, never as absent.
TOOL_NAMES = ("java", "verapdf", "tesseract", "ghostscript")
TOOL_TIMEOUT = 30            # seconds; veraPDF starts a Java VM to answer
TOOL_JAVA_MIN = 11           # what veraPDF has been said to need since 1.13.0
_TOOL_ON_PATH = {"java": ("java",), "verapdf": ("verapdf", "verapdf.bat"),
                 "tesseract": ("tesseract",),
                 "ghostscript": ("gs", "gswin64c", "gswin32c")}
_TOOL_NEED_PATH = ("tesseract", "ghostscript")   # ocrmypdf finds them there
_TOOL_DOTTED_RE = re.compile(r"\d+(?:\.\d+)+")
_TOOL_BAT_UNSAFE = set('&|<>^%"')


def _tool_runnable(path):
    """A file this computer can run: .bat/.cmd/.exe by name, else the x bit."""
    if not path or not os.path.isfile(path):
        return False
    if path.lower().endswith((".bat", ".cmd", ".exe")):
        return True
    return os.access(path, os.X_OK)


def _tool_numbers(text):
    """The integers in a string, for ordering version folders."""
    return [int(n) for n in re.findall(r"\d+", text or "")]


def tool_places(name, env=None, home=None, windows=None):
    """Where an installer puts NAME without adding it to PATH, in order.
    tool_find() searches PATH first and these after."""
    env = os.environ if env is None else env
    home = os.path.expanduser("~") if home is None else home
    windows = sys.platform.startswith("win") if windows is None else windows
    places = []
    if name == "java":
        java_home = (env.get("JAVA_HOME") or "").strip()
        if java_home:
            places.append(os.path.join(java_home, "bin",
                                       "java.exe" if windows else "java"))
    elif name == "verapdf":
        places += [os.path.join(home, "verapdf", "verapdf.bat"),
                   os.path.join(home, "verapdf", "verapdf")]
    elif name == "tesseract":
        if windows:
            for base in (env.get("ProgramFiles") or r"C:\Program Files",
                         env.get("ProgramFiles(x86)")
                         or r"C:\Program Files (x86)"):
                places.append(os.path.join(base, "Tesseract-OCR",
                                           "tesseract.exe"))
        else:
            places += ["/opt/homebrew/bin/tesseract",
                       "/usr/local/bin/tesseract"]
    elif name == "ghostscript":
        if windows:
            base = os.path.join(env.get("ProgramFiles")
                                or r"C:\Program Files", "gs")
            try:
                folders = os.listdir(base)
            except OSError:
                folders = []
            for folder in sorted(folders, key=_tool_numbers, reverse=True):
                for exe in ("gswin64c.exe", "gswin32c.exe"):
                    places.append(os.path.join(base, folder, "bin", exe))
        else:
            places += ["/opt/homebrew/bin/gs", "/usr/local/bin/gs"]
    return places


def tool_find(name, env=None, home=None, windows=None, which=None):
    """(path, on_path) for NAME, or ("", False). For veraPDF, $DC_VERAPDF
    comes first, as the OCR toolkit has always read it."""
    env = os.environ if env is None else env
    which = shutil.which if which is None else which
    if name == "verapdf":
        named = (env.get("DC_VERAPDF") or "").strip()
        if named and _tool_runnable(named):
            return named, False
    for exe in _TOOL_ON_PATH.get(name, ()):
        found = which(exe)
        if found and _tool_runnable(found):
            return found, True
    for place in tool_places(name, env, home, windows):
        if _tool_runnable(place):
            return place, False
    return "", False


def tool_version(name, text):
    """The version a program printed, or "". Java's is the quoted one."""
    text = text or ""
    if name == "java":
        m = re.search(r'version "([^"]+)"', text)
        if m:
            return m.group(1)
    m = _TOOL_DOTTED_RE.search(text)
    return m.group(0) if m else ""


def tool_major(name, version):
    """The major version as an int, or None. Java's "1.8.0_381" is 8."""
    nums = _tool_numbers(version)
    if not nums:
        return None
    if name == "java" and nums[0] == 1 and len(nums) > 1:
        return nums[1]
    return nums[0]


def tool_check(name, env=None, home=None, windows=None, which=None,
               run=None):
    """One program: {"name", "present", "path", "on_path", "version",
    "major", "error"}."""
    info = {"name": name, "present": False, "path": "", "on_path": False,
            "version": "", "major": None, "error": ""}
    if name not in TOOL_NAMES:
        info["error"] = "not a program this copy knows how to find"
        return info
    path, on_path = tool_find(name, env, home, windows, which)
    if not path:
        return info
    info.update(present=True, path=path, on_path=on_path)
    if (path.lower().endswith((".bat", ".cmd"))
            and _TOOL_BAT_UNSAFE & set(path)):
        info["error"] = ("not asked its version: its path holds a character "
                         "a Windows batch file would read as a command")
        return info
    run = subprocess.run if run is None else run
    args = [path, "-version" if name == "java" else "--version"]
    try:
        proc = run(args, capture_output=True, text=True, errors="replace",
                   timeout=TOOL_TIMEOUT)
    except subprocess.TimeoutExpired:
        info["error"] = "did not answer within {} s".format(TOOL_TIMEOUT)
        return info
    except (OSError, subprocess.SubprocessError) as e:
        info["error"] = "could not be started ({})".format(
            e.__class__.__name__)
        return info
    text = (proc.stdout or "") + "\n" + (proc.stderr or "")
    version = tool_version(name, text)
    if version:
        info["version"] = version
        info["major"] = tool_major(name, version)
    else:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        info["error"] = ("printed no version: " + lines[0][:160]
                         if lines else "printed nothing when asked its "
                                       "version")
    return info


def tool_problem(info):
    """Why a program that was found cannot be used as it is, or ""."""
    if not info.get("present"):
        return ""
    if info.get("error"):
        return info["error"]
    if (info.get("name") == "java" and info.get("major") is not None
            and info["major"] < TOOL_JAVA_MIN):
        return "Java {} is older than {}, which veraPDF needs".format(
            info.get("version"), TOOL_JAVA_MIN)
    if info.get("name") in _TOOL_NEED_PATH and not info.get("on_path"):
        return ("found at {}, but not on PATH, where the OCR toolkit looks "
                "for it".format(info.get("path")))
    return ""


def tool_advice(info, windows=None, home=None):
    """What to do about one program, as [(text, command)], the command ""
    when a step has none. [] when it was found and can be used."""
    windows = sys.platform.startswith("win") if windows is None else windows
    home = os.path.expanduser("~") if home is None else home
    name = info.get("name")
    if info.get("present") and not tool_problem(info):
        return []
    shell = "PowerShell" if windows else "Terminal"
    new_window = ("Then open a new {} window, so the new PATH is read, and "
                  "start the suite from it.".format(shell), "")
    out = []
    if (name in _TOOL_NEED_PATH and info.get("present")
            and not info.get("error") and not info.get("on_path")):
        folder = os.path.dirname(info.get("path") or "")
        if windows:
            out.append(("Add its folder to your PATH, in PowerShell:",
                        '[Environment]::SetEnvironmentVariable("Path", '
                        '[Environment]::GetEnvironmentVariable("Path", '
                        '"User") + ";' + folder + '", "User")'))
        else:
            out.append(("Add its folder to your PATH, in Terminal:",
                        "echo 'export PATH=\"" + folder + ":$PATH\"' >> "
                        "~/.zprofile"))
        out.append(new_window)
        return out
    if name == "java":
        if (not windows and info.get("path") == "/usr/bin/java"
                and info.get("error")):
            out.append(("On macOS, /usr/bin/java is there even when no Java "
                        "runtime is installed.", ""))
        if windows:
            out.append(("Install a Java runtime, {} or later, in PowerShell:"
                        .format(TOOL_JAVA_MIN),
                        "winget install -e --id EclipseAdoptium.Temurin.21.JRE"))
            out.append(new_window)
        else:
            out.append(("Install a Java runtime, {} or later: Eclipse "
                        "Temurin's macOS installer (.pkg) from adoptium.net."
                        .format(TOOL_JAVA_MIN), ""))
    elif name == "verapdf":
        folder = os.path.join(home, "verapdf")
        out.append(("veraPDF checks each PDF against PDF/UA. Download its "
                    "installer from verapdf.org/software and install it into "
                    "{}, or set DC_VERAPDF to its launcher. It needs Java {} "
                    "or later.".format(folder, TOOL_JAVA_MIN), ""))
        if windows:
            out.append(("Check it in PowerShell:", '& "' + os.path.join(
                folder, "verapdf.bat") + '" --version'))
        else:
            out.append(("Check it in Terminal:",
                        "~/verapdf/verapdf --version"))
    elif name in ("tesseract", "ghostscript"):
        ids = {"tesseract": "UB-Mannheim.TesseractOCR",
               "ghostscript": "ArtifexSoftware.Ghostscript"}
        if windows:
            out.append(("Install it in PowerShell:",
                        "winget install -e --id " + ids[name]))
            out.append(new_window)
            out.append(("If the check then finds it but not on PATH, it says "
                        "how to add it.", ""))
        else:
            out.append(("Install it in Terminal:", "brew install " + (
                "tesseract" if name == "tesseract" else "ghostscript")))
    return out
# ---- /DC-TOOLS -------------------------------------------------------------


def run_check(modules: list, browser: str = "") -> dict:
    """
    Aggregate and check dependencies across a fresh module scan.

    `modules` is the list returned by module_registry.scan_modules().
    `browser` is the DevTools Browser string when the caller has one, so a
    chromedriver on PATH can be compared against the browser it will drive.
    Returns a dict the UI renders directly.
    """
    # Aggregate: package → sorted list of module names that need it
    needed = {}
    for mod in modules:
        if mod.get("error"):
            continue  # unparseable modules are reported by the module scan
        for pkg in mod.get("requires", []):
            needed.setdefault(pkg.strip(), set()).add(mod["name"])

    deps = []
    missing = []
    for pkg in sorted(needed, key=str.lower):
        ok = is_installed(pkg)
        deps.append({
            "package": pkg,
            "import_name": import_name_for(pkg),
            "ok": ok,
            "needed_by": sorted(needed[pkg]),
        })
        if not ok:
            missing.append(pkg)

    # chromedriver is an external binary, not a pip package, so it gets its
    # own key rather than a row in `deps`. Its ABSENCE is the healthy state,
    # so it never lands in `missing` and never makes all_ok false — it would
    # otherwise report a correctly configured machine as broken.
    driver = chromedriver_on_path()
    driver_advice = chromedriver_advice(driver, browser)

    # Programs (DC-TOOLS): program -> modules that name it. Optional, so
    # they never land in `missing` and never make all_ok false; a module
    # that names one says what it cannot do without it.
    wanted = {}
    for mod in modules:
        if mod.get("error"):
            continue
        for name in mod.get("tools", []):
            wanted.setdefault(name.strip(), set()).add(mod["name"])
    order = {n: i for i, n in enumerate(TOOL_NAMES)}
    tools = []
    for name in sorted(wanted, key=lambda n: (order.get(n, len(order)), n)):
        info = tool_check(name)
        row = dict(info)
        row["needed_by"] = sorted(wanted[name])
        row["problem"] = tool_problem(info)
        row["advice"] = [{"text": t, "cmd": c}
                         for t, c in tool_advice(info)]
        tools.append(row)

    advice = []
    if missing:
        advice = [
            "Install the missing package(s) with:",
            "{} -m pip install {}".format(
                "python" if sys.platform.startswith("win") else "python3",
                " ".join(missing),
            ),
            "If you have multiple Python installations, run the command with "
            "the same Python that launched this suite ({}).".format(
                sys.executable
            ),
            "On macOS, if pip reports an 'externally managed environment', "
            "add:  --user   (or use a virtual environment).",
            "After installing, click “Check dependencies” again — no "
            "restart needed.",
        ]

    return {
        "all_ok": not missing,
        "chromedriver": driver,
        "chromedriver_advice": driver_advice,
        "tools": tools,
        "tools_ok": all(t["present"] and not t["problem"]
                        for t in tools),
        "module_count": len([m for m in modules if not m.get("error")]),
        "deps": deps,
        "missing": missing,
        "advice": advice,
        "python": sys.version.split()[0],
    }
