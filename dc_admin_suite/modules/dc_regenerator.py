#!/usr/bin/env python3
"""Structure Regenerator v1.2 — DC Admin Suite module.

Regenerates Digital Commons structures in reverse-hierarchy order — the
deepest structures first (e.g. Level 6), finishing at the shallowest
(Level 2), with an optional platform-root regeneration at the very end.

Workflow (mirrors the UI top to bottom):
  1. Hierarchy source — EITHER load a hierarchy report previously written
     by the Hierarchy Mapping Tool module (DC_Hierarchy_Report_*.xlsx; the module
     scans a folder and lists them newest-first) OR map the hierarchy fresh
     right now (same crawl as the Hierarchy Mapping Tool; the new report workbook
     is written and used for this run).
  2. Scope — regenerate ALL structures in the hierarchy, or check one or
     more "parent" structures in a filterable list; every structure beneath
     a checked parent is included automatically.
  3. Option — also regenerate the platform root (the instance itself,
     context = the base URL) after everything else.
  4. Start — the job sorts the selected structures by hierarchy level and
     regenerates deepest-first via GET …&x_regenerate=1 (no form clicks
     needed; the logged-in debug Chrome session provides auth).

Every run writes a styled Excel run log (order, structure, level, status,
time, regen URL). Stop or a mid-run login redirect still writes a partial
log (_PARTIAL filename suffix).

Adapted from the standalone tkinter "DC_Regenator_Sequenced.py" tool.
Changes for the suite architecture:
  * MANIFEST + --port/--session module contract; branded browser UI.
  * base_url comes from config/session.json — nothing is hard-coded.
  * Attaches to the user's logged-in debug Chrome; NEVER kills, starts,
    or logs into Chrome (no psutil, no subprocess).
  * pandas replaced by openpyxl (suite xlsx conventions).
  * The old tool always re-crawled and regenerated everything; this module
    can reuse an existing hierarchy report and regenerate a chosen subtree.
  * The old "Submit Changes" click before each regeneration is dropped —
    regeneration only needs the GET (per the platform conventions).
  * Background worker + phase state machine; the page polls /api/state.
    Pause/Resume and Stop supported; partial results are never lost.

Run standalone:  python3 modules/dc_regenerator.py --port 8799 \
                     --session config/session.json
Or launch it from the Main Menu.
v1.1 (2026-07) — hardening pass for public distribution:
  * Local HTTP endpoints now reject non-local requests (Host/Origin guard
    against DNS rebinding and cross-site POSTs).
  * Workbook header text color is computed from the branding primary
    (black or white, whichever meets contrast) instead of hard-coded white.

v1.3 (2026-09-04) — identity refactor Step 3: this module no longer
carries an institution. The standalone session fallback (used only when
config/session.json is missing) is now blank rather than one institution's
URL and name, and the branding color fallbacks read the neutral
FALLBACK_BRAND constant. Real values come from the shell, which seeds them
from config/profile.json — see profiles/README.md.
"""

# ---------------------------------------------------------------------------
# MANIFEST — read by the shell with `ast`; keep it a dict of literals.
# ---------------------------------------------------------------------------
MANIFEST = {
    "id": "sequential-regenerator",
    "name": "Structure Regenerator",
    "description": "Regenerate all selected structures in reverse (child-parent) order using a spreadsheet.",
    "version": "1.6.2",
    "requires": ["selenium", "beautifulsoup4", "openpyxl"],
}

import argparse
import glob
import json
import os
import re
import socket
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# ---------------------------------------------------------------------------
# Session context
# ---------------------------------------------------------------------------
DEFAULT_SESSION = Path(__file__).resolve().parent.parent / "config" / "session.json"

REPORT_GLOB = "DC_Hierarchy_Report_*.xlsx"   # what the report scanner lists


# Neutral fallbacks, used ONLY when session.json is missing or unreadable —
# a standalone launch before the shell has ever written one. They are
# deliberately nobody's institution: this install's real identity lives in
# config/settings.json, seeded from config/profile.json (see
# app/settings.py and profiles/README.md). Identity refactor Step 3.
# Duplicated per module rather than imported, per the self-contained-module
# convention; the reference copy is in _template_module.py.
FALLBACK_BRAND = {"primary": "#1F4E79", "accent": "#946B2D",
                  "neutral": "#9AA5AD"}


def load_session(path: Path) -> dict:
    """Load session context, with safe fallbacks so the module always runs."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "base_url": "",
            "chrome": {"host": "127.0.0.1", "port": 9222,
                       "debugger_address": "127.0.0.1:9222"},
            "branding": {"suite_name": "DC Admin Suite",
                         "institution": "",
                         "colors": dict(FALLBACK_BRAND)},
        }


# ---------------------------------------------------------------------------
# Structure types (system code on the site-wide listing → friendly label).
# ---------------------------------------------------------------------------
STRUCTURE_TYPES = [
    ("ETD", "ir_etd"),
    ("Community", "ir_community"),
    ("Book", "ir_book"),
    ("Journal", "ir_journal"),
    ("Event", "ir_event_community"),
    ("Gallery", "ir_gallery"),
    ("Series", "ir_series"),
]
CODE_TO_LABEL = {code: label for (label, code) in STRUCTURE_TYPES}


# ---------------------------------------------------------------------------
# URL builders — everything derives from session.json's base_url.
# ---------------------------------------------------------------------------
def listing_url(base_url: str) -> str:
    return "{0}/cgi/user_config.cgi?context={0}&x_showall=1".format(base_url)


def edit_group_url(base_url: str, ctx: str) -> str:
    return "{0}/cgi/user_config.cgi?context={1}&window=edit_group".format(
        base_url, ctx)


def regen_url(base_url: str, ctx: str) -> str:
    """Regeneration trigger for one structure (GET only, no POST needed)."""
    return "{0}/cgi/user_config.cgi?context={1}&x_regenerate=1".format(
        base_url, ctx)


def platform_regen_url(base_url: str) -> str:
    """Platform-root regeneration (context = the full base URL)."""
    return regen_url(base_url, base_url)


def root_label(base_url: str) -> str:
    """The platform root as it appears in Level1, e.g. the bare domain."""
    return urlparse(base_url).netloc or base_url


# ---------------------------------------------------------------------------
# Chrome attachment — attach only; never open, close, or log into Chrome.
# ---------------------------------------------------------------------------
def attach_chrome(session: dict):
    """Return a Selenium WebDriver attached to the user's debug Chrome."""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options

    opts = Options()
    opts.add_experimental_option(
        "debuggerAddress", session["chrome"]["debugger_address"])
    return webdriver.Chrome(options=opts)


# ---------------------------------------------------------------------------
# HTML parsing (same helpers as the Hierarchy Mapping Tool — modules stay
# self-contained, so these are duplicated by design).
# ---------------------------------------------------------------------------
def _soup(html: str):
    from bs4 import BeautifulSoup
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


# ---- DC-INDEX 1 ------------------------------------------------------------
# The site-wide structure listing (user_config.cgi?...&x_showall=1) is one
# <table class="cttypes"> in both layouts Digital Commons has served: one
# captioned "Contents of this site" whose row headers are structure codes
# (ir_series, ...), and one captioned "Site index" whose row headers are
# plural headings (Series, ...). Both are read. A row whose header is
# neither is reported by index_unknown_headers(), never guessed at, and a
# page without the table is described by what it showed.
INDEX_CAPTIONS = ("site index", "contents of this site")
INDEX_HEADINGS = {
    "communities": "ir_community",
    "journals": "ir_journal",
    "etds": "ir_etd",
    "galleries": "ir_gallery",
    "series": "ir_series",
    "books": "ir_book",
    "conferences": "ir_event_community",
}


def _index_soup(html):
    from bs4 import BeautifulSoup
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def find_cttypes_table(html):
    """Return the site-wide listing table (either caption), or None."""
    for tbl in _index_soup(html).find_all("table", class_="cttypes"):
        cap = tbl.find("caption")
        text = " ".join(cap.get_text(" ", strip=True).split()).lower() \
            if cap else ""
        if any(c in text for c in INDEX_CAPTIONS):
            return tbl
    return None


def index_row_code(header):
    """The structure code a row header names: the code itself (the older
    layout) or a plural heading (the newer). None when it is neither."""
    h = " ".join(header.split())
    if h.startswith("ir_"):
        return h
    return INDEX_HEADINGS.get(h.lower())


def index_rows(table):
    """[(code or None, header, [context, ...])] for each row of the table.
    Sub-documents (a context with "/") and the platform itself (a context
    starting "http") are skipped, per Digital Commons conventions."""
    rows = []
    for tr in table.find_all("tr"):
        th, td = tr.find("th"), tr.find("td")
        if not th or not td:
            continue
        header = " ".join(th.get_text(" ", strip=True).split())
        ctxs = []
        for a in td.find_all("a", href=True):
            qs = parse_qs(urlparse(a["href"]).query)
            for ctx in qs.get("context", []):
                ctx = ctx.strip()
                if (ctx and "/" not in ctx and not ctx.startswith("http")
                        and ctx not in ctxs):
                    ctxs.append(ctx)
        rows.append((index_row_code(header), header, ctxs))
    return rows


def index_unknown_headers(html):
    """[(header, count)] for rows with structures whose header names no
    known structure type; [] when there are none or no table at all."""
    table = find_cttypes_table(html)
    if table is None:
        return []
    return [(h, len(c)) for code, h, c in index_rows(table)
            if code is None and c]


def index_unknown_note(header, count):
    return ('A row of the site index is headed "{}", which is not a '
            "structure type this module knows, so its {} structure(s) "
            "cannot be chosen by type.".format(header, count))


def index_missing_message(html):
    """What to say when the listing table is not on the page: what the
    page showed, then the possible causes, none of them asserted."""
    soup = _index_soup(html)
    title = " ".join(soup.title.get_text(" ", strip=True).split()) \
        if soup.title else ""
    caps = [" ".join(c.get_text(" ", strip=True).split())[:60]
            for c in soup.find_all("caption")]
    seen = ('The page served was titled "{}"'.format(title) if title
            else "The page served had no title")
    seen += ("; its table captions were " + ", ".join(
        '"{}"'.format(c) for c in caps) if caps
        else "; it had no captioned table")
    return ("Couldn't find the structure listing (the site index) on the "
            "listing page. {}. Check that you are logged in as an "
            "administrator in the debug Chrome window and that the base URL "
            "in Settings is correct; if both are, Digital Commons may have "
            "changed this page.".format(seen))
# ---- /DC-INDEX ---------------------------------------------------------------


def looks_like_login_page(html: str, current_url: str) -> bool:
    """Heuristic: did DC bounce us to a login/account page?"""
    if "myaccount.cgi" in current_url or "/login" in current_url:
        return True
    lowered = html.lower()
    return 'name="password"' in lowered and 'name="login"' in lowered


def extract_contexts(html: str):
    """Return {context: type_label} from the listing page, or None if the
    site index table (DC-INDEX) is missing (login / permissions problem).
    Sub-documents (contain "/") and the platform itself (starts with
    "http") are skipped per DC conventions."""
    table = find_cttypes_table(html)
    if table is None:
        return None

    found = {}
    for code, header, ctxs in index_rows(table):
        label = CODE_TO_LABEL.get(code, header)
        for ctx in ctxs:
            found.setdefault(ctx, label)
    return found


def extract_parent(html: str, base_url: str):
    """Read <input name="x_group"> from an edit_group page and return the
    parent context slug, "" for a direct child of the platform, or None if
    the input is missing entirely (page not ready / unexpected layout)."""
    inp = _soup(html).find("input", attrs={"name": "x_group"})
    if inp is None:
        return None
    return normalize_parent(inp.get("value") or "", base_url)


def normalize_parent(value: str, base_url: str) -> str:
    """Reduce an x_group value (usually a full URL) to a context slug.
    Empty value, or a value equal to the base URL, means the structure is
    a direct child of the platform → returns ""."""
    v = value.strip()
    for prefix in ("https://", "http://"):
        if v.startswith(prefix):
            v = v[len(prefix):]
    domain = urlparse(base_url).netloc
    if domain and v.startswith(domain):
        v = v[len(domain):]
    return v.strip("/")


def build_chain(child: str, parents: dict, root: str):
    """Return the path [root, ..., parent, child] for one structure.
    `parents` maps ctx → parent slug ("" = platform). Unknown intermediate
    parents (not in the scanned set) are kept in the chain; cycles are cut."""
    chain = []
    cur, seen = child, set()
    while cur and cur not in seen:
        seen.add(cur)
        chain.append(cur)
        cur = parents.get(cur, "")
    chain.append(root)
    chain = list(dict.fromkeys(chain))   # dedupe, preserve order
    chain.reverse()                      # root → … → child
    return chain


# ---------------------------------------------------------------------------
# Hierarchy model — the single in-memory representation used for scoping
# and sequencing, whether it came from a loaded report or a fresh crawl.
#
#   rows   = [(ctx, type_label, chain), ...]  one per structure row
#   model  = {
#     "root":       platform root label (Level1 value, e.g. the domain),
#     "chains":     [chain, ...]              every row's root→child path,
#     "levels":     {ctx: level},             level = position in the chain
#                                             (root = 1, direct child = 2 …;
#                                             max across chains, like the old
#                                             tool's node_max_depth),
#     "types":      {ctx: label},             "" for chain-only intermediates,
#     "desc_count": {ctx: n},                 distinct structures beneath ctx,
#     "source":     human-readable description shown in the UI,
#   }
# Chain-only intermediates (parents that never appeared as their own row)
# are included as regenerable nodes — the old tool regenerated every unique
# chain node, and skipping a parent mid-chain would defeat the sequencing.
# The root is NOT a node; it is handled by the "regenerate root" option.
# ---------------------------------------------------------------------------
def build_model(rows, source: str) -> dict:
    if not rows:
        raise ValueError("The hierarchy contains no structures.")

    # Root = the Level1 value (identical across rows by construction).
    root = rows[0][2][0]
    types = {}
    levels = {}
    chains = []
    for ctx, type_label, chain in rows:
        chains.append(chain)
        types[ctx] = type_label
        for i, node in enumerate(chain):
            if i == 0:
                continue                      # skip the root
            levels[node] = max(levels.get(node, 0), i + 1)
            types.setdefault(node, "")

    desc_sets = {}
    for chain in chains:
        for i in range(1, len(chain)):
            bucket = desc_sets.setdefault(chain[i], set())
            for j in range(i + 1, len(chain)):
                bucket.add(chain[j])
    desc_count = {ctx: len(desc_sets.get(ctx, ())) for ctx in levels}

    return {"root": root, "chains": chains, "levels": levels,
            "types": types, "desc_count": desc_count, "source": source}


def resolve_targets(model: dict, mode: str, parents) -> set:
    """Return the set of context IDs to regenerate (root excluded).
    mode "all" → every node; mode "selected" → each chosen parent plus
    every structure that appears beneath it in any chain."""
    if mode == "all":
        return set(model["levels"])
    chosen = {p for p in parents if p in model["levels"]}
    targets = set()
    for chain in model["chains"]:
        for i in range(1, len(chain)):
            if chain[i] in chosen:
                targets.update(chain[i:])
                break                          # everything below is included
    return targets


def sequence(model: dict, targets) -> list:
    """Deepest level first (Level 6 → … → Level 2), alphabetical within a
    level so runs are deterministic and easy to follow in the log."""
    return sorted(targets,
                  key=lambda c: (-model["levels"][c], c))


# ---------------------------------------------------------------------------
# Hierarchy report parsing (input) — reads workbooks written by the
# Hierarchy Mapping Tool: single sheet, headers Context ID | Type | Level1…LevelN.
# ---------------------------------------------------------------------------
def parse_report(path: str):
    """Return rows [(ctx, type_label, chain), ...] from a hierarchy report.
    Raises ValueError with a user-facing message on any problem."""
    from openpyxl import load_workbook

    try:
        wb = load_workbook(path, read_only=True, data_only=True)
    except Exception as e:
        raise ValueError("Couldn't open the workbook ({})."
                         .format(e.__class__.__name__))
    try:
        ws = wb["Hierarchy"] if "Hierarchy" in wb.sheetnames else wb.active
        rows_iter = ws.iter_rows(values_only=True)
        header = next(rows_iter, None)
        if (not header or len(header) < 3
                or not str(header[0] or "").lower().startswith("context")
                or not str(header[2] or "").lower().startswith("level")):
            raise ValueError(
                "That workbook doesn't look like a hierarchy report "
                "(expected headers: Context ID | Type | Level1…).")

        rows = []
        for raw in rows_iter:
            if not raw:
                continue
            ctx = str(raw[0] or "").strip()
            if not ctx:
                continue
            type_label = str(raw[1] or "").strip() if len(raw) > 1 else ""
            chain = [str(c).strip() for c in raw[2:]
                     if c is not None and str(c).strip()]
            if len(chain) < 2:                 # need at least root + itself
                continue
            rows.append((ctx, type_label, chain))
    finally:
        wb.close()

    if not rows:
        raise ValueError("No structure rows found in that report.")
    return rows


def scan_reports(folder: str):
    """List hierarchy report workbooks in `folder`, newest first."""
    hits = []
    for p in glob.glob(os.path.join(folder, REPORT_GLOB)):
        try:
            mtime = os.path.getmtime(p)
        except OSError:
            continue
        hits.append({"name": os.path.basename(p), "path": p,
                     "modified": time.strftime("%Y-%m-%d %H:%M",
                                               time.localtime(mtime)),
                     "_m": mtime})
    hits.sort(key=lambda h: h["_m"], reverse=True)
    for h in hits:
        del h["_m"]
    return hits[:25]


# ---------------------------------------------------------------------------
# Excel output (openpyxl) — suite conventions: dark header row, alternating
# row fill, frozen header, auto-filter, hyperlinked URL cells.
# ---------------------------------------------------------------------------
def _styles(header_rgb):
    from openpyxl.styles import Alignment, Font, PatternFill
    return {
        "header_fill": PatternFill("solid", fgColor=header_rgb),
        # Black or white header text, whichever contrasts with the fill.
        "header_font": Font(name="Calibri", size=11, bold=True,
                            color=contrast_text("#" + header_rgb)
                            .lstrip("#").upper()),
        "alt_fill": PatternFill("solid", fgColor="FDFAF5"),
        "link_font": Font(name="Calibri", size=11, underline="single",
                          color="0563C1"),
        "valign": Alignment(vertical="center"),
    }


def write_hierarchy_workbook(path, rows, max_levels, header_rgb):
    """Same layout as the Hierarchy Mapping Tool's report, so a report generated
    here is interchangeable with one generated there."""
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    st = _styles(header_rgb)
    wb = Workbook()
    ws = wb.active
    ws.title = "Hierarchy"

    headers = ["Context ID", "Type"] + \
              ["Level{}".format(i + 1) for i in range(max_levels)]
    ws.append(headers)
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill, cell.font = st["header_fill"], st["header_font"]
        cell.alignment = st["valign"]

    for i, (ctx, type_label, chain) in enumerate(
            sorted(rows, key=lambda r: (r[2], r[0]))):
        ws.append([ctx, type_label] +
                  chain + [""] * (max_levels - len(chain)))
        if i % 2 == 1:
            for col in range(1, len(headers) + 1):
                ws.cell(row=i + 2, column=col).fill = st["alt_fill"]

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:{}{}".format(
        get_column_letter(len(headers)), max(len(rows) + 1, 2))
    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 22
    for col in range(3, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col)].width = 32

    wb.save(path)


def write_log_workbook(path, results, header_rgb):
    """Run log: one row per regeneration attempt, in execution order.
    results = [(order, ctx, type_label, level, status, timestr, url), ...]"""
    from openpyxl import Workbook
    from openpyxl.utils import get_column_letter

    st = _styles(header_rgb)
    wb = Workbook()
    ws = wb.active
    ws.title = "Regeneration Log"

    headers = ["Order", "Context ID", "Type", "Level",
               "Status", "Time", "Regen URL"]
    ws.append(headers)
    for col in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col)
        cell.fill, cell.font = st["header_fill"], st["header_font"]
        cell.alignment = st["valign"]

    for i, (order, ctx, type_label, level, status, timestr, url) in \
            enumerate(results):
        ws.append([order, ctx, type_label, level, status, timestr, url])
        row = i + 2
        link_cell = ws.cell(row=row, column=7)
        link_cell.hyperlink = url
        link_cell.font = st["link_font"]
        if i % 2 == 1:
            for col in range(1, len(headers) + 1):
                ws.cell(row=row, column=col).fill = st["alt_fill"]

    ws.freeze_panes = "A2"
    ws.auto_filter.ref = "A1:{}{}".format(
        get_column_letter(len(headers)), max(len(results) + 1, 2))
    for col, width in zip("ABCDEFG", (8, 32, 22, 8, 22, 20, 76)):
        ws.column_dimensions[col].width = width

    wb.save(path)


# ---------------------------------------------------------------------------
# State machine — the frontend polls GET /api/state every 1.5 s.
# "hier" carries a version counter; when it changes, the page refetches
# GET /api/hierarchy to rebuild the parent-selection list.
# ---------------------------------------------------------------------------
STATE = {
    "phase": "idle",   # idle | starting | mapping | regenerating | writing | done | error
    "paused": False,
    "progress": {"current": 0, "total": 0, "msg": ""},
    "log": [],
    "last_file": None,      # run-log workbook
    "report_file": None,    # hierarchy report written by a fresh map
    "summary": "",
    "hier": {"loaded": False, "source": "", "count": 0,
             "max_level": 0, "version": 0},
}
LOCK = threading.Lock()
MODEL = None           # the loaded/mapped hierarchy model (see build_model)
DRIVER = None          # one driver for the module's lifetime
DRIVER_LOCK = threading.Lock()
STOP_EVENT = threading.Event()
PAUSE_EVENT = threading.Event()

RUNNING_PHASES = ("starting", "mapping", "regenerating", "writing")


class StopRequested(Exception):
    """Raised inside a worker when the user clicks Stop."""


# This module's half of DC-LOG (below): where a run's whole log is saved,
# and what Clear puts back besides the log, status and summary.
RUN_LOG_NAME = None
CLEAR_RESETS = {"last_file": None, "report_file": None, "paused": False}


# ---- DC-LOG 2 -------------------------------------------------------------
# The whole log of the current run, and Clear for a new run. Shared by
# every module with a log and duplicated verbatim, because modules are
# standalone: modules/_verify_pages.py fails if any copy differs.
#
# The page keeps the last 200 lines, so Copy log used to copy whatever the
# box held: the tail of this run, or the end of the previous one and the
# start of this, so a copied log could not be shared as the record of one
# run (downloader v1.34.2; the suite since 1.0.0). RUN_LOG starts empty at
# the module's run claim and holds every line since. Each module defines,
# beside this block:
#   RUN_LOG_NAME   the .txt saved into a run's folder ("..._{}.txt"), or
#                  None for a module that makes no run folder
#   CLEAR_RESETS   the module's own STATE keys that Clear puts back
# ---------------------------------------------------------------------------
RUN_LOG = []
RUN_LOG_MAX = 100000      # far beyond any measured run; said if reached
_RUN_LOG_DROPPED = [0]
CLEAR_REFUSED = ("A job is running. Stop it first — its log and summary "
                 "stay until it ends.")


def _run_log_reset():
    """Empty the whole-run log. The caller holds LOCK."""
    del RUN_LOG[:]
    _RUN_LOG_DROPPED[0] = 0


def begin_run_log():
    """A new run's log starts here, at the run claim, and nowhere else."""
    with LOCK:
        _run_log_reset()


def run_log_add(line):
    """Keep one line for the whole-run log. The caller holds LOCK."""
    RUN_LOG.append(line)
    if len(RUN_LOG) > RUN_LOG_MAX:
        over = len(RUN_LOG) - RUN_LOG_MAX
        del RUN_LOG[:over]
        _RUN_LOG_DROPPED[0] += over


def run_log_text():
    """Every line of the current run, as one string ("" when none)."""
    with LOCK:
        lines = list(RUN_LOG)
        dropped = _RUN_LOG_DROPPED[0]
    if dropped:
        # Never a silent truncation: a copy that has lost its head must
        # say so at the head.
        lines.insert(0, "[the first {} line(s) of this run were not kept — "
                        "the log holds {} lines]".format(dropped,
                                                         RUN_LOG_MAX))
    return "\n".join(lines) + ("\n" if lines else "")


def save_run_log(folder, stamp):
    """Write the current run's whole log into its run folder.

    Returns the path, or "" when the module makes no run folder, when this
    run has none (it ended before making one), or when the write failed —
    which is said in the log rather than raised, because this runs on
    every way out of a run, including the ones an error caused.
    """
    if not RUN_LOG_NAME or not folder or not os.path.isdir(folder):
        return ""
    path = os.path.join(folder, RUN_LOG_NAME.format(stamp))
    try:
        log("The whole log of this run is saved as " + os.path.basename(path))
        Path(path).write_text(run_log_text(), encoding="utf-8")
        return path
    except OSError as e:
        log("WARNING: could not save this run's log — {}: {}".format(
            e.__class__.__name__, e))
        return ""


def clear_for_new_run():
    """Put the page back to a clean start, keeping what the next run needs.

    The log, the status line, the progress, the last run's summary and its
    download links go; whatever is loaded and every form setting stay, so
    a clean start can never become a silent change of destination. Only
    called when no run is active; /api/clear refuses otherwise.
    """
    with LOCK:
        STATE["log"] = []
        STATE["progress"] = {"current": 0, "total": 0, "msg": ""}
        STATE["summary"] = ""
        STATE["phase"] = "idle"
        for key, value in CLEAR_RESETS.items():
            STATE[key] = json.loads(json.dumps(value))
        STATE["cleared"] = STATE.get("cleared", 0) + 1
        _run_log_reset()


def send_run_log(handler):
    """GET /api/log: the whole current run, however far the page scrolled."""
    data = run_log_text().encode("utf-8")
    handler.send_response(200)
    handler.send_header("Content-Type", "text/plain; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)
# ---- /DC-LOG --------------------------------------------------------------


# ---- DC-TONE 1 -------------------------------------------------------------
# The color of a finished run (1.0.1, three tones). Green: the state
# matches what the operator intended - a run that did what was asked, or a
# Stop the operator pressed. Amber: the run finished, with problems the
# operator should look at. Red: the run ended in error, or nothing it
# attempted succeeded. The module decides and puts it in STATE["outcome"];
# the page only shows it (logTone() in the DC-TONE script). Every
# set_state(phase="done", ...) passes outcome=, which _verify_pages.py checks
# with ast in every module. Duplicated verbatim; the copies must agree.
_WARNING_LINE_RE = re.compile(r"^\[[0-9:]+\]\s+WARNING\b")


def run_warnings():
    """How many WARNING lines the current run has logged."""
    with LOCK:
        return sum(1 for line in RUN_LOG if _WARNING_LINE_RE.match(line))


def outcome_tone(problems, succeeded=None):
    """"green", "amber" or "red" for a run that finished.

    `problems` counts what went wrong - failed items, warnings, refusals.
    `succeeded` is how many items came through, where the module counts
    them; None means it does not, and then a run is never called red on
    that ground."""
    if problems and succeeded == 0:
        return "red"
    return "amber" if problems else "green"
# ---- /DC-TONE --------------------------------------------------------------


# The page's settings, by element id, remembered across launches (DC-FORM, 1.0.1).
FORM_FIELDS = ("repdir", "modeall", "modesel", "root", "outdir",
)
# The page's other controls, which are NOT kept, and why: the reports found by a scan, the hierarchy filter, the log copy box.
# Every control on the page is in one list or the other (_verify_pages.py).
FORM_NOT_KEPT = (
    "reports", "filter", "logfull",
)


# ---- DC-FORM 1 -------------------------------------------------------------
# The page's settings, remembered across launches (1.0.1; the downloader kept
# them for one launch since v1.34.2). After a restart, the image describer's
# profile went back to the default and its report folder to the Desktop,
# so a rerun meant for "Alt text only" ran Archival and wrote its report
# somewhere unexpected. Every module that
# runs a job keeps its page's settings in STATE["form"] and in a file beside
# the suite's configuration (config/forms/<module id>.json). Clear for a new
# run keeps them. Each module defines FORM_FIELDS, the ids of its page's
# settings, injected into the page so the two lists cannot drift.
# Duplicated verbatim; _verify_pages.py checks the copies agree and drives
# each one through a restart.
FORM_TEXT_MAX = 65536
FORM_PARENTS_MAX = 5000
FORM_PATH = None        # tests point this elsewhere; None means config/forms


def form_file():
    """Where this module's remembered form lives."""
    if FORM_PATH is not None:
        return Path(FORM_PATH)
    return DEFAULT_SESSION.parent / "forms" / (MANIFEST["id"] + ".json")


def validate_form_state(body, known_only=False):
    """The form as the page sent it, checked; raises ValueError if not.

    Only fields in FORM_FIELDS, each a bool (a box or a radio) or a string
    (a text field or a choice), plus the checked parent structures as a
    list of strings. From the page, anything else is refused whole rather
    than half-stored. From a file an earlier version wrote (known_only), a
    field this version no longer has is dropped instead."""
    if not isinstance(body, dict):
        raise ValueError("the form must be an object")
    fields = body.get("fields", {})
    parents = body.get("parents", [])
    if not isinstance(fields, dict) or not isinstance(parents, list):
        raise ValueError("fields must be an object and parents a list")
    out = {}
    for key, value in fields.items():
        if key not in FORM_FIELDS:
            if known_only:
                continue
            raise ValueError("unknown form field: {!r}".format(key))
        if isinstance(value, bool):
            out[key] = value
        elif isinstance(value, str) and len(value) <= FORM_TEXT_MAX:
            out[key] = value
        else:
            raise ValueError("form field {} has an unusable value"
                             .format(key))
    if len(parents) > FORM_PARENTS_MAX or not all(
            isinstance(p, str) and len(p) <= 256 for p in parents):
        raise ValueError("parents must be a list of structure ids")
    return {"fields": out, "parents": list(parents)}


def load_form():
    """The form an earlier launch saved, or None. A file that cannot be
    read or used is said in the log, and the page starts from its
    defaults - never half-restored."""
    path = form_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        log("NOTE: the page's saved settings ({}) could not be read - {}; "
            "the page starts from its defaults.".format(
                path.name, e.__class__.__name__))
        return None
    try:
        return validate_form_state(raw, known_only=True)
    except ValueError as e:
        log("NOTE: the page's saved settings ({}) were not usable - {}; "
            "the page starts from its defaults.".format(path.name, e))
        return None


def save_form(form):
    """Write the form beside the configuration. "" or what went wrong."""
    path = form_file()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(form, indent=1, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(str(tmp), str(path))
        return ""
    except OSError as e:
        return "{}: {}".format(e.__class__.__name__, e)


def form_for_page():
    """Put the remembered form in STATE the first time a page asks."""
    with LOCK:
        if STATE.get("form_loaded"):
            return
    form = load_form()
    with LOCK:
        if not STATE.get("form_loaded"):
            STATE["form"] = form
            STATE["form_loaded"] = True


def remember_form_request(handler):
    """POST /api/form. Accepted during a run too: it changes nothing about
    the run, and a page reopened mid-run is the one that needs it.
    Returns (payload, status code)."""
    try:
        length = int(handler.headers.get("Content-Length", 0) or 0)
        form = validate_form_state(json.loads(
            handler.rfile.read(length).decode("utf-8") or "{}"))
    except ValueError as e:
        return {"error": str(e)}, 400
    with LOCK:
        STATE["form"] = form
        STATE["form_loaded"] = True
        said = STATE.get("form_save_said")
    why = save_form(form)
    if why and not said:
        # Kept for this launch; said once, not on every keystroke.
        log("NOTE: the page's settings could not be saved for the next "
            "launch - {}. They are kept until this module stops.".format(why))
        with LOCK:
            STATE["form_save_said"] = True
    return {"ok": True, "saved": not why}, 200
# ---- /DC-FORM --------------------------------------------------------------


# ---- DC-RUN 1 -------------------------------------------------------------
# One run at a time, claimed atomically (module contract 10). Shared by
# every module that starts its runs this way, duplicated verbatim, checked
# by modules/_verify_pages.py. Until 2026-10-02 eight modules asked "is a
# run active?", released the lock, and started a thread whose first line
# said so — two requests in that gap started two workers, the defect the
# downloader fixed in v1.24. The test and the claim are now one LOCK, the
# whole-run log begins at the claim, and the Stop and Pause events are
# cleared only by the request that won, so a refused one can never cancel
# a running job's Stop.
# ---------------------------------------------------------------------------
def start_run(target, args, events=()):
    """Claim the run slot and start target(*args); False if it is taken."""
    with LOCK:
        if STATE["phase"] in RUNNING_PHASES:
            return False
        STATE["phase"] = "starting"
        if "paused" in STATE:
            STATE["paused"] = False
        _run_log_reset()
    for event in events:
        event.clear()

    def runner():
        try:
            target(*args)
        finally:
            # A worker that returns or raises without recording how it
            # ended would leave the module "running" for good, refusing
            # every later run. Say so, and give the slot back.
            with LOCK:
                stuck = STATE["phase"] in RUNNING_PHASES
                if stuck:
                    STATE["phase"] = "error"
            if stuck:
                log("ERROR: the job ended without recording how it ended. "
                    "The lines above are everything it logged.")

    threading.Thread(target=runner, daemon=True).start()
    return True
# ---- /DC-RUN --------------------------------------------------------------


def log(msg: str):
    line = time.strftime("[%H:%M:%S] ") + msg
    with LOCK:
        STATE["log"].append(line)
        del STATE["log"][:-200]  # cap retained lines
        run_log_add(line)
    # Console echo AFTER the state update, and encoding-safe: Windows
    # consoles often use a charmap codec (cp1252/cp437) that can't encode
    # characters like "→", and a print() crash must never kill a worker.
    try:
        print(line)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, "replace").decode(enc, "replace"))


def set_state(**kw):
    with LOCK:
        STATE.update(kw)


def set_progress(current, total, msg):
    with LOCK:
        STATE["progress"] = {"current": current, "total": total, "msg": msg}


def fail(msg: str):
    log("ERROR: " + msg)
    set_state(phase="error", summary=msg, paused=False)


def set_model(model):
    """Install a new hierarchy model and bump the UI's version counter."""
    global MODEL
    with LOCK:
        MODEL = model
        STATE["hier"] = {
            "loaded": True,
            "source": model["source"],
            "count": len(model["levels"]),
            "max_level": max(model["levels"].values()),
            "version": STATE["hier"]["version"] + 1,
        }


def check_pause_stop():
    """Call between units of work: honors Stop immediately and blocks
    while paused (Stop still works during a pause)."""
    if STOP_EVENT.is_set():
        raise StopRequested()
    while PAUSE_EVENT.is_set():
        if STOP_EVENT.is_set():
            raise StopRequested()
        time.sleep(0.2)


def get_driver(session):
    """Return a validated driver, attaching (or re-attaching) as needed."""
    global DRIVER
    with DRIVER_LOCK:
        if DRIVER is not None:
            try:
                _ = DRIVER.title
                return DRIVER
            except Exception:
                try:
                    DRIVER.quit()  # detaches only; user's Chrome stays open
                except Exception:
                    pass
                DRIVER = None
        DRIVER = attach_chrome(session)
        return DRIVER


def eta_text(done, total, t0):
    """mm:ss estimate from the average pace so far."""
    if not done:
        return "ETA --:--"
    remaining = int((time.time() - t0) / done * (total - done))
    return "ETA {:02d}:{:02d}".format(*divmod(remaining, 60))


def _attach_or_fail(session):
    """Shared preamble for both workers. Returns a driver or None (failed)."""
    set_progress(0, 0, "Attaching to Chrome…")
    log("Attaching to debug Chrome at {}…".format(
        session["chrome"]["debugger_address"]))
    try:
        driver = get_driver(session)
    except Exception as e:
        fail("Could not attach to Chrome ({}). Start Chrome in debug mode "
             "from the suite Splash/Settings page, log into Digital "
             "Commons, then try again.".format(e.__class__.__name__))
        return None
    log("Attached.")
    return driver


# ---------------------------------------------------------------------------
# Worker 1: map the hierarchy fresh (same crawl as the Hierarchy Mapping Tool),
# write the report workbook, and install it as this run's model.
# ---------------------------------------------------------------------------
def map_worker(session, out_dir):
    base_url = session["base_url"].rstrip("/")
    root = root_label(base_url)
    try:
        set_state(phase="starting", summary="", paused=False)
        driver = _attach_or_fail(session)
        if driver is None:
            return

        # ------ harvest context IDs + types from the site-wide listing -----
        set_state(phase="mapping")
        url = listing_url(base_url)
        set_progress(0, 0, "Loading site-wide structure listing…")
        log("Loading " + url)
        driver.get(url)
        time.sleep(3)  # DC listing pages are slow to settle
        html = driver.page_source

        if looks_like_login_page(html, driver.current_url):
            return fail(
                "Digital Commons redirected to a login page. Log in inside "
                "the debug Chrome window, then try again.")

        set_progress(0, 0, "Parsing structure table…")
        ctx_types = extract_contexts(html)
        if ctx_types is None:
            return fail(index_missing_message(html))
        for header, count in index_unknown_headers(html):
            log(index_unknown_note(header, count))
        if not ctx_types:
            return fail("No structures found on the listing page.")

        contexts = sorted(ctx_types)
        total = len(contexts)
        log("Found {} structures. Reading parent groups (~1 s each; "
            "Pause/Stop available)…".format(total))

        # ------ read x_group (parent) for each context ----------------------
        parents = {}
        t0 = time.time()
        for idx, ctx in enumerate(contexts, start=1):
            check_pause_stop()   # Stop during mapping abandons the map

            driver.get(edit_group_url(base_url, ctx))
            time.sleep(1.0)
            html = driver.page_source

            if looks_like_login_page(html, driver.current_url):
                return fail(
                    "Digital Commons session expired at '{}'. Log in inside "
                    "the debug Chrome window and map again.".format(ctx))

            parent = extract_parent(html, base_url)
            if parent is None:
                time.sleep(2.0)  # page may not have settled — one retry
                parent = extract_parent(driver.page_source, base_url)
            if parent is None:
                log("No x_group input for '{}' — treating as direct child "
                    "of the platform.".format(ctx))
                parent = ""
            parents[ctx] = parent

            set_progress(idx, total, "{} → {} · {}".format(
                ctx, parent or root, eta_text(idx, total, t0)))

        # ------ build chains, write the report, install the model ----------
        set_state(phase="writing")
        set_progress(total, total, "Writing hierarchy report…")
        rows, max_levels = [], 1
        for ctx in sorted(parents):
            chain = build_chain(ctx, parents, root)
            max_levels = max(max_levels, len(chain))
            rows.append((ctx, ctx_types.get(ctx, ""), chain))

        primary = _primary_rgb(session)
        fname = "DC_Hierarchy_Report_{}.xlsx".format(
            time.strftime("%Y%m%d_%H%M%S"))
        path = os.path.join(out_dir, fname)
        write_hierarchy_workbook(path, rows, max_levels, primary)
        log("Wrote " + path)

        set_model(build_model(rows, "mapped just now → " + fname))
        set_progress(total, total, "Done")
        set_state(phase="done", report_file=path,
                  outcome=outcome_tone(run_warnings()),
                  summary="{} structures mapped → {}. Choose the scope "
                          "below, then Start.".format(len(rows), fname))
    except StopRequested:
        set_state(phase="idle", paused=False)
        set_progress(0, 0, "")
        log("Mapping stopped — no report written. Load an existing report "
            "or map again.")
    except Exception as e:
        fail("Unexpected error: {}: {}".format(e.__class__.__name__, e))


# ---------------------------------------------------------------------------
# Worker 2: the regeneration run itself.
# ---------------------------------------------------------------------------
def regen_worker(session, out_dir, mode, parents_sel, regen_root):
    base_url = session["base_url"].rstrip("/")
    with LOCK:
        model = MODEL
    if model is None:
        return fail("No hierarchy is loaded.")

    targets = resolve_targets(model, mode, parents_sel)
    ordered = sequence(model, targets)
    total = len(ordered) + (1 if regen_root else 0)
    if total == 0:
        return fail("Nothing to regenerate — check at least one parent "
                    "structure (or choose 'All structures').")

    results = []          # (order, ctx, type, level, status, time, url)
    primary = _primary_rgb(session)

    def finish_log(partial_reason=None):
        """Write the run-log workbook (partial or complete)."""
        if not results:
            return None
        set_state(phase="writing")
        set_progress(len(results), total, "Writing run log…")
        suffix = "_PARTIAL" if partial_reason else ""
        fname = "DC_Regeneration_Log_{}{}.xlsx".format(
            time.strftime("%Y%m%d_%H%M%S"), suffix)
        path = os.path.join(out_dir, fname)
        write_log_workbook(path, results, primary)
        log("Wrote {}{}".format(
            path, " ({})".format(partial_reason) if partial_reason else ""))
        set_state(last_file=path)
        return path

    try:
        set_state(phase="starting", summary="", last_file=None, paused=False)
        driver = _attach_or_fail(session)
        if driver is None:
            return

        set_state(phase="regenerating")
        if ordered:
            log("Regenerating {} structure(s), Level {} → Level {}{}."
                .format(len(ordered), model["levels"][ordered[0]],
                        model["levels"][ordered[-1]],
                        ", then the platform root" if regen_root else ""))
        else:
            log("Regenerating the platform root only.")

        t0 = time.time()
        for idx, ctx in enumerate(ordered, start=1):
            check_pause_stop()

            level = model["levels"][ctx]
            url = regen_url(base_url, ctx)
            driver.get(url)
            time.sleep(0.8)   # let the regeneration request settle

            if looks_like_login_page(driver.page_source, driver.current_url):
                results.append((idx, ctx, model["types"].get(ctx, ""), level,
                                "LOGIN REQUIRED", time.strftime("%H:%M:%S"),
                                url))
                path = finish_log("session expired; {} of {} done"
                                  .format(idx - 1, total))
                return fail(
                    "Digital Commons session expired at '{}'. Log in inside "
                    "the debug Chrome window and start again — the partial "
                    "run log shows what was regenerated.".format(ctx))

            results.append((idx, ctx, model["types"].get(ctx, ""), level,
                            "Regenerated", time.strftime("%H:%M:%S"), url))
            set_progress(idx, total, "Level {} · {} · {}".format(
                level, ctx, eta_text(idx, total, t0)))

        # ------ optional platform-root pass, always last --------------------
        if regen_root:
            check_pause_stop()
            url = platform_regen_url(base_url)
            log("Regenerating the platform root ({})…".format(model["root"]))
            driver.get(url)
            time.sleep(0.8)
            if looks_like_login_page(driver.page_source, driver.current_url):
                results.append((total, model["root"], "Platform", 1,
                                "LOGIN REQUIRED", time.strftime("%H:%M:%S"),
                                url))
                path = finish_log("session expired at the root pass")
                return fail(
                    "Session expired during the platform-root pass. Log in "
                    "inside the debug Chrome window and retry the root "
                    "regeneration.")
            results.append((total, model["root"], "Platform", 1,
                            "Regenerated", time.strftime("%H:%M:%S"), url))
            set_progress(total, total, "Platform root regenerated")

        path = finish_log()
        set_progress(total, total, "Done")
        summary = "{} of {} regenerated".format(len(results), total)
        if path:
            summary += " → " + os.path.basename(path)
        regenerated = sum(1 for r in results if r[4] == "Regenerated")
        set_state(phase="done", summary=summary, paused=False,
                  outcome=outcome_tone(len(results) - regenerated
                                       + run_warnings(),
                                       succeeded=regenerated))
    except StopRequested:
        log("Stop requested — {} of {} regenerated.".format(
            len(results), total))
        path = finish_log("stopped early; {} of {} done"
                          .format(len(results), total))
        if path:
            set_state(phase="done", paused=False,
                      outcome=outcome_tone(
                          sum(1 for r in results if r[4] != "Regenerated")
                          + run_warnings()),
                      summary="Stopped early ({} of {} regenerated). "
                              "Partial run log: {}".format(
                                  len(results), total,
                                  os.path.basename(path)))
        else:
            set_state(phase="idle", paused=False)
            set_progress(0, 0, "")
            log("Stopped before any structure was regenerated.")
    except Exception as e:
        finish_log("unexpected error; {} of {} done"
                   .format(len(results), total))
        fail("Unexpected error: {}: {}".format(e.__class__.__name__, e))


def _primary_rgb(session) -> str:
    return session.get("branding", {}).get("colors", {}) \
                  .get("primary", FALLBACK_BRAND["primary"]).lstrip("#")


# ---------------------------------------------------------------------------
# UI — branded page per suite conventions (WCAG 2.1 AA).
# Tokens (__NAME__ etc.) are substituted at startup; no str.format, so the
# CSS/JS braces below stay untouched.
# ---------------------------------------------------------------------------
PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__NAME__ — __SUITE__</title>
<style>
 :root{--primary:__PRIMARY__;--accent:__ACCENT__;--onprimary:__ONPRIMARY__}
 *{box-sizing:border-box}
 body{font:16px/1.55 system-ui,sans-serif;margin:0;background:#f7f6f3;color:#1b1b1f}
 header{background:var(--primary);color:var(--onprimary);padding:1rem 1.25rem}
 header h1{margin:0;font-size:1.2rem}
 header p{margin:.25rem 0 0;font-size:.9rem}
 header a{color:var(--onprimary)}
 .bar{height:5px;background:var(--accent)}
 main{max-width:46rem;margin:0 auto;padding:1.25rem}
 fieldset{border:1px solid #d7d4cc;border-radius:6px;margin:0 0 1rem;padding:.75rem 1rem;background:#fff}
 legend{font-weight:600;padding:0 .35rem}
 input[type=text]{width:100%;padding:.45rem .6rem;border:1px solid #a9a396;border-radius:5px;font:inherit}
 select{width:100%;padding:.45rem .6rem;border:1px solid #a9a396;border-radius:5px;font:inherit;background:#fff}
 button{background:var(--primary);color:var(--onprimary);border:0;border-radius:6px;
        padding:.6rem 1.3rem;font:inherit;font-weight:600;cursor:pointer}
 button.secondary{background:#fff;color:var(--primary);border:2px solid var(--primary)}
 button.small{padding:.45rem .8rem;font-weight:600}
 button:disabled{opacity:.55;cursor:not-allowed}
 .row{display:flex;gap:.6rem;align-items:end;flex-wrap:wrap;margin:.4rem 0}
 .row>div{flex:1;min-width:12rem}
 .controls{display:flex;gap:.6rem;flex-wrap:wrap}
 label{display:block;margin-bottom:.3rem}
 .inline{display:flex;gap:.45rem;align-items:center;margin:.35rem 0}
 .inline label{margin:0}
 .hint{font-size:.85rem;color:#54524c;margin:.35rem 0 0}
 #hiersum{margin:.6rem 0 0;padding:.5rem .7rem;border-radius:6px;background:#eef1f5;
          border:1px solid #d7d4cc;font-size:.9rem}
 #hiersum.loaded{background:#e8f0e6;border-color:#4a6741}
 #list{border:1px solid #d7d4cc;border-radius:6px;max-height:16rem;overflow:auto;
       margin-top:.5rem;background:#fff}
 #list .item{display:flex;gap:.5rem;align-items:baseline;padding:.3rem .6rem;border-bottom:1px solid #efece6}
 #list .item:last-child{border-bottom:0}
 #list .meta{font-size:.82rem;color:#54524c}
 :focus-visible{outline:3px solid #1a5dc8;outline-offset:2px}
 #status{margin:1rem 0;padding:.7rem .9rem;border-radius:6px;background:#eef1f5;border:1px solid #d7d4cc}
 #status.done{background:#e8f0e6;border-color:#4a6741}
 #status.error{background:#f7e8e2;border-color:#a33a12}
 #status a{font-weight:600}
 progress{width:100%;height:.8rem;margin:.5rem 0 0}
 #log{background:#1b1b1f;color:#d8d8de;border-radius:6px;padding:.7rem .9rem;
      font:13px/1.5 ui-monospace,monospace;max-height:14rem;overflow:auto;white-space:pre-wrap}
 /* Dismissible contextual messages. A contextual error stays on screen until
    the user clears it with the X in its corner: nothing auto-hides it, and
    the state poller only ever writes to #status, so a visible message is
    never wiped by the 1.5 s refresh. .msg-x is the shared close button,
    reused by the inline message spans further down the page. */
 #cerr{display:none;position:relative;margin:1rem 0;padding:.7rem 2.6rem .7rem .9rem;
       border-radius:6px;background:#f7e8e2;border:1px solid #a33a12;color:#7a2a0d;
       font-weight:600}
 #cerr.show{display:block}
 #cerr.notice{background:#eef1f5;border-color:#d7d4cc;color:#1b1b1f;font-weight:400}
 .msg-x{background:none;border:1px solid transparent;border-radius:4px;color:inherit;
        font:inherit;font-size:1.1rem;font-weight:700;line-height:1;cursor:pointer;
        padding:.1rem .4rem;margin-left:.4rem}
 .msg-x:hover{background:rgba(60,60,70,.12)}
 #cerr .msg-x{position:absolute;top:.35rem;right:.4rem;margin:0}
 @media (prefers-reduced-motion: no-preference){ #status{transition:background .3s} }
/* DC-LOG 2 styles */
.logbar{display:flex;align-items:center;gap:.6rem;flex-wrap:wrap;margin-bottom:1rem}
.logbar h2{margin:0}
.logbar #logcopy{margin-left:auto}
.logbar #logcopy,.logbar #logclear{padding:.25rem .6rem;font-size:.85rem}
.lognote{font-size:.85rem;color:#54524c}
#log{user-select:text;-webkit-user-select:text}
.clearask{display:flex;flex-wrap:wrap;gap:.5rem;align-items:center;margin:.4rem 0;
  padding:.5rem .7rem;border-radius:6px;border:1px solid #9aa5ad;background:#eef1f5}
.logfull{width:100%;margin-top:.4rem;font:12px/1.4 ui-monospace,monospace}
/* /DC-LOG styles */
/* DC-BROWSE 1 styles */
.browse-row{display:flex;gap:.4rem;align-items:center;flex-wrap:wrap}
.browse-row>input{flex:1 1 16rem;min-width:0}
.browse-row>button{flex:0 0 auto;white-space:nowrap}
.browse-files{margin-top:.3rem}
.browse-msg{display:block;font-size:.9em;margin-top:.2rem}
.browse-msg:empty{display:none}
/* /DC-BROWSE styles */
/* DC-PICK 1 styles */
#pickbar{display:flex;flex-wrap:wrap;gap:.6rem;align-items:center;margin-top:.4rem}
#pickbar .hint{margin:0}
#picked{margin:.4rem 0 0;padding-left:1.2rem}
#picked li{margin:.2rem 0}
#picked li button{margin-left:.6rem}
/* /DC-PICK styles */
/* DC-PALETTE 3 — one notification palette for the shell and every module.
   Gray: instructions and neutral state. Green: the state matches what the
   operator intended. Amber (version 3): a run that finished, with problems
   to look at. Red: errors, and a run that ended in error or in which
   nothing succeeded. The same block, byte for byte, in every page;
   modules/_verify_pages.py fails the build if any copy differs, and checks
   each ink against its background for WCAG 2.1 AA contrast. It sits last in
   each page's <style>, so it wins over the older per-page colors. */
:root{--dc-info-bg:#eef1f5;--dc-info-line:#9aa5ad;--dc-info-ink:#2c3440;
 --dc-ok-bg:#eaf5ec;--dc-ok-line:#1d6b34;--dc-ok-ink:#14522a;
 --dc-bad-bg:#fbecec;--dc-bad-line:#a3252c;--dc-bad-ink:#7c1c22;
 --dc-amber-bg:#fff4d6;--dc-amber-line:#b07d12;--dc-amber-ink:#6b4300}
#status,#status.waiting,#cerr.notice,.sum,.sum.warn,.status.info{
 background:var(--dc-info-bg);border-color:var(--dc-info-line);color:var(--dc-info-ink)}
#status.done,#cerr.ok,.sum.loaded,.status.good,.notice{
 background:var(--dc-ok-bg);border-color:var(--dc-ok-line);color:var(--dc-ok-ink)}
#status.error,#cerr,.sum.bad,.status.bad,.status.warn,.notice.err{
 background:var(--dc-bad-bg);border-color:var(--dc-bad-line);color:var(--dc-bad-ink)}
#status.amber,#cerr.amber,.status.amber{
 background:var(--dc-amber-bg);border-color:var(--dc-amber-line);color:var(--dc-amber-ink)}
.dc-amber{color:var(--dc-amber-ink)}
.dc-ok{color:var(--dc-ok-ink)}
.dc-bad{color:var(--dc-bad-ink)}
.dc-info{color:var(--dc-info-ink)}
/* Version 2: an element marked hidden stays hidden, whatever display its
   class gives it. v1.34.2's Clear panel had display:flex, which beat the
   attribute, so it showed all the time. */
[hidden]{display:none!important}
/* /DC-PALETTE */
</style></head><body>
<header><h1>__NAME__</h1>
<p>__INSTITUTION__ · <a href="__HUB__" target="dcAdminSuiteHub">back to suite</a> ·
   working on <strong>__BASE_URL__</strong></p></header>
<div class="bar" role="presentation"></div>
<main>

<div id="cerr" role="alert">
 <span id="cerr-msg"></span>
 <button type="button" class="msg-x" id="cerr-x"
         aria-label="Dismiss this message">&times;</button>
</div>


<fieldset><legend>1 · Hierarchy source</legend>
 <div class="row">
  <div>
   <label for="repdir">Reports folder</label>
   <span class="browse-row"><input type="text" id="repdir" data-path="folder" value="" autocomplete="off" spellcheck="false"><button type="button" class="small secondary" data-browse="folder" data-for="repdir" data-title="Reports folder" aria-label="Browse for Reports folder" hidden>Browse…</button></span><span class="browse-msg" id="repdir-browsemsg" role="status" aria-live="polite"></span>
  </div>
  <button type="button" id="scan" class="small secondary">Scan</button>
 </div>
 <div class="row">
  <div>
   <label for="reports">Existing hierarchy report</label>
   <select id="reports" aria-describedby="scanhint" disabled>
    <option value="">— scan the folder to list reports —</option>
   </select>
  </div>
  <button type="button" id="load" class="small" disabled>Load report</button>
 </div>
 <p class="hint" id="scanhint">Reports are DC_Hierarchy_Report_*.xlsx files
 written by the Hierarchy Mapping Tool (or by this module), listed newest first.</p>
 <div class="row">
  <button type="button" id="mapnow" class="secondary">Map hierarchy now
   (writes a new report)</button>
 </div>
 <div id="hiersum" role="status" aria-live="polite">No hierarchy loaded yet.</div>
</fieldset>

<fieldset><legend>2 · Scope</legend>
 <div class="inline">
  <input type="radio" id="modeall" name="mode" value="all" checked>
  <label for="modeall">All structures in the hierarchy</label>
 </div>
 <div class="inline">
  <input type="radio" id="modesel" name="mode" value="selected">
  <label for="modesel">Only these parents — plus everything beneath them</label>
 </div>
 <div id="selwrap" hidden>
  <label for="filter" style="margin-top:.4rem">Filter structures</label>
  <input type="text" id="filter" placeholder="type to filter…" autocomplete="off">
  <div id="list" role="group" aria-label="Parent structures"></div>
<!-- DC-PICK 1: the parents checked, by name, each with Remove, and Clear all. -->
  <div id="pickbar">
   <p class="hint" id="selcount" aria-live="polite">0 parent(s) checked.</p>
   <button type="button" id="pickclear" class="secondary small" disabled>Clear all</button>
  </div>
  <ul id="picked" aria-label="Checked parents" hidden></ul>
<!-- /DC-PICK -->
 </div>
</fieldset>

<fieldset><legend>3 · Options</legend>
 <div class="inline">
  <input type="checkbox" id="root">
  <label for="root">Also regenerate the platform root
   (<strong>__BASE_URL__</strong>) after all other structures</label>
 </div>
 <label for="outdir" style="margin-top:.5rem">Output folder (run log · new reports)</label>
 <span class="browse-row"><input type="text" id="outdir" data-path="folder" value="" autocomplete="off" spellcheck="false"><button type="button" class="small secondary" data-browse="folder" data-for="outdir" data-title="Output folder (run log · new reports)" aria-label="Browse for Output folder (run log · new reports)" hidden>Browse…</button></span><span class="browse-msg" id="outdir-browsemsg" role="status" aria-live="polite"></span>
</fieldset>

<div class="controls">
 <button type="button" id="go" disabled>4 · Start regeneration</button>
 <button type="button" id="pause" class="secondary" disabled>Pause</button>
 <button type="button" id="stop" class="secondary" disabled>Stop</button>
</div>

<div id="status" role="status" aria-live="polite">Idle — load or map a hierarchy first.</div>
<progress id="prog" max="1" value="0" hidden aria-label="Job progress"></progress>
<!-- DC-LOG 2: the log bar, the inline Clear question, the box, and the
     whole-run fallback for a browser that will not write the clipboard.
     Shared verbatim; see the script's DC-LOG block. -->
<div class="logbar">
 <h2 style="font-size:1rem">Log</h2>
 <span id="logheld" class="lognote" hidden></span>
 <span id="logmsg" class="lognote" role="status" aria-live="polite"></span>
 <button type="button" id="logcopy" class="secondary">Copy status and log</button>
 <button type="button" id="logclear" class="secondary" disabled>Clear for a new run</button>
</div>
<div id="clearask" class="clearask" hidden>
 <span>Clear the log, the status line and the last run's summary? The
 settings on this page, and anything already loaded into it, stay as
 they are.</span>
 <button type="button" id="clearyes">Clear</button>
 <button type="button" id="clearno" class="secondary">Keep</button>
</div>
<div id="log" tabindex="0" aria-label="Activity log"></div>
<textarea id="logfull" class="logfull" hidden readonly rows="8"
 aria-label="The status and the whole log of the current run, selected for copying"></textarea>
<!-- /DC-LOG -->
</main>
<script>
/* ---- Activity log rendering ---------------------------------------------
   Rewriting the whole log on every poll destroyed the reader's selection
   and snapped the scroll back to the tail. So: render only on change,
   append rather than replace, follow the tail only from the tail, and do
   not touch the DOM at all while a selection is live inside the box.
   Found by an operator trying to copy one line out of a running log.
------------------------------------------------------------------------ */
var logShown = null;
var LOG_TAIL_SLOP = 24;      /* px from the bottom that still counts as "at the tail" */

function logEl(){ return document.getElementById('log'); }

function logSelectionLive(){
  const box = logEl(), sel = window.getSelection();
  if(!box || !sel || sel.isCollapsed || !sel.rangeCount) return false;
  return box.contains(sel.getRangeAt(0).commonAncestorContainer);
}

function logAtTail(){
  const box = logEl();
  if(!box) return true;
  return box.scrollHeight - box.scrollTop - box.clientHeight <= LOG_TAIL_SLOP;
}

function logHeldNote(){
  const note = document.getElementById('logheld');
  if(!note) return;
  const why = logSelectionLive() ? 'paused — text selected'
            : (!logAtTail() ? 'paused — scrolled up' : '');
  note.textContent = why;
  note.hidden = !why;
}

function renderLog(lines){
  const box = logEl();
  if(!box) return;
  const txt = (lines || []).join('\\n');
  if(txt === logShown){ logHeldNote(); return; }
  /* Never interrupt a copy in progress. The next poll picks it up. */
  if(logSelectionLive()){ logHeldNote(); return; }
  const tail = logAtTail(), keep = box.scrollTop;
  if(logShown !== null && txt.indexOf(logShown) === 0){
    box.appendChild(document.createTextNode(txt.slice(logShown.length)));
  }else{
    box.textContent = txt;      /* first paint, or the server trimmed the head */
  }
  logShown = txt;
  box.scrollTop = tail ? box.scrollHeight : keep;
  logHeldNote();
}

function logSay(msg){
  const el = document.getElementById('logmsg');
  if(!el) return;
  el.textContent = msg;
  setTimeout(function(){ if(el.textContent === msg) el.textContent = ''; }, 4000);
}

function logSelectAll(){
  const box = logEl();
  if(!box) return;
  const r = document.createRange();
  r.selectNodeContents(box);
  const sel = window.getSelection();
  sel.removeAllRanges();
  sel.addRange(r);
  box.focus();
}

/* DC-LOG 2: Copy status and log, Clear for a new run, and the one way a
   page writes its status line. Shared by every module with a log and
   duplicated verbatim; modules/_verify_pages.py fails if any copy
   differs. There is no backslash anywhere in it, because some pages are
   raw strings and some are not, and the same bytes must serve both.
   Copy status and log copies the status line, then the WHOLE current run
   from the module (/api/log), not whatever the box holds: the box keeps
   the last 200 lines and may still show the end of the previous run. A
   link in the status line that carries data-path is copied as its label
   and that path. Every page's poll() calls logStateSeen(s) with the state
   it just read, and writes #status only through logShow(). */
var LOG_NL = String.fromCharCode(10);
var logLastCleared = null;
var logPhase = '';
var logShown = null;
/* #status is a live region and every page polls every 1.5 s, so the line
   is written only when it changes: rewriting the same words can have them
   read out again each time. */
function logShow(cls, html){
  var st = document.getElementById('status');
  if(!st) return;
  if(st.className !== cls) st.className = cls;
  if(logShown !== html){ st.innerHTML = html; logShown = html; }
}
/* For a value going into an attribute, such as data-path. */
function logAttr(t){
  return String(t).split('&').join('&amp;').split('"').join('&quot;')
    .split('<').join('&lt;').split('>').join('&gt;');
}
/* The status line as text: a line break for each br, a list item on a
   line of its own, and a link as its label, then its path if it has one. */
function logStatusText(){
  var st = document.getElementById('status');
  if(!st) return '';
  var out = [];
  (function walk(n){
    var kids = n.childNodes || [];
    for(var i = 0; i < kids.length; i++){
      var c = kids[i];
      if(c.nodeType === 3){ out.push(c.nodeValue); continue; }
      if(c.nodeType !== 1) continue;
      var tag = String(c.nodeName).toUpperCase();
      if(tag === 'BR'){ out.push(LOG_NL); continue; }
      if(tag === 'A'){
        var p = c.getAttribute('data-path');
        out.push(c.textContent + (p ? ': ' + p : ''));
        continue;
      }
      if(tag === 'LI') out.push(LOG_NL + '- ');
      walk(c);
    }
  })(st);
  return out.join('').split(LOG_NL).map(function(l){ return l.trim(); })
    .join(LOG_NL).trim();
}
function logLines(txt){
  if(!txt) return 0;
  var t = txt.charAt(txt.length - 1) === LOG_NL ? txt.slice(0, -1) : txt;
  return t.split(LOG_NL).length;
}
function logOffer(txt, what){
  var ta = document.getElementById('logfull');
  if(!ta){ logSelectAll(); return; }
  ta.value = txt; ta.hidden = false; ta.focus(); ta.select();
  logSay(what + ' selected below. Press Ctrl+C (Cmd+C) to copy.');
}
/* The status line is copied with the log. Idle with nothing logged, the
   line is only an instruction, so nothing is copied; idle after a run
   (a harvest ends idle with its summary), it goes with the log. */
function copyLog(){
  fetch('/api/log', {cache:'no-store'})
    .then(function(r){ return r.ok ? r.text() : Promise.reject(r.status); })
    .then(function(txt){
      var st = (logPhase === 'idle' && !txt) ? '' : logStatusText();
      if(!txt && !st){ logSay('Nothing has been logged since the last clean start.'); return; }
      var n = logLines(txt);
      var lines = n + ' line' + (n === 1 ? '' : 's');
      var all, said, what;
      if(!txt){
        all = 'Status:' + LOG_NL + st + LOG_NL;
        said = 'The status line copied to the clipboard. Nothing has been logged since the last clean start.';
        what = 'The status line is';
      }else if(st){
        all = 'Status:' + LOG_NL + st + LOG_NL + LOG_NL + 'Log:' + LOG_NL + txt;
        said = 'The status and the whole current run, ' + lines + ', copied to the clipboard.';
        what = 'The status and the whole current run (' + lines + ') are';
      }else{
        all = txt;
        said = 'The whole current run, ' + lines + ', copied to the clipboard.';
        what = 'The whole current run (' + lines + ') is';
      }
      if(navigator.clipboard && navigator.clipboard.writeText){
        navigator.clipboard.writeText(all).then(
          function(){ logSay(said); }, function(){ logOffer(all, what); });
      }else{
        logOffer(all, what);
      }
    }, function(){
      logSay('Could not read the log from the module. Is it still running?');
    });
}
/* A run is anything but idle, done or error: the same rule as every
   module's RUNNING_PHASES, which _verify_pages.py checks. */
function logRunning(s){
  return !!s && ['idle', 'done', 'error'].indexOf(s.phase) < 0;
}
function logStateSeen(s){
  logPhase = (s && s.phase) || '';
  var running = logRunning(s),
      btn = document.getElementById('logclear'),
      ask = document.getElementById('clearask');
  if(btn) btn.disabled = running;
  if(running && ask) ask.hidden = true;
  /* Another tab (or this one) cleared the module: wipe this page's own
     view of it too, the callout and the copy box, not only the server's. */
  var seen = (s && s.cleared) || 0;   /* absent until the first Clear */
  if(s && seen !== logLastCleared){
    if(logLastCleared !== null){
      var full = document.getElementById('logfull');
      if(full){ full.value = ''; full.hidden = true; }
      var box = document.getElementById('cerr');
      if(box && !box.classList.contains('ok') && typeof clearErr === 'function') clearErr();
    }
    logLastCleared = seen;
  }
}
(function(){
  var btn = document.getElementById('logclear'),
      ask = document.getElementById('clearask'),
      yes = document.getElementById('clearyes'),
      no = document.getElementById('clearno');
  if(!btn || !ask || !yes || !no) return;
  btn.addEventListener('click', function(){
    if(btn.disabled) return;
    ask.hidden = false; yes.focus();
  });
  no.addEventListener('click', function(){ ask.hidden = true; btn.focus(); });
  yes.addEventListener('click', function(){
    fetch('/api/clear', {method:'POST', cache:'no-store',
                         headers:{'Content-Type':'application/json'}, body:'{}'})
      .then(function(r){
        return r.json().then(function(j){ return {ok:r.ok, j:j}; },
                             function(){ return {ok:r.ok, j:{}}; });
      })
      .then(function(res){
        ask.hidden = true;
        if(!res.ok){ showErr(res.j.error || 'Could not clear.'); return; }
        var full = document.getElementById('logfull');
        if(full){ full.value = ''; full.hidden = true; }
        showOk('Cleared for a new run. The settings on this page, and ' +
               'anything already loaded into it, are as they were.');
        if(typeof poll === 'function') poll();
      }, function(){
        ask.hidden = true;
        showErr('Could not reach the module to clear it. Is it still running?');
      });
  });
})();
/* /DC-LOG */
/* DC-TONE 1: the color of a finished run (1.0.1). Green (done): the state
   matches what the operator intended. Amber: it finished, with problems to
   look at. Red (error): it ended in error, or nothing it attempted
   succeeded. The module decides, in s.outcome; this only shows it. Shared
   by every module with a log and duplicated verbatim. */
function logTone(s){
  if(!s) return '';
  if(s.phase === 'error') return 'error';
  if(s.phase !== 'done') return '';
  if(s.outcome === 'amber') return 'amber';
  if(s.outcome === 'red') return 'error';
  return 'done';
}
/* /DC-TONE */
const FORM_IDS=__FORM_FIELDS__;
/* DC-FORM 1: the page's settings, remembered across launches (1.0.1).
   Every field named in FORM_IDS (the module's FORM_FIELDS, defined by the
   page before this block) is sent to the module as it changes, and put
   back when the page loads from a file the module keeps beside the suite's
   configuration. A choice whose option has not loaded yet is put back when
   it appears. Shared by every module that runs a job and duplicated
   verbatim. A page may define formParents() (its checked structures) and
   formRestoredHook(form) (what its own controls need afterwards). Every
   page's poll() calls formSeen(s) with the state it just read. */
var formRestored = false, formTimer = null, formPending = {};
function formState(){
  var fields = {};
  FORM_IDS.forEach(function(id){
    var el = document.getElementById(id); if(!el) return;
    fields[id] = (el.type === 'checkbox' || el.type === 'radio') ? el.checked : el.value;
  });
  return {fields: fields,
          parents: (typeof formParents === 'function') ? formParents() : []};
}
function saveForm(){
  if(!formRestored) return;      /* never overwrite what is about to load */
  clearTimeout(formTimer);
  formTimer = setTimeout(function(){
    fetch('/api/form', {method:'POST', cache:'no-store',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify(formState())});
  }, 400);
}
function formHasOption(el, v){
  if(!el.options) return true;
  for(var i = 0; i < el.options.length; i++){
    if(el.options[i].value === v) return true;
  }
  return false;
}
function formFire(el){
  if(el.dispatchEvent && typeof Event === 'function') el.dispatchEvent(new Event('change'));
}
function restoreForm(form){
  var changed = [];
  if(form && form.fields){
    Object.keys(form.fields).forEach(function(id){
      if(FORM_IDS.indexOf(id) < 0) return;
      var el = document.getElementById(id); if(!el) return;
      var v = form.fields[id];
      if(el.type === 'checkbox' || el.type === 'radio'){ el.checked = !!v; }
      else if(formHasOption(el, String(v))){ el.value = String(v); }
      else { formPending[id] = String(v); return; }
      changed.push(el);
    });
  }
  formRestored = true;
  FORM_IDS.forEach(function(id){
    var el = document.getElementById(id); if(!el) return;
    el.addEventListener('change', saveForm);
    el.addEventListener('input', saveForm);
  });
  changed.forEach(function(el){ if(el.type !== 'radio' || el.checked) formFire(el); });
  if(typeof formRestoredHook === 'function') formRestoredHook(form);
}
function formRetryPending(){
  Object.keys(formPending).forEach(function(id){
    var el = document.getElementById(id);
    if(!el || !formHasOption(el, formPending[id])) return;
    el.value = formPending[id];
    delete formPending[id];
    formFire(el);
  });
}
function formSeen(s){
  if(!formRestored){ restoreForm(s && s.form); return; }
  formRetryPending();
}
/* /DC-FORM */
/* DC-BROWSE 1: Browse... beside every path field (1.0.4). A button marked
   data-browse="folder|file|files" and data-for="<field id>" asks the module
   to open this computer's own dialog; the choice fills the field (a path
   list gains the chosen files, skipping any already listed) and fires the
   field's input and change events, so the page saves and reacts as if the
   path had been typed. Buttons stay hidden when the computer has no dialog,
   and the first path field says why. Shared by every module with a path
   field and duplicated verbatim. */
var browseState = {mechanism: null, none: '', busy: false};
var BROWSE_NL = String.fromCharCode(10);
function browseJoin(existing, picked){
  var lines = String(existing || '').split(BROWSE_NL)
    .map(function(s){ return s.trim(); })
    .filter(function(s){ return s.length > 0; });
  (picked || []).forEach(function(p){ if(lines.indexOf(p) < 0) lines.push(p); });
  return lines.join(BROWSE_NL);
}
function browseStartFrom(kind, value){
  if(kind !== 'files') return String(value || '').trim();
  var lines = browseJoin(value, []).split(BROWSE_NL);
  return lines[lines.length - 1] || '';
}
function browseButtons(){
  if(typeof document === 'undefined' || !document.querySelectorAll) return [];
  return Array.prototype.slice.call(document.querySelectorAll('button[data-browse]'));
}
function browseField(btn){ return document.getElementById(btn.getAttribute('data-for')); }
function browseSay(btn, text, tone){
  var el = document.getElementById(btn.getAttribute('data-for') + '-browsemsg');
  if(!el) return;
  el.textContent = text || '';
  el.className = 'browse-msg' + (tone ? ' dc-' + tone : '');
}
function browseSync(){
  browseButtons().forEach(function(btn){
    var field = browseField(btn);
    btn.hidden = !browseState.mechanism;
    btn.disabled = browseState.busy || !field || !!field.disabled || !!field.readOnly;
  });
}
function browseFire(el, type){
  if(el.dispatchEvent && typeof Event === 'function') el.dispatchEvent(new Event(type));
}
function browseApply(btn, paths){
  var field = browseField(btn);
  if(!field || !paths || !paths.length) return 0;
  var before = field.value;
  if(btn.getAttribute('data-browse') === 'files'){
    field.value = browseJoin(field.value, paths);
  } else {
    field.value = paths[0];
  }
  browseFire(field, 'input');
  browseFire(field, 'change');
  if(field.focus) field.focus();
  return field.value === before ? 0 : 1;
}
function browseClick(btn){
  var field = browseField(btn);
  if(!field || field.disabled || field.readOnly || browseState.busy
     || !browseState.mechanism) return Promise.resolve(null);
  var kind = btn.getAttribute('data-browse');
  var label = btn.textContent;
  browseState.busy = true;
  browseSync();
  btn.textContent = 'Choosing…';
  browseSay(btn, 'A dialog is open. If you do not see it, it may be behind this browser window.', 'info');
  return fetch('/api/browse', {method:'POST', cache:'no-store',
      headers:{'Content-Type':'application/json'},
      body: JSON.stringify({kind: kind, start: browseStartFrom(kind, field.value),
                            title: btn.getAttribute('data-title') || ''})})
    .then(function(r){ return r.json(); })
    .then(function(j){
      if(j && j.error){ browseSay(btn, j.error, 'bad'); }
      else if(!j || j.cancelled || !j.paths || !j.paths.length){
        browseSay(btn, 'Nothing was chosen; the field is unchanged.', 'info');
      } else if(kind === 'files'){
        var had = browseJoin(field.value, []).split(BROWSE_NL).filter(function(s){ return s; }).length;
        browseApply(btn, j.paths);
        var now = browseJoin(field.value, []).split(BROWSE_NL).filter(function(s){ return s; }).length;
        var added = now - had, skipped = j.paths.length - added;
        browseSay(btn, added + (added === 1 ? ' path added' : ' paths added')
          + (skipped ? '; ' + skipped + ' already listed' : '') + '.', 'ok');
      } else {
        browseApply(btn, j.paths);
        browseSay(btn, '', '');
      }
      return j;
    })
    .catch(function(){
      browseSay(btn, 'The module did not answer the Browse request. Is it still running?', 'bad');
      return null;
    })
    .then(function(j){
      browseState.busy = false;
      btn.textContent = label;
      browseSync();
      return j;
    });
}
function browseInit(){
  var buttons = browseButtons();
  if(!buttons.length) return;
  buttons.forEach(function(btn){
    btn.addEventListener('click', function(){ browseClick(btn); });
  });
  if(typeof setInterval === 'function') setInterval(browseSync, 500);
  browseSync();
  fetch('/api/browse', {cache:'no-store'})
    .then(function(r){ return r.json(); })
    .then(function(j){
      browseState.mechanism = (j && j.mechanism) || null;
      browseState.none = (j && j.none) || '';
      browseSync();
      if(!browseState.mechanism && browseState.none) browseSay(buttons[0], browseState.none, 'info');
    })
    .catch(function(){});
}
browseInit();
/* /DC-BROWSE */
/* DC-PICK 1: the parents checked, shown by name under the count, each
   with its own Remove, and Clear all. A page can reopen with parents
   already checked, so the list says what a run will use without a
   search. The page supplies checked (a Set) and renderList(), and its
   updateCount() calls renderPicked(). */
function renderPicked(){
  const ul=document.getElementById("picked"), clr=document.getElementById("pickclear");
  ul.innerHTML='';
  [...checked].sort().forEach(ctx=>{
    const li=document.createElement('li');
    const name=document.createElement('span'); name.textContent=ctx;
    const b=document.createElement('button');
    b.type='button'; b.className='secondary small'; b.textContent='Remove';
    b.setAttribute('aria-label','Remove '+ctx);
    b.addEventListener('click',()=>pickRemove(ctx));
    li.append(name,b); ul.append(li);
  });
  ul.hidden=!checked.size;
  clr.disabled=!checked.size;
}
function pickRemove(ctx){
  const at=[...checked].sort().indexOf(ctx);
  checked.delete(ctx); renderList();
  const left=document.getElementById("picked").querySelectorAll('button');
  if(left.length) left[Math.min(at,left.length-1)].focus();
  else document.getElementById("filter").focus();
}
function pickClear(){
  checked.clear(); renderList();
  document.getElementById("filter").focus();
}
document.getElementById("pickclear").addEventListener('click',pickClear);
/* /DC-PICK */

(function(){
  const box = logEl(), btn = document.getElementById('logcopy');
  if(btn) btn.addEventListener('click', copyLog);
  /* The hold note has to react to scrolling too, not only to new lines:
     a reader who scrolls up while the job is quiet would otherwise get no
     indication that the log has stopped following. */
  if(box){
    box.addEventListener('scroll', logHeldNote);
    document.addEventListener('selectionchange', logHeldNote);
  }
})();

const $=id=>document.getElementById(id);
const repdir=$('repdir'),scanBtn=$('scan'),reports=$('reports'),loadBtn=$('load'),
      mapBtn=$('mapnow'),hiersum=$('hiersum'),modeall=$('modeall'),modesel=$('modesel'),
      selwrap=$('selwrap'),filter=$('filter'),list=$('list'),selcount=$('selcount'),
      rootCb=$('root'),outdir=$('outdir'),go=$('go'),pauseBtn=$('pause'),
      stopBtn=$('stop'),status=$('status'),prog=$('prog'),logBox=$('log');
let paused=false, hierVersion=0, hierLoaded=false, nodes=[], checked=new Set();

async function api(path,body){
  const r=await fetch(path,{method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body||{})});
  let j={}; try{ j=await r.json(); }catch(e){}
  return {ok:r.ok, j};
}

scanBtn.addEventListener('click', async ()=>{
  clearErr();   // a fixed problem takes its message down
  const {ok,j}=await api('/api/reports/scan',{folder:repdir.value.trim()});
  if(!ok){flashErr(j.error||'Scan failed.');return;}
  reports.innerHTML='';
  if(!j.reports.length){
    reports.append(new Option('— no hierarchy reports found —',''));
    reports.disabled=true; loadBtn.disabled=true;
    flashErr('No DC_Hierarchy_Report_*.xlsx files in that folder.');
    return;
  }
  j.reports.forEach(r=>reports.append(new Option(r.name+'  ('+r.modified+')',r.path)));
  reports.disabled=false; loadBtn.disabled=false;
  flash(j.reports.length+' report(s) found — pick one and click Load report.');
});

loadBtn.addEventListener('click', async ()=>{
  clearErr();   // a fixed problem takes its message down
  if(!reports.value){flashErr('Pick a report first.');return;}
  const {ok,j}=await api('/api/reports/load',{path:reports.value});
  if(!ok){flashErr(j.error||'Could not load that report.');return;}
  poll();
});

mapBtn.addEventListener('click', async ()=>{
  clearErr();   // a fixed problem takes its message down
  const {ok,j}=await api('/api/map',{out_dir:outdir.value.trim()});
  if(!ok){flashErr(j.error||'Could not start mapping.');return;}
  poll();
});

modeall.addEventListener('change',syncScope);
modesel.addEventListener('change',syncScope);
function syncScope(){ selwrap.hidden=!modesel.checked; }

filter.addEventListener('input',renderList);

function renderList(){
  const q=filter.value.trim().toLowerCase();
  list.innerHTML='';
  nodes.filter(n=>!q||n.ctx.toLowerCase().includes(q)).slice(0,400).forEach(n=>{
    const item=document.createElement('div'); item.className='item';
    const cb=document.createElement('input');
    cb.type='checkbox'; cb.id='cb_'+n.ctx; cb.checked=checked.has(n.ctx);
    cb.addEventListener('change',()=>{
      cb.checked?checked.add(n.ctx):checked.delete(n.ctx); updateCount();});
    const lab=document.createElement('label');
    lab.htmlFor=cb.id; lab.style.margin='0'; lab.textContent=n.ctx;
    const meta=document.createElement('span'); meta.className='meta';
    meta.textContent=(n.type||'—')+' · Level '+n.level+
      (n.desc?' · '+n.desc+' beneath':'');
    item.append(cb,lab,meta); list.append(item);
  });
  if(!list.children.length){
    const p=document.createElement('div'); p.className='item';
    p.textContent=nodes.length?'No structures match that filter.':'Load or map a hierarchy first.';
    list.append(p);
  }
  updateCount();
}
function updateCount(){ selcount.textContent=checked.size+' parent(s) checked.'; renderPicked(); }

go.addEventListener('click', async ()=>{
  clearErr();   // a fixed problem takes its message down
  const mode=modesel.checked?'selected':'all';
  if(mode==='selected'&&!checked.size){flashErr('Check at least one parent structure.');return;}
  go.disabled=true;
  const {ok,j}=await api('/api/start',{
    out_dir:outdir.value.trim(), mode:mode,
    parents:[...checked], regen_root:rootCb.checked});
  if(!ok){flashErr(j.error||'Could not start.');go.disabled=false;return;}
  poll();
});

pauseBtn.addEventListener('click', async ()=>{
  const r=await api('/api/pause',{paused:!paused});
  if(r.ok) poll();
});

stopBtn.addEventListener('click', async ()=>{
  if(!confirm('Stop the job? A partial run log will still be written.'))return;
  const r=await api('/api/stop');
  if(r.ok) poll();
});

/* ---- dismissible contextual messages -----------------------------------
   showErr() paints the callout above the status line and leaves it there;
   only the X (or the next action that clears it) takes it down. Never put a
   contextual error in #status: the poller rewrites that element every 1.5 s
   and the message would vanish before it could be read. showNote() is the
   same callout in a neutral tone, for non-error feedback that the user also
   needs time to read. */
const cerrBox=document.getElementById('cerr'),
      cerrMsg=document.getElementById('cerr-msg'),
      cerrX=document.getElementById('cerr-x');
/* Three tones, from the suite's one palette (DC-PALETTE): an error or
   warning is red, a success is green, an instruction is gray. */
function showMsg(msg,isError,isOk){
  cerrMsg.textContent=msg;
  cerrBox.classList.toggle('notice',!isError&&!isOk);
  cerrBox.classList.toggle('ok',!isError&&!!isOk);
  cerrBox.classList.add('show');
  cerrBox.scrollIntoView({block:'nearest'});
}
function showErr(msg){ showMsg(msg,true); }
function showNote(msg){ showMsg(msg,false); }
function showOk(msg){ showMsg(msg,false,true); }
function clearErr(){ cerrBox.classList.remove('show'); cerrMsg.textContent=''; }
cerrX.addEventListener('click',clearErr);
/* Inline message spans (registry / template / endpoint rows). Errors get a
   close button and stay; only confirmations fade on the timer. */
const _msgTimers=new WeakMap();
function setMsg(el,text,isError,isOk){
  const t=_msgTimers.get(el); if(t){clearTimeout(t); _msgTimers.delete(el);}
  el.textContent='';
  if(!text) return;
  const span=document.createElement('span'); span.textContent=text;
  span.className=isError?'dc-bad':(isOk?'dc-ok':'dc-info');
  el.appendChild(span);
  if(isError){
    const x=document.createElement('button');
    x.type='button'; x.className='msg-x'; x.innerHTML='&times;';
    x.setAttribute('aria-label','Dismiss this message');
    x.addEventListener('click',()=>{el.textContent='';});
    el.appendChild(x);
  }else{
    _msgTimers.set(el,setTimeout(()=>{el.textContent='';},4000));
  }
}
/* flash() = a contextual notice; flashErr() = a contextual error. Both go
   to the dismissible #cerr callout and stay until the user clears them.
   They must never be written to #status — the poller owns that element. */
function flash(msg){ showNote(msg); }
function flashErr(msg){ showErr(msg); }

async function refreshHierarchy(){
  const j=await (await fetch('/api/hierarchy')).json();
  nodes=j.nodes||[]; checked.clear(); renderList();
}

async function poll(){
  const s=await (await fetch('/api/state')).json();
  renderLog(s.log); formSeen(s); logStateSeen(s);
  paused=!!s.paused;
  pauseBtn.textContent=paused?'Resume':'Pause';
  const running=['starting','mapping','regenerating','writing'].includes(s.phase);
  hierLoaded=!!(s.hier&&s.hier.loaded);
  if(hierLoaded&&s.hier.version!==hierVersion){
    hierVersion=s.hier.version; await refreshHierarchy();
  }
  if(hierLoaded){
    hiersum.className='loaded';
    hiersum.textContent=s.hier.count+' structures · deepest level '+
      s.hier.max_level+' · '+s.hier.source;
  }
  go.disabled=running||!hierLoaded;
  mapBtn.disabled=running;
  loadBtn.disabled=running||!reports.value;
  scanBtn.disabled=running;
  pauseBtn.disabled=!running; stopBtn.disabled=!running;
  const p=s.progress||{};
  if(running&&p.total>0){prog.hidden=false;prog.max=p.total;prog.value=p.current;}
  else prog.hidden=true;
  const counts=p.total>0?' ('+p.current+'/'+p.total+')':'';
  const msg=p.msg?' — '+p.msg:'';
  let links='';
  if(s.last_file) links+='<br><a href="/download"'+(s.last_file?' data-path="'+logAttr(s.last_file)+'"':'')+'>Download run log</a>';
  if(s.report_file) links+='<br><a href="/download-report"'+(s.report_file?' data-path="'+logAttr(s.report_file)+'"':'')+'>Download hierarchy report</a>';
  if(s.phase==='done'){
    logShow(logTone(s),'Done: '+esc(s.summary)+links);
  }else if(s.phase==='error'){
    logShow('error','Error: '+esc(s.summary)+links);
  }else if(s.phase==='idle'){
    logShow('',esc(hierLoaded
        ?'Idle — choose the scope, then Start regeneration.'
        :'Idle — load or map a hierarchy first.'));
  }else{
    logShow('',esc((paused?'Paused':cap(s.phase))+counts+msg));
  }
}
const esc=t=>t.replace(/&/g,'&amp;').replace(/</g,'&lt;');
const cap=t=>t.charAt(0).toUpperCase()+t.slice(1)+'…';
renderList(); poll(); setInterval(poll,1500);
</script>
</body></html>"""


def contrast_text(hex_color: str) -> str:
    """White or black header text, whichever meets contrast on hex_color."""
    h = hex_color.lstrip("#")
    try:
        r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return "#ffffff"
    lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return "#000000" if lum > 140 else "#ffffff"


def build_page(session: dict) -> bytes:
    brand = session.get("branding", {})
    colors = brand.get("colors", {})
    primary = colors.get("primary", FALLBACK_BRAND["primary"])
    page = PAGE
    for token, value in {
        "__FORM_FIELDS__": json.dumps(list(FORM_FIELDS)),
        "__NAME__": MANIFEST["name"],
        "__SUITE__": brand.get("suite_name", "DC Admin Suite"),
        "__INSTITUTION__": brand.get("institution", ""),
        "__PRIMARY__": primary,
        "__ACCENT__": colors.get("accent", FALLBACK_BRAND["accent"]),
        "__ONPRIMARY__": contrast_text(primary),
        "__HUB__": session.get("hub_url", "#"),
        "__BASE_URL__": session.get("base_url", ""),
    }.items():
        page = page.replace(token, value)
    return page.encode("utf-8")


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
XLSX_MIME = ("application/vnd.openxmlformats-officedocument"
             ".spreadsheetml.sheet")


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]", "")


# ---- DC-FOLDER 1 -----------------------------------------------------------
# Folder fields carry no default (1.0.1). The pages used to fill every folder
# field with ~/Desktop, a guess that goes wrong on a Windows computer whose
# Desktop is redirected to OneDrive: a report lands in a folder the operator
# does not see as the Desktop. Every folder a request names is judged here,
# and the message names the field the way the page labels it. Duplicated
# verbatim into every module with a folder field (modules are standalone);
# _verify_pages.py checks that the copies agree and drives each one.
def folder_error(label, path, optional=False):
    """"" when `path` names an existing folder, or is blank and the field is
    optional. Otherwise a message that names the field."""
    if not path:
        if optional:
            return ""
        return ("The \u201c{}\u201d field is empty — choose a folder "
                "(it must exist already).".format(label))
    if not os.path.isdir(path):
        return ("The folder in \u201c{}\u201d does not exist: {} — "
                "create it first, or choose another.".format(label, path))
    return ""
# ---- /DC-FOLDER ------------------------------------------------------------


# ---- DC-BROWSE 1 ----------------------------------------------------------
# A Browse... button beside every path field (1.0.4). The page asks this
# module, and the module opens the operating system's own dialog on this
# computer: osascript on macOS, PowerShell on Windows, tkinter otherwise.
# On Windows the dialog is the shell's own file dialog (IFileOpenDialog,
# which also picks folders), owned by an invisible always-on-top window
# that is shown first: Windows will not bring a background process's
# window to the front, but a dialog owned by a shown topmost window stays
# above ordinary windows such as the browser.
# The text field stays; the button only fills it. The start folder and the
# title travel as arguments or environment variables, never inside the
# dialog's script text. One dialog at a time per module. Duplicated
# verbatim into every module with a path field (modules are standalone);
# _verify_pages.py checks that the copies agree and drives each one with
# the dialog faked.
import base64 as _browse_b64
import shutil as _browse_shutil
import subprocess as _browse_subprocess

BROWSE_KINDS = ("folder", "file", "files")
BROWSE_TIMEOUT = 600          # seconds a dialog may stay open
BROWSE_CANCELLED = 3          # exit status the PowerShell and tkinter scripts use
BROWSE_NONE = ("No file dialog is available on this computer (osascript, "
               "PowerShell and tkinter were each looked for). Type the path "
               "into the field instead.")
BROWSE_BUSY = ("A dialog is already open for this module. Choose or cancel "
               "there first; it may be behind the browser window.")
_BROWSE = {"mechanism": None}
_BROWSE_LOCK = threading.Lock()
_BROWSE_OPEN = threading.Lock()

_BROWSE_OSA = """on run argv
set startPath to item 1 of argv
set promptText to item 2 of argv
set mode to item 3 of argv
activate
try
set loc to (POSIX file startPath) as alias
on error
set loc to path to home folder
end try
if mode is "folder" then
return POSIX path of (choose folder with prompt promptText default location loc)
else if mode is "file" then
return POSIX path of (choose file with prompt promptText default location loc)
else
set picked to choose file with prompt promptText default location loc with multiple selections allowed
set out to ""
repeat with f in picked
set out to out & (POSIX path of f) & linefeed
end repeat
return out
end if
end run
"""

_BROWSE_PS = """$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
# COMPILE-START
Add-Type -Language CSharp -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class DcPicker {
  [ComImport, Guid("DC1C5A9C-E88A-4dde-A5A1-60F82A20AEF7")]
  class FileOpenDialogRCW {}
  [ComImport, Guid("d57c7288-d4ad-4768-be02-9d969532d960"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IFileOpenDialog {
    [PreserveSig] int Show(IntPtr owner);
    void SetFileTypes(uint count, IntPtr types);
    void SetFileTypeIndex(uint index);
    void GetFileTypeIndex(out uint index);
    void Advise(IntPtr events, out uint cookie);
    void Unadvise(uint cookie);
    void SetOptions(uint fos);
    void GetOptions(out uint fos);
    void SetDefaultFolder(IShellItem item);
    void SetFolder(IShellItem item);
    void GetFolder(out IShellItem item);
    void GetCurrentSelection(out IShellItem item);
    void SetFileName([MarshalAs(UnmanagedType.LPWStr)] string name);
    void GetFileName([MarshalAs(UnmanagedType.LPWStr)] out string name);
    void SetTitle([MarshalAs(UnmanagedType.LPWStr)] string title);
    void SetOkButtonLabel([MarshalAs(UnmanagedType.LPWStr)] string text);
    void SetFileNameLabel([MarshalAs(UnmanagedType.LPWStr)] string text);
    void GetResult(out IShellItem item);
    void AddPlace(IShellItem item, int place);
    void SetDefaultExtension([MarshalAs(UnmanagedType.LPWStr)] string ext);
    void Close(int hr);
    void SetClientGuid(ref Guid guid);
    void ClearClientData();
    void SetFilter(IntPtr filter);
    void GetResults(out IShellItemArray items);
    void GetSelectedItems(out IShellItemArray items);
  }
  [ComImport, Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IShellItem {
    void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
    void GetParent(out IShellItem item);
    void GetDisplayName(uint sigdn, out IntPtr name);
    void GetAttributes(uint mask, out uint attrs);
    void Compare(IShellItem item, uint hint, out int order);
  }
  [ComImport, Guid("B63EA76D-1F85-456F-A19C-48159EFA858B"),
   InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
  interface IShellItemArray {
    void BindToHandler(IntPtr pbc, ref Guid bhid, ref Guid riid, out IntPtr ppv);
    void GetPropertyStore(int flags, ref Guid riid, out IntPtr ppv);
    void GetPropertyDescriptionList(IntPtr key, ref Guid riid, out IntPtr ppv);
    void GetAttributes(int flags, uint mask, out uint attrs);
    void GetCount(out uint count);
    void GetItemAt(uint index, out IShellItem item);
    void EnumItems(out IntPtr items);
  }
  [DllImport("shell32.dll", CharSet = CharSet.Unicode, PreserveSig = false)]
  static extern void SHCreateItemFromParsingName(string path, IntPtr pbc,
      ref Guid riid, out IShellItem item);
  const uint SIGDN_FILESYSPATH = 0x80058000;
  const int CANCELLED = unchecked((int)0x800704C7);
  static string PathOf(IShellItem item) {
    IntPtr p;
    item.GetDisplayName(SIGDN_FILESYSPATH, out p);
    try { return Marshal.PtrToStringUni(p); } finally { Marshal.FreeCoTaskMem(p); }
  }
  public static string[] Pick(IntPtr owner, string kind, string start, string title) {
    IFileOpenDialog d = (IFileOpenDialog)new FileOpenDialogRCW();
    uint fos;
    d.GetOptions(out fos);
    fos |= 0x40 | 0x800;              /* file system only; the path must exist */
    if (kind == "folder") fos |= 0x20; /* pick folders */
    else fos |= 0x1000;                /* the file must exist */
    if (kind == "files") fos |= 0x200; /* several at once */
    d.SetOptions(fos);
    if (!String.IsNullOrEmpty(title)) d.SetTitle(title);
    if (!String.IsNullOrEmpty(start)) {
      try {
        Guid iid = new Guid("43826D1E-E718-42EE-BC55-A1E261C37BFE");
        IShellItem folder;
        SHCreateItemFromParsingName(start, IntPtr.Zero, ref iid, out folder);
        d.SetFolder(folder);
      } catch (Exception) { }
    }
    int hr = d.Show(owner);
    if (hr == CANCELLED) return null;
    if (hr != 0) Marshal.ThrowExceptionForHR(hr);
    if (kind == "files") {
      IShellItemArray items;
      d.GetResults(out items);
      uint n;
      items.GetCount(out n);
      string[] paths = new string[n];
      for (uint i = 0; i < n; i++) {
        IShellItem item;
        items.GetItemAt(i, out item);
        paths[i] = PathOf(item);
      }
      return paths;
    }
    IShellItem one;
    d.GetResult(out one);
    return new string[] { PathOf(one) };
  }
}
'@
# COMPILE-END
$owner = New-Object System.Windows.Forms.Form
$owner.TopMost = $true
$owner.ShowInTaskbar = $false
$owner.FormBorderStyle = 'None'
$owner.Opacity = 0
$owner.StartPosition = 'CenterScreen'
$owner.Size = New-Object System.Drawing.Size(1, 1)
$owner.Show()
$owner.Activate()
try {
  $got = [DcPicker]::Pick($owner.Handle, $env:DC_BROWSE_KIND,
                          $env:DC_BROWSE_START, $env:DC_BROWSE_TITLE)
} catch {
  [Console]::Error.WriteLine($_.Exception.Message)
  exit 1
} finally {
  $owner.Close()
  $owner.Dispose()
}
if ($null -eq $got -or $got.Count -eq 0) { exit 3 }
[Console]::Out.Write(($got -join [Environment]::NewLine))
"""

_BROWSE_TK = """import os, sys
import tkinter
from tkinter import filedialog
root = tkinter.Tk()
root.withdraw()
root.attributes('-topmost', True)
kind = os.environ.get('DC_BROWSE_KIND', 'folder')
opts = dict(parent=root, title=os.environ.get('DC_BROWSE_TITLE', ''),
            initialdir=os.environ.get('DC_BROWSE_START', ''))
if kind == 'folder':
    got = filedialog.askdirectory(mustexist=True, **opts)
    got = [got] if got else []
elif kind == 'file':
    got = filedialog.askopenfilename(**opts)
    got = [got] if got else []
else:
    got = list(filedialog.askopenfilenames(**opts))
root.destroy()
if not got:
    sys.exit(3)
sys.stdout.buffer.write(chr(10).join(got).encode('utf-8'))
"""


def browse_kind_error(kind):
    """"" for a kind the dialogs know; otherwise a message (contract 11:
    the one validator both endpoints use)."""
    if kind in BROWSE_KINDS:
        return ""
    return "Unknown Browse request {!r}: expected one of {}.".format(
        kind, ", ".join(BROWSE_KINDS))


def start_folder(value):
    """Where a dialog opens: the field's folder if it exists; for a file or
    a path that does not exist yet, its nearest existing parent; otherwise
    the home folder. A relative path is not guessed at."""
    home = os.path.expanduser("~")
    path = os.path.expanduser((value or "").strip())
    if not path or not os.path.isabs(path):
        return home
    if os.path.isdir(path):
        return path
    cur = os.path.dirname(path)
    while cur and not os.path.isdir(cur):
        up = os.path.dirname(cur)
        if up == cur:
            break
        cur = up
    return cur if cur and os.path.isdir(cur) else home


def _browse_tk_works():
    try:
        done = _browse_subprocess.run(
            [sys.executable, "-c",
             "import tkinter; r = tkinter.Tk(); r.withdraw(); r.destroy()"],
            capture_output=True, timeout=20)
    except (OSError, _browse_subprocess.SubprocessError):
        return False
    return done.returncode == 0


def browse_mechanism():
    """The dialog this computer can show: "osascript", "powershell",
    "tkinter", or "" for none. Looked for once, on first use."""
    with _BROWSE_LOCK:
        if _BROWSE["mechanism"] is None:
            if sys.platform == "darwin" and _browse_shutil.which("osascript"):
                found = "osascript"
            elif os.name == "nt" and (_browse_shutil.which("powershell")
                                      or _browse_shutil.which("pwsh")):
                found = "powershell"
            elif _browse_tk_works():
                found = "tkinter"
            else:
                found = ""
            _BROWSE["mechanism"] = found
        return _BROWSE["mechanism"]


def browse_command(mechanism, kind, start, title):
    """(argv, extra environment, stdin bytes) for one dialog. The start
    folder and title are arguments or environment, never script text."""
    env = {"DC_BROWSE_KIND": kind, "DC_BROWSE_START": start,
           "DC_BROWSE_TITLE": title}
    if mechanism == "osascript":
        return (["osascript", "-", start, title, kind], {},
                _BROWSE_OSA.encode("utf-8"))
    if mechanism == "powershell":
        exe = _browse_shutil.which("powershell") or _browse_shutil.which(
            "pwsh") or "powershell"
        code = _browse_b64.b64encode(_BROWSE_PS.encode("utf-16-le")).decode(
            "ascii")
        return ([exe, "-NoProfile", "-NonInteractive", "-STA",
                 "-EncodedCommand", code], env, None)
    return ([sys.executable, "-c", _BROWSE_TK], env, None)


def _browse_clean(path, mechanism):
    path = path.strip()
    if mechanism == "osascript" and len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/") or "/"
    return path


def pick_paths(mechanism, kind, start, title):
    """Open one dialog. {"paths": [...]}, {"cancelled": True}, or
    {"error": message}. Cancel is not an error."""
    argv, extra, stdin = browse_command(mechanism, kind, start, title)
    env = dict(os.environ)
    env.update(extra)
    try:
        done = _browse_subprocess.run(argv, input=stdin, capture_output=True,
                                      timeout=BROWSE_TIMEOUT, env=env)
    except _browse_subprocess.TimeoutExpired:
        return {"error": "Nothing was chosen within {} minutes, so the "
                         "dialog was closed. The field is unchanged."
                         .format(BROWSE_TIMEOUT // 60)}
    except OSError as e:
        return {"error": "The {} dialog could not be started: {}"
                         .format(mechanism, e)}
    said = done.stderr.decode("utf-8", "replace").strip()
    if done.returncode == BROWSE_CANCELLED or (
            mechanism == "osascript" and "-128" in said):
        return {"cancelled": True}
    if done.returncode != 0:
        last = said.splitlines()[-1] if said else "no message"
        return {"error": "The {} dialog ended with status {}: {}".format(
            mechanism, done.returncode, last[:300])}
    out = done.stdout.decode("utf-8", "replace")
    paths = [_browse_clean(p, mechanism) for p in out.splitlines()]
    paths = [p for p in paths if p]
    if not paths:
        return {"cancelled": True}
    if kind != "files":
        paths = paths[:1]
    return {"paths": paths}


def browse_status():
    """GET /api/browse: which dialog this computer offers ("" = none)."""
    mech = browse_mechanism()
    return {"mechanism": mech, "none": "" if mech else BROWSE_NONE}


def browse_request(handler):
    """POST /api/browse {kind, start, title}. Returns (payload, code)."""
    try:
        length = int(handler.headers.get("Content-Length", 0) or 0)
        if length > 65536:
            raise ValueError("request too large")
        body = json.loads(handler.rfile.read(length).decode("utf-8") or "{}")
        if not isinstance(body, dict):
            raise ValueError("expected a JSON object")
    except ValueError as e:
        return {"error": "Unreadable Browse request: {}".format(e)}, 400
    kind = body.get("kind")
    why = browse_kind_error(kind)
    if why:
        return {"error": why}, 400
    mech = browse_mechanism()
    if not mech:
        return {"error": BROWSE_NONE}, 409
    if not _BROWSE_OPEN.acquire(blocking=False):
        return {"error": BROWSE_BUSY}, 409
    try:
        title = str(body.get("title") or "Choose")[:200]
        start = start_folder(str(body.get("start") or ""))
        return pick_paths(mech, kind, start, title), 200
    finally:
        _BROWSE_OPEN.release()
# ---- /DC-BROWSE ------------------------------------------------------------


def request_allowed(handler) -> bool:
    """Reject requests that did not originate locally. The server binds to
    127.0.0.1, but a malicious web page could still POST here via DNS
    rebinding (bad Host header) or a cross-site form/fetch (foreign Origin
    header). Browsers always send Origin on cross-origin POSTs, so requiring
    a local-or-absent Origin plus a local Host closes both holes."""
    host = (handler.headers.get("Host") or "").rsplit(":", 1)[0].lower()
    if host not in _LOCAL_HOSTS:
        return False
    origin = handler.headers.get("Origin")
    if origin:
        if origin.lower() == "null":     # sandboxed/file: pages - reject
            return False
        if (urlparse(origin).hostname or "").lower() not in _LOCAL_HOSTS:
            return False
    return True


def make_handler(session: dict, page: bytes):
    class Handler(BaseHTTPRequestHandler):
        def _json(self, obj, code=200):
            body = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            length = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(length)) if length else {}

        def _running(self):
            with LOCK:
                return STATE["phase"] in RUNNING_PHASES

        def _send_file(self, path):
            if not path or not os.path.isfile(path):
                return self._json({"error": "No file available."}, 404)
            data = Path(path).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", XLSX_MIME)
            self.send_header("Content-Disposition",
                             'attachment; filename="{}"'
                             .format(os.path.basename(path)))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not request_allowed(self):
                return self._json({"error": "Forbidden (non-local request)."}, 403)
            if self.path == "/api/browse":
                return self._json(browse_status())
            if self.path == "/api/log":
                return send_run_log(self)
            if self.path == "/api/state":
                form_for_page()
                with LOCK:
                    return self._json(dict(STATE))
            if self.path == "/api/hierarchy":
                with LOCK:
                    model = MODEL
                if model is None:
                    return self._json({"nodes": []})
                nodes = [{"ctx": ctx,
                          "type": model["types"].get(ctx, ""),
                          "level": model["levels"][ctx],
                          "desc": model["desc_count"].get(ctx, 0)}
                         for ctx in sorted(model["levels"])]
                return self._json({"root": model["root"], "nodes": nodes})
            if self.path == "/download":
                with LOCK:
                    path = STATE["last_file"]
                return self._send_file(path)
            if self.path == "/download-report":
                with LOCK:
                    path = STATE["report_file"]
                return self._send_file(path)
            # default: the app page
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)

        def do_POST(self):
            if not request_allowed(self):
                return self._json({"error": "Forbidden (non-local request)."}, 403)
            if self.path == "/api/browse":
                payload, code = browse_request(self)
                return self._json(payload, code)
            if self.path == "/api/form":
                payload, code = remember_form_request(self)
                return self._json(payload, code)
            if self.path == "/api/clear":
                with LOCK:
                    busy = STATE["phase"] in RUNNING_PHASES
                if busy:
                    return self._json({"error": CLEAR_REFUSED}, 409)
                clear_for_new_run()
                return self._json({"ok": True})
            if self.path == "/api/reports/scan":
                try:
                    folder = os.path.expanduser(
                        str(self._body()["folder"]).strip())
                except (KeyError, ValueError, json.JSONDecodeError):
                    return self._json({"error": "Bad request."}, 400)
                err_ = folder_error("Reports folder", folder)
                if err_:
                    return self._json({"error": err_}, 400)
                return self._json({"reports": scan_reports(folder)})

            if self.path == "/api/reports/load":
                if self._running():
                    return self._json({"error": "A job is running."}, 409)
                try:
                    path = os.path.expanduser(
                        str(self._body()["path"]).strip())
                except (KeyError, ValueError, json.JSONDecodeError):
                    return self._json({"error": "Bad request."}, 400)
                if not path or not os.path.isfile(path):
                    return self._json(
                        {"error": "File does not exist: " + path}, 400)
                try:
                    rows = parse_report(path)
                    set_model(build_model(
                        rows, "loaded from " + os.path.basename(path)))
                except ValueError as e:
                    return self._json({"error": str(e)}, 400)
                log("Loaded hierarchy report: " + path)
                with LOCK:
                    return self._json({"ok": True, "hier": dict(STATE["hier"])})

            if self.path == "/api/map":
                if self._running():
                    return self._json({"error": "A job is already running."}, 409)
                try:
                    out_dir = os.path.expanduser(
                        str(self._body()["out_dir"]).strip())
                except (KeyError, ValueError, json.JSONDecodeError):
                    return self._json({"error": "Bad request."}, 400)
                err_ = folder_error("Output folder", out_dir)
                if err_:
                    return self._json({"error": err_}, 400)
                if not start_run(map_worker, (session, out_dir),
                                 events=(STOP_EVENT, PAUSE_EVENT)):
                    return self._json({"error": "A job is already running."}, 409)
                return self._json({"ok": True})

            if self.path == "/api/start":
                if self._running():
                    return self._json({"error": "A job is already running."}, 409)
                try:
                    req = self._body()
                    out_dir = os.path.expanduser(str(req["out_dir"]).strip())
                    mode = str(req.get("mode", "all"))
                    parents_sel = [str(p) for p in req.get("parents", [])]
                    regen_root = bool(req.get("regen_root", False))
                except (KeyError, ValueError, json.JSONDecodeError):
                    return self._json({"error": "Bad request."}, 400)
                if mode not in ("all", "selected"):
                    return self._json({"error": "Bad request."}, 400)
                err_ = folder_error("Output folder", out_dir)
                if err_:
                    return self._json({"error": err_}, 400)
                with LOCK:
                    loaded = MODEL is not None
                if not loaded:
                    return self._json(
                        {"error": "Load or map a hierarchy first."}, 400)
                if mode == "selected" and not parents_sel:
                    return self._json(
                        {"error": "Check at least one parent structure."}, 400)
                if not start_run(regen_worker, (session, out_dir, mode, parents_sel, regen_root),
                                 events=(STOP_EVENT, PAUSE_EVENT)):
                    return self._json({"error": "A job is already running."}, 409)
                return self._json({"ok": True})

            if self.path == "/api/pause":
                if not self._running():
                    return self._json({"error": "No job is running."}, 409)
                try:
                    req = self._body()
                    want_pause = bool(req.get("paused",
                                              not PAUSE_EVENT.is_set()))
                except (ValueError, json.JSONDecodeError):
                    return self._json({"error": "Bad request."}, 400)
                if want_pause:
                    PAUSE_EVENT.set()
                    log("Job paused.")
                else:
                    PAUSE_EVENT.clear()
                    log("Job resumed.")
                set_state(paused=want_pause)
                return self._json({"ok": True, "paused": want_pause})

            if self.path == "/api/stop":
                if not self._running():
                    return self._json({"error": "No job is running."}, 409)
                STOP_EVENT.set()
                PAUSE_EVENT.clear()
                set_state(paused=False)
                log("Stop requested by user.")
                return self._json({"ok": True})

            return self._json({"error": "Not found."}, 404)

        def log_message(self, *a):
            pass

    return Handler


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> None:
    parser = argparse.ArgumentParser(description=MANIFEST["name"])
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--session", default=str(DEFAULT_SESSION))
    args = parser.parse_args()

    session = load_session(Path(args.session))
    port = args.port or free_port()
    server = ThreadingHTTPServer(("127.0.0.1", port),
                                 make_handler(session, build_page(session)))
    url = "http://127.0.0.1:{}".format(port)
    print("{} running at {}".format(MANIFEST["name"], url))
    if args.port is None:  # standalone launch → open a browser ourselves
        threading.Timer(0.6, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.exit(0)


if __name__ == "__main__":
    main()
