"""Verification suite for Image Description Generator.

Run it from the suite root with the same Python that launches the suite:

    python3 modules/_verify_image_describer.py

The leading underscore keeps this file out of the module scanner, so it can
live beside what it tests without ever appearing on the Main Menu.

What is covered, and why each one is here rather than left to a real run:

  · usage parsing per provider, from captured SSE fixtures — the whole
    release rests on it, and a provider's shape cannot be checked by eye;
  · the endpoint round-trip, shell normalize() -> save -> module read,
    because THREE separate whitelists rebuild an endpoint dict and a field
    missing from any one of them is dropped in silence;
  · early-stop detection per provider, which is the defect a 78-image
    archival run exposed: seven replies ended mid-sentence and
    every one was saved and reported as a success;
  · reasoning-trace accounting, which is why that defect took two days to
    diagnose — Gemini bills thinking as output and counts it against the
    reply ceiling, but reports it outside candidatesTokenCount, so the
    report showed headroom that did not exist;
  · both branches of the prompt migration, including a whitespace-only
    difference, because the comparison is byte-exact by design;
  · the two quality flags against a run whose median is the point;
  · the client drift check between the two AI modules.
"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import dc_image_describer as M          # noqa: E402
# DC-FORM (1.0.1): a test must never write the operator's remembered form.
M.FORM_PATH = os.path.join(tempfile.mkdtemp(prefix="dcid-form-"), "f.json")
import dc_ocr_toolkit as OCR            # noqa: E402
OCR.FORM_PATH = os.path.join(tempfile.mkdtemp(prefix="dcocr-form-"), "f.json")
from app import ai_endpoints as SHELL   # noqa: E402


# ---------------------------------------------------------------------------
# A fake urlopen that replays a captured SSE stream.
# ---------------------------------------------------------------------------
class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


class StreamPatch(object):
    """Replay `lines` as the body of the next request, capturing the body
    that was sent so the request builders can be asserted on too."""

    def __init__(self, lines):
        self.payload = "".join(line + "\n" for line in lines).encode("utf-8")
        self.sent = None

    def __enter__(self):
        self._real = M.urllib.request.urlopen

        def fake(req, timeout=None):
            self.sent = json.loads(req.data.decode("utf-8"))
            return FakeResponse(self.payload)

        M.urllib.request.urlopen = fake
        OCR.urllib.request.urlopen = fake
        return self

    def __exit__(self, *a):
        M.urllib.request.urlopen = self._real
        OCR.urllib.request.urlopen = self._real
        return False


def ep(kind, **kw):
    base = {"name": kind, "kind": kind, "url": "https://example.invalid",
            "model": "test-model", "api_key": "k", "prompt_cache": False}
    base.update(kw)
    return base


REPLY = ("--- ALT TEXT ---\nA printed title page.\n\n"
         "--- TRANSCRIPTION ---\nLVX ET VERITAS\n\n"
         "--- NOTES ---\nUncertain: None.\n")


# ---------------------------------------------------------------------------
# 1. Usage capture, per provider, from captured stream shapes
# ---------------------------------------------------------------------------
class UsageParsing(unittest.TestCase):

    def test_anthropic(self):
        lines = [
            'data: {"type":"message_start","message":{"usage":'
            '{"input_tokens":1540,"cache_creation_input_tokens":0,'
            '"cache_read_input_tokens":700}}}',
            'data: {"type":"content_block_delta","delta":'
            '{"type":"text_delta","text":' + json.dumps(REPLY) + '}}',
            'data: {"type":"message_delta","usage":{"output_tokens":1266}}',
            'data: {"type":"message_stop"}',
        ]
        with StreamPatch(lines):
            text, usage = M.ai_generate(ep("anthropic"), "p", b"img")
        self.assertEqual(usage, {"in": 1540, "out": 1266, "think": 0, "cache_read": 700})
        self.assertIn("LVX ET VERITAS", text)

    def test_anthropic_cache_write_counts_as_input(self):
        lines = [
            'data: {"type":"message_start","message":{"usage":'
            '{"input_tokens":40,"cache_creation_input_tokens":860,'
            '"cache_read_input_tokens":0}}}',
            'data: {"type":"content_block_delta","delta":{"text":"x"}}',
            'data: {"type":"message_delta","usage":{"output_tokens":10}}',
            'data: {"type":"message_stop"}',
        ]
        with StreamPatch(lines):
            _t, usage = M.ai_generate(ep("anthropic"), "p", b"img")
        self.assertEqual(usage["in"], 900)
        self.assertEqual(usage["cache_read"], 0)

    def test_gemini_last_chunk_wins(self):
        lines = [
            'data: {"candidates":[{"content":{"parts":[{"text":"partial"}]}}],'
            '"usageMetadata":{"promptTokenCount":1500,'
            '"candidatesTokenCount":12}}',
            'data: {"candidates":[{"content":{"parts":[{"text":" done"}]}}],'
            '"usageMetadata":{"promptTokenCount":1548,'
            '"candidatesTokenCount":1048}}',
        ]
        with StreamPatch(lines):
            text, usage = M.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(usage, {"in": 1548, "out": 1048, "think": 0, "cache_read": 0})
        self.assertEqual(text, "partial done")

    def test_gemini_cached_tokens_are_taken_out_of_input(self):
        lines = [
            'data: {"candidates":[{"content":{"parts":[{"text":"x"}]}}],'
            '"usageMetadata":{"promptTokenCount":1548,'
            '"candidatesTokenCount":100,"cachedContentTokenCount":700}}',
        ]
        with StreamPatch(lines):
            _t, usage = M.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(usage, {"in": 848, "out": 100, "think": 0, "cache_read": 700})

    def test_openai(self):
        lines = [
            'data: {"choices":[{"delta":{"content":"hello"}}]}',
            'data: {"choices":[],"usage":{"prompt_tokens":1600,'
            '"completion_tokens":900,'
            '"prompt_tokens_details":{"cached_tokens":100}}}',
            'data: [DONE]',
        ]
        with StreamPatch(lines):
            text, usage = M.ai_generate(ep("openai"), "p", b"img")
        self.assertEqual(usage, {"in": 1500, "out": 900, "think": 0, "cache_read": 100})
        self.assertEqual(text, "hello")

    def test_provider_says_nothing(self):
        """No usage on the stream must be zeros, never a missing key."""
        lines = [
            'data: {"candidates":[{"content":{"parts":[{"text":"x"}]}}]}',
        ]
        with StreamPatch(lines):
            _t, usage = M.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(usage, {"in": 0, "out": 0, "think": 0, "cache_read": 0})

    def test_non_streaming_ping_reports_zeros(self):
        body = json.dumps({"content": [{"type": "text", "text": "OK"}]})
        with StreamPatch([body]) as sp:
            # the non-streaming path reads the whole body, not SSE lines
            sp.payload = body.encode("utf-8")
            text, usage = M.ai_generate(ep("anthropic"), "p", stream=False)
        self.assertEqual(text, "OK")
        self.assertEqual(usage, {"in": 0, "out": 0, "think": 0, "cache_read": 0})

    def test_retry_wrapper_passes_usage_through(self):
        lines = [
            'data: {"candidates":[{"content":{"parts":[{"text":"x"}]}}],'
            '"usageMetadata":{"promptTokenCount":10,'
            '"candidatesTokenCount":2}}',
        ]
        with StreamPatch(lines):
            text, usage, tries = M.ai_generate_with_retry(
                ep("gemini"), "p", b"img", "image/png", 2,
                lambda s: None, lambda m: None)
        self.assertEqual((text, tries), ("x", 0))
        self.assertEqual(usage["out"], 2)


# ---------------------------------------------------------------------------
# 2. Request builders — max_tokens, usage opt-in, cache ordering
# ---------------------------------------------------------------------------
class RequestBuilders(unittest.TestCase):

    def test_gemini_sets_an_output_ceiling(self):
        _u, _h, body = M.build_gemini_request(ep("gemini"), "p", b"i",
                                              max_tokens=300)
        self.assertEqual(body["generationConfig"]["maxOutputTokens"], 300)

    def test_gemini_defaults_when_none_supplied(self):
        _u, _h, body = M.build_gemini_request(ep("gemini"), "p", b"i")
        self.assertEqual(body["generationConfig"]["maxOutputTokens"],
                         M.DEFAULT_MAX_TOKENS)

    def test_openai_must_ask_for_usage(self):
        _u, _h, body = M.build_openai_request(ep("openai"), "p", b"i",
                                              stream=True, max_tokens=300)
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertEqual(body["max_tokens"], 300)

    def test_anthropic_puts_the_image_first_by_default(self):
        _u, _h, body = M.build_anthropic_request(ep("anthropic"), "p", b"i")
        blocks = body["messages"][0]["content"]
        self.assertEqual([b["type"] for b in blocks], ["image", "text"])
        self.assertNotIn("cache_control", blocks[1])

    def test_anthropic_cache_flag_reorders_and_marks(self):
        _u, _h, body = M.build_anthropic_request(
            ep("anthropic", prompt_cache=True), "p", b"i")
        blocks = body["messages"][0]["content"]
        self.assertEqual([b["type"] for b in blocks], ["text", "image"])
        self.assertEqual(blocks[0]["cache_control"], {"type": "ephemeral"})

    def test_the_runs_reply_limit_reaches_the_wire(self):
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"x"}]}}]}']
        entry = {"path": __file__, "name": "x.py", "rel": "x.py",
                 "ctx": "", "article": "", "title": "", "size": 1,
                 "admin_url": "", "sidecar": ""}
        # A stale max_tokens left in a profile by an older version must NOT
        # reach the wire: the run's limit (the job form) is the only one.
        profile = {"name": "Alt text only", "prompt": "p",
                   "max_alt_chars": 125, "max_tokens": 300}
        real_prepare = M.prepare_image
        M.prepare_image = lambda p, d, h: (b"img", "image/png", "")
        try:
            with StreamPatch(lines) as sp:
                M.describe_one(entry, ep("gemini"), profile, 2000, 0, False,
                               lambda s: None, lambda m: None,
                               max_tokens=2500)
            self.assertEqual(
                sp.sent["generationConfig"]["maxOutputTokens"], 2500)
            with StreamPatch(lines) as sp:
                M.describe_one(entry, ep("gemini"), profile, 2000, 0, False,
                               lambda s: None, lambda m: None)
            self.assertEqual(
                sp.sent["generationConfig"]["maxOutputTokens"],
                M.DEFAULT_REPLY_LIMIT)
        finally:
            M.prepare_image = real_prepare


# ---------------------------------------------------------------------------
# 3. Price round-trip: Settings -> file -> module -> report cell
# ---------------------------------------------------------------------------
class RegistryRoundTrip(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._real_dir = SHELL.settings_mod.CONFIG_DIR
        SHELL.settings_mod.CONFIG_DIR = self.tmp

    def tearDown(self):
        SHELL.settings_mod.CONFIG_DIR = self._real_dir
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_every_field_survives_all_three_whitelists(self):
        """normalize() and backfill_ai_config() in BOTH modules each rebuild
        an endpoint dict from named keys. A field missing from any one of
        them is dropped in silence, so this is tested end to end."""
        cand = {"endpoints": [dict(ep("anthropic"), name="Opus",
                                   prompt_cache=True)],
                "default": "Opus"}
        self.assertEqual(SHELL.validate(cand), "")
        SHELL.save(cand)
        raw = json.loads((self.tmp / "ai_endpoints.json")
                         .read_text(encoding="utf-8"))
        self.assertTrue(raw["endpoints"][0]["prompt_cache"])
        for mod in (M, OCR):
            got = mod.backfill_ai_config(raw)["endpoints"][0]
            self.assertTrue(got["prompt_cache"], mod.__name__)
            self.assertEqual(got["model"], "test-model", mod.__name__)

    def test_cost_estimation_is_gone(self):
        """Removed once the model choice was settled: the
        run reports tokens, and nothing anywhere prices them."""
        for mod in (M, OCR, SHELL):
            self.assertFalse(hasattr(mod, "endpoint_cost"), mod.__name__)
            self.assertFalse(hasattr(mod, "CACHE_READ_RATE"), mod.__name__)
        saved = SHELL.normalize({"endpoints": [
            dict(ep("gemini"), name="G", price_in=0.3, price_out=2.5)],
            "default": "G"})["endpoints"][0]
        self.assertNotIn("price_in", saved)
        self.assertNotIn("price_out", saved)
        self.assertNotIn("Est. Cost ($)", M.REPORT_HEADERS)

    def test_token_columns_are_kept(self):
        for col in ("In Tok", "Out Tok", "Cached Tok"):
            self.assertIn(col, M.REPORT_HEADERS)


# ---------------------------------------------------------------------------
# 4. Prompt migration — both branches
# ---------------------------------------------------------------------------
class PromptMigration(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        M.PROFILE_PATH = self.tmp / "image_describer.json"
        M._set_prompt_notice("")

    def tearDown(self):
        M.PROFILE_PATH = None
        M._set_prompt_notice("")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, prompt):
        M.PROFILE_PATH.write_text(json.dumps({
            "profiles": [{"name": "Archival", "description": "d",
                          "prompt": prompt, "max_alt_chars": 125}],
            "default": "Archival"}), encoding="utf-8")

    def test_untouched_v12_profile_is_upgraded_and_saved(self):
        """1.16.0: an unmodified Archival (v1.2 text) becomes Historical
        Texts, the default follows it, and the file is saved."""
        self._write(M.ARCHIVAL_PROMPT_V12)
        cfg = M.load_profiles()
        self.assertEqual([(p["name"], p["prompt"]) for p in cfg["profiles"]],
                         [("Historical Texts", M.HISTORICAL_TEXTS_PROMPT)])
        self.assertEqual(cfg["default"], "Historical Texts")
        self.assertEqual(M.take_prompt_notice(), "")
        on_disk = json.loads(M.PROFILE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["profiles"][0]["name"], "Historical Texts")
        self.assertEqual(on_disk["default"], "Historical Texts")

    def test_untouched_v13_profile_is_upgraded_too(self):
        self._write(M.ARCHIVAL_PROMPT)
        cfg = M.load_profiles()
        self.assertEqual(cfg["profiles"][0]["prompt"],
                         M.HISTORICAL_TEXTS_PROMPT)
        self.assertEqual(cfg["profiles"][0]["description"],
                         M.HISTORICAL_TEXTS_DESCRIPTION)
        self.assertEqual(M.take_prompt_notice(), "")

    def test_one_character_of_difference_is_left_alone(self):
        edited = M.ARCHIVAL_PROMPT_V12 + "!"
        self._write(edited)
        cfg = M.load_profiles()
        self.assertEqual(cfg["profiles"][0]["prompt"], edited)
        self.assertEqual(cfg["profiles"][0]["name"], "Archival")
        # 1.16.0: the factory profile is added beside the edited one.
        self.assertEqual([p["name"] for p in cfg["profiles"]],
                         ["Archival", "Historical Texts"])
        self.assertEqual(cfg["default"], "Archival")
        self.assertEqual(M.take_prompt_notice(), M.STALE_PROMPT_NOTICE)
        on_disk = json.loads(M.PROFILE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(on_disk["profiles"]), 2)

    def test_whitespace_only_difference_is_left_alone(self):
        edited = M.ARCHIVAL_PROMPT_V12.replace("\n\n--- NOTES ---",
                                               "\n\n \n--- NOTES ---")
        self.assertNotEqual(edited, M.ARCHIVAL_PROMPT_V12)
        self._write(edited)
        cfg = M.load_profiles()
        self.assertEqual(cfg["profiles"][0]["prompt"], edited)
        self.assertEqual(M.take_prompt_notice(), M.STALE_PROMPT_NOTICE)

    def test_an_already_current_profile_says_nothing(self):
        M.PROFILE_PATH.write_text(json.dumps({
            "profiles": [dict(M.FACTORY_PROFILES[0])],
            "default": "Historical Texts"}), encoding="utf-8")
        before = M.PROFILE_PATH.read_text(encoding="utf-8")
        cfg = M.load_profiles()
        self.assertEqual(M.take_prompt_notice(), "")
        self.assertEqual(M.PROFILE_PATH.read_text(encoding="utf-8"), before)
        self.assertEqual(cfg["profiles"][0]["name"], "Historical Texts")

    def test_the_default_follows_it_not_the_first_profile(self):
        M.PROFILE_PATH.write_text(json.dumps({
            "profiles": [{"name": "Mine", "description": "",
                          "prompt": "x" * 50 + " --- ALT TEXT ---",
                          "max_alt_chars": 125},
                         {"name": "Archival", "description": "d",
                          "prompt": M.ARCHIVAL_PROMPT_V12,
                          "max_alt_chars": 125}],
            "default": "Archival"}), encoding="utf-8")
        cfg = M.load_profiles()
        self.assertEqual([p["name"] for p in cfg["profiles"]],
                         ["Mine", "Historical Texts"])
        self.assertEqual(cfg["default"], "Historical Texts")

    def test_a_second_launch_says_nothing(self):
        """The edited Archival is reported once, on the pass that adds
        Historical Texts; the next launch neither rewrites nor notices."""
        self._write(M.ARCHIVAL_PROMPT + "!")
        M.load_profiles()
        self.assertEqual(M.take_prompt_notice(), M.STALE_PROMPT_NOTICE)
        before = M.PROFILE_PATH.read_text(encoding="utf-8")
        said = []
        real = M.log
        M.log = lambda m, *a: said.append(str(m))
        try:
            cfg = M.load_profiles()
        finally:
            M.log = real
        self.assertEqual(M.take_prompt_notice(), "")
        self.assertEqual(said, [])
        self.assertEqual(M.PROFILE_PATH.read_text(encoding="utf-8"), before)
        self.assertEqual([p["name"] for p in cfg["profiles"]],
                         ["Archival", "Historical Texts"])

    def test_an_archival_beside_historical_texts_goes(self):
        M.PROFILE_PATH.write_text(json.dumps({
            "profiles": [{"name": "Archival", "description": "d",
                          "prompt": M.ARCHIVAL_PROMPT, "max_alt_chars": 125},
                         dict(M.FACTORY_PROFILES[0]),
                         {"name": "Mine", "description": "",
                          "prompt": "x" * 50 + " --- ALT TEXT ---",
                          "max_alt_chars": 125}],
            "default": "Mine"}), encoding="utf-8")
        cfg = M.load_profiles()
        self.assertEqual([p["name"] for p in cfg["profiles"]],
                         ["Historical Texts", "Mine"])
        self.assertEqual(cfg["default"], "Mine")

    def test_the_notice_is_handed_over_once(self):
        self._write(M.ARCHIVAL_PROMPT_V12 + "!")
        M.load_profiles()
        self.assertTrue(M.take_prompt_notice())
        self.assertEqual(M.take_prompt_notice(), "")

    def test_a_posted_registry_is_never_rewritten(self):
        """POST /api/profiles normalises through the same function, and must
        not swap a prompt out from under a save in progress."""
        cand = M.backfill_profiles({
            "profiles": [{"name": "Archival", "prompt":
                          M.ARCHIVAL_PROMPT_V12, "max_alt_chars": 125}],
            "default": "Archival"})
        self.assertEqual(cand["profiles"][0]["prompt"],
                         M.ARCHIVAL_PROMPT_V12)

    def test_the_frozen_prompt_is_not_the_new_one(self):
        self.assertNotEqual(M.ARCHIVAL_PROMPT_V12, M.ARCHIVAL_PROMPT)
        for phrase in ("word-by-word glossary", "you did not transcribe",
                       "Possible identification:"):
            self.assertIn(phrase, M.ARCHIVAL_PROMPT)
            self.assertNotIn(phrase, M.ARCHIVAL_PROMPT_V12)


# ---------------------------------------------------------------------------
# 5. The reply limit is the run's, not the profile's (1.0.1)
# ---------------------------------------------------------------------------
class ReplyLimit(unittest.TestCase):

    def test_factory_profiles_carry_no_reply_limit(self):
        for p in M.FACTORY_PROFILES:
            self.assertNotIn("max_tokens", p, p["name"])

    def test_a_saved_limit_is_dropped_from_a_profile(self):
        """A profile saved by 1.0.0 carries max_tokens; it is ignored and
        does not survive the next save."""
        cfg = M.backfill_profiles({"profiles": [
            {"name": "Alt text only", "prompt": "--- ALT TEXT ---" + "z" * 40,
             "max_alt_chars": 125, "max_tokens": 300}],
            "default": "Alt text only"})
        self.assertNotIn("max_tokens", cfg["profiles"][0])

    def test_a_profile_is_not_refused_for_a_stale_limit(self):
        cfg = {"profiles": [{"name": "X", "prompt": "--- ALT TEXT ---" + "y" * 40,
                             "max_alt_chars": 125, "max_tokens": 9}],
               "default": "X"}
        self.assertEqual(M.validate_profiles(cfg), "")

    def test_the_default_is_generous(self):
        self.assertEqual(M.DEFAULT_REPLY_LIMIT, 8000)
        self.assertEqual(M.parse_reply_limit(None), (8000, ""))

    def test_a_blank_or_bad_limit_names_the_field(self):
        for raw in ("", "  ", "lots", "1.5"):
            limit, err = M.parse_reply_limit(raw)
            self.assertIsNone(limit, raw)
            self.assertIn("Reply limit (output tokens)", err, raw)

    def test_the_limit_is_range_checked(self):
        self.assertIn("between 64 and 32,000", M.parse_reply_limit(63)[1])
        self.assertIn("between 64 and 32,000",
                      M.parse_reply_limit("32001")[1])
        self.assertEqual(M.parse_reply_limit("64"), (64, ""))
        self.assertEqual(M.parse_reply_limit(32000), (32000, ""))


# ---------------------------------------------------------------------------
# 6. Quality flags — median-relative, not absolute
# ---------------------------------------------------------------------------
def row(order, tchars, state="listed", status="Described", notes=True):
    return {"order": order, "tchars": tchars, "uncertain_state": state,
            "status": status, "has_notes": notes, "flags": ""}


class QualityFlags(unittest.TestCase):

    def test_a_uniformly_short_run_flags_nothing(self):
        """A folder of blank endpapers must not light up every row."""
        rows = [row(i, 40 + i) for i in range(1, 11)]
        n_short, _n_clean, _n_cut, median = M.apply_quality_flags(rows)
        self.assertEqual(n_short, 0)
        self.assertTrue(median)
        self.assertEqual([r["flags"] for r in rows], [""] * 10)

    def test_one_truncated_page_in_a_dense_run_flags(self):
        rows = [row(i, 1900) for i in range(1, 10)]
        rows.append(row(10, 300))          # 16% of the median
        n_short, _n, _c, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_short, 1)
        self.assertIn("SHORT TRANSCRIPTION", rows[-1]["flags"])
        self.assertEqual(rows[0]["flags"], "")

    def test_a_row_just_above_the_ratio_is_left_alone(self):
        rows = [row(i, 1000) for i in range(1, 10)]
        rows.append(row(10, 401))          # 40.1% of the median
        n_short, _n, _c, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_short, 0)

    def test_clean_read_on_a_long_transcription_is_flagged(self):
        rows = [row(1, 1800, state="none"), row(2, 1800, state="listed")]
        _n, n_clean, _c, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_clean, 1)
        self.assertIn("CLAIMS CLEAN READ", rows[0]["flags"])
        self.assertEqual(rows[1]["flags"], "")

    def test_a_short_clean_read_is_not_suspicious(self):
        rows = [row(1, 120, state="none")] + [row(i, 120) for i in (2, 3)]
        _n, n_clean, _c, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_clean, 0)

    def test_skipped_and_failed_rows_are_not_judged(self):
        rows = [row(1, 1800), row(2, 0, status="Skipped (sidecar exists)"),
                row(3, 0, status="Failed: boom")]
        M.apply_quality_flags(rows)
        self.assertEqual(rows[1]["flags"], "")
        self.assertEqual(rows[2]["flags"], "")

    def test_a_reply_that_never_wrote_its_notes_is_flagged(self):
        """The seven-page failure from a 78-image corpus run. These are
        the LONGEST rows, so nothing median-relative sees them, and they
        have no "Uncertain: None." to be suspicious of."""
        rows = [row(i, 1800) for i in range(1, 8)]
        rows.append(row(8, 6230, state="absent", notes=False))
        _n, _c, n_cut, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_cut, 1)
        self.assertIn("INCOMPLETE REPLY", rows[-1]["flags"])
        self.assertNotIn("SHORT TRANSCRIPTION", rows[-1]["flags"])

    def test_notes_without_an_uncertain_line_is_also_incomplete(self):
        rows = [row(1, 1800), row(2, 6843, state="absent", notes=True)]
        _n, _c, n_cut, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_cut, 1)
        self.assertIn("INCOMPLETE REPLY", rows[1]["flags"])

    def test_an_alt_text_only_row_is_never_called_incomplete(self):
        """No transcription means no NOTES is expected, so the structural
        flag must not fire on the Alt-text-only profile."""
        rows = [row(i, 0, state="absent", notes=False) for i in (1, 2, 3)]
        _n, _c, n_cut, _m = M.apply_quality_flags(rows)
        self.assertEqual(n_cut, 0)
        self.assertEqual([r["flags"] for r in rows], ["", "", ""])

    def test_uncertain_state_tells_none_from_absent(self):
        self.assertEqual(M.uncertain_state({"NOTES": "Uncertain: None."}),
                         "none")
        self.assertEqual(M.uncertain_state({"NOTES": "Uncertain: the date."}),
                         "listed")
        self.assertEqual(M.uncertain_state({"NOTES": "Title: X"}), "absent")

    def test_an_echoed_label_is_the_label_not_a_reading(self):
        """A reply that writes "Uncertain: Uncertain: None." asserts a clean
        read. Counting it as a listed doubt made one run report 11 rows
        with uncertain readings when 8 had them."""
        notes = {"NOTES": "Uncertain: Uncertain: None."}
        self.assertEqual(M.uncertain_state(notes), "none")
        self.assertEqual(M.extract_uncertain(notes), "")
        listed = {"NOTES": "Uncertain: uncertain:  the second date "}
        self.assertEqual(M.uncertain_state(listed), "listed")
        self.assertEqual(M.extract_uncertain(listed), "the second date")


# ---------------------------------------------------------------------------
# 7. validate_start
# ---------------------------------------------------------------------------
class ValidateStart(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.img = self.tmp / "a.jpg"
        self.img.write_bytes(b"\xff\xd8\xff")
        self.model = [{"path": str(self.img), "name": "a.jpg", "rel": "a.jpg",
                       "ctx": "", "article": "", "title": "", "size": 3,
                       "admin_url": "", "sidecar": ""}]
        self.tools = {"openpyxl": True, "pymupdf": True}
        self.ai = {"endpoints": [ep("gemini", name="G")], "default": "G"}
        self.profiles = {"profiles": [dict(M.FACTORY_PROFILES[0])],
                         "default": M.FACTORY_PROFILES[0]["name"]}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def req(self, **kw):
        base = {"paths": [str(self.img)], "dest": "beside",
                "out_dir": str(self.tmp), "endpoint": "G",
                "profile": M.FACTORY_PROFILES[0]["name"]}
        base.update(kw)
        return base

    def run_it(self, **kw):
        return M.validate_start(self.req(**kw), self.model, self.tools,
                                self.ai, self.profiles)

    def test_defaults_are_accepted(self):
        msg, cfg, _e, _p = self.run_it()
        self.assertEqual(msg, "")
        self.assertEqual(cfg["concurrency"], 1)
        self.assertEqual(cfg["max_tokens"], 8000)

    def test_concurrency_is_range_checked(self):
        self.assertIn("between 1 and 4", self.run_it(concurrency=5)[0])
        self.assertIn("between 1 and 4", self.run_it(concurrency=0)[0])
        self.assertEqual(self.run_it(concurrency=4)[0], "")

    def test_a_request_may_override_the_reply_ceiling(self):
        msg, cfg, _e, _p = self.run_it(max_tokens=512)
        self.assertEqual(msg, "")
        self.assertEqual(cfg["max_tokens"], 512)

    def test_the_reply_ceiling_is_range_checked(self):
        self.assertIn("between 64 and 32,000", self.run_it(max_tokens=1)[0])
        self.assertIn("between 64 and 32,000",
                      self.run_it(max_tokens=99999)[0])
        self.assertEqual(self.run_it(max_tokens=12000)[0], "")

    def test_a_blank_report_folder_is_refused_by_name(self):
        """1.0.1: no default folder. A blank one is named, not guessed."""
        msg = self.run_it(out_dir="")[0]
        self.assertIn("\u201cReport folder\u201d field is empty", msg)
        msg = self.run_it(out_dir=str(self.tmp) + "/nope")[0]
        self.assertIn("\u201cReport folder\u201d does not exist", msg)

    def test_the_page_offers_no_default_folder(self):
        html = M.build_page({"branding": {}}).decode("utf-8")
        self.assertNotIn("~/Desktop", html)

    def test_a_blank_reply_limit_is_refused_by_name(self):
        self.assertIn("Reply limit (output tokens) is empty",
                      self.run_it(max_tokens="")[0])

    def test_a_stale_profile_limit_is_ignored(self):
        """1.0.0 kept the limit in the profile. A saved 300 must not decide
        the run any more - the form's value does."""
        self.profiles["profiles"][0]["max_tokens"] = 300
        msg, cfg, _e, _p = self.run_it()
        self.assertEqual((msg, cfg["max_tokens"]), ("", 8000))


# ---------------------------------------------------------------------------
# 8. Report shape and the summary arithmetic
# ---------------------------------------------------------------------------
class ReportShape(unittest.TestCase):

    def test_headers_widths_and_row_values_agree(self):
        r = {k: "" for k in ("file", "folder", "ctx", "article", "title",
                             "pixels", "size", "alt", "alt_chars", "over",
                             "sections", "uncertain", "sidecar", "status",
                             "time", "admin_url", "flags")}
        r.update({"order": 1, "retries": 0, "in_tok": 5, "out_tok": 6,
                  "think_tok": 2, "cache_tok": 0, "tchars": 12})
        values = M._row_values(r)
        self.assertEqual(len(values), len(M.REPORT_HEADERS))
        self.assertEqual(len(M.REPORT_WIDTHS), len(M.REPORT_HEADERS))

    def test_the_admin_url_hyperlink_column_did_not_move(self):
        self.assertEqual(M.REPORT_HEADERS[M.REPORT_LINK_COLS[0] - 1],
                         "Admin Record URL")

    def test_a_report_writes_and_reopens(self):
        import openpyxl
        tmp = Path(tempfile.mkdtemp())
        try:
            path = tmp / "r.xlsx"
            r = {k: "" for k in ("file", "folder", "ctx", "article", "title",
                                 "pixels", "size", "alt", "alt_chars",
                                 "over", "sections", "uncertain", "sidecar",
                                 "status", "time", "admin_url")}
            r.update({"order": 1, "retries": 0, "in_tok": 1540,
                      "out_tok": 1048, "think_tok": 400, "cache_tok": 0,
                      "tchars": 1870, "flags": "CLAIMS CLEAN READ"})
            M.write_report(str(path), [M._row_values(r)],
                           [("Total output tokens", "81,744")], "1F4E79")
            wb = openpyxl.load_workbook(str(path))
            head = [c.value for c in wb["Images"][1]]
            self.assertEqual(head, M.REPORT_HEADERS)
            self.assertEqual(wb["Images"][2][M.REPORT_HEADERS.index("Flags")]
                             .value, "CLAIMS CLEAN READ")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 7b. Reasoning-trace accounting
# ---------------------------------------------------------------------------
class ThinkingTokens(unittest.TestCase):
    """The measurement whose absence turned a one-glance diagnosis into a
    two-day one. Gemini bills the reasoning trace as output and counts it
    against maxOutputTokens, but reports it outside candidatesTokenCount."""

    def test_gemini_output_includes_the_reasoning_trace(self):
        usage = M.normalize_usage("gemini", {
            "promptTokenCount": 1673, "candidatesTokenCount": 2180,
            "thoughtsTokenCount": 1800})
        self.assertEqual(usage["out"], 3980)     # 2,180 + 1,800
        self.assertEqual(usage["think"], 1800)
        # the arithmetic behind a real page seen in a run: visible text well under the
        # ceiling, total output all but touching it
        self.assertLess(2180, 4000)
        self.assertGreater(usage["out"], 3900)

    def test_gemini_without_a_reasoning_figure_is_unchanged(self):
        usage = M.normalize_usage("gemini", {"promptTokenCount": 100,
                                             "candidatesTokenCount": 50})
        self.assertEqual((usage["out"], usage["think"]), (50, 0))

    def test_openai_reasoning_is_a_subset_not_an_addition(self):
        usage = M.normalize_usage("openai", {
            "prompt_tokens": 100, "completion_tokens": 900,
            "completion_tokens_details": {"reasoning_tokens": 400}})
        self.assertEqual(usage["out"], 900)      # NOT 1,300
        self.assertEqual(usage["think"], 400)

    def test_anthropic_reports_no_separate_figure(self):
        usage = M.normalize_usage("anthropic", {"input_tokens": 10,
                                                "output_tokens": 50})
        self.assertEqual((usage["out"], usage["think"]), (50, 0))

    def test_every_provider_returns_the_same_four_keys(self):
        for kind in M.AI_KINDS:
            self.assertEqual(set(M.normalize_usage(kind, None)),
                             {"in", "out", "think", "cache_read"})

    def test_it_reaches_the_report_row(self):
        self.assertIn("Think Tok", M.REPORT_HEADERS)
        self.assertEqual(
            M.REPORT_HEADERS.index("Think Tok"),
            M.REPORT_HEADERS.index("Out Tok") + 1)
        self.assertEqual(M.REPORT_HEADERS[M.REPORT_LINK_COLS[0] - 1],
                         "Admin Record URL")

    def test_it_survives_a_whole_streamed_request(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"STOP"}],"usageMetadata":'
                 '{"promptTokenCount":1673,"candidatesTokenCount":900,'
                 '"thoughtsTokenCount":1200}}']
        with StreamPatch(lines):
            _t, usage = M.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(usage["think"], 1200)
        self.assertEqual(usage["out"], 2100)


# ---------------------------------------------------------------------------
# 8b. Early-stop detection — the seven-page defect
# ---------------------------------------------------------------------------
class EarlyStop(unittest.TestCase):
    """A provider can close the stream tidily AFTER giving up part-way. The
    v1.1 guard only caught connections that drop, so seven pages of an
    archival corpus were saved mid-sentence and reported as successes."""

    def test_gemini_recitation_stop_is_refused(self):
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"Petronii Arbitri Satyrici"}]},'
                 '"finishReason":"RECITATION"}],'
                 '"usageMetadata":{"promptTokenCount":1673,'
                 '"candidatesTokenCount":2218}}']
        with StreamPatch(lines):
            with self.assertRaises(M.AIError) as cm:
                M.ai_generate(ep("gemini"), "p", b"img")
        self.assertIn("stopped generating early", str(cm.exception))
        self.assertIn("recitation", str(cm.exception).lower())

    def test_gemini_max_tokens_stop_is_refused(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"MAX_TOKENS"}]}']
        with StreamPatch(lines):
            self.assertRaises(M.AIError, M.ai_generate,
                              ep("gemini"), "p", b"img")

    def test_a_refused_reply_carries_what_it_was_billed(self):
        """Client 1.5. The provider bills a reply it cut off; the error now
        carries that usage so the failed row can record it."""
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"MAX_TOKENS"}],"usageMetadata":'
                 '{"promptTokenCount":1189,"candidatesTokenCount":21,'
                 '"thoughtsTokenCount":279}}']
        with StreamPatch(lines):
            with self.assertRaises(M.AIError) as cm:
                M.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(cm.exception.usage,
                         {"in": 1189, "out": 300, "think": 279,
                          "cache_read": 0})

    def test_retries_sum_every_billed_attempt(self):
        """Two cut-off attempts, then a success: all three were billed, so
        all three are reported - on success and on giving up alike."""
        def billed(n):
            return {"in": 10 * n, "out": n, "think": 0, "cache_read": 0}
        calls = []

        def fake(*_a, **_k):
            calls.append(1)
            if len(calls) < 3:
                e = M.AIError("cut off")
                e.transient = True
                e.usage = billed(len(calls))
                raise e
            return "ok", billed(3)
        real = M.ai_generate
        M.ai_generate = fake
        try:
            text, usage, tries = M.ai_generate_with_retry(
                ep("gemini"), "p", b"i", "image/png", 4,
                lambda s: None, lambda m: None)
            self.assertEqual((text, tries), ("ok", 2))
            self.assertEqual(usage, {"in": 60, "out": 6, "think": 0,
                                     "cache_read": 0})
            del calls[:]
            with self.assertRaises(M.AIError) as cm:
                M.ai_generate_with_retry(ep("gemini"), "p", b"i",
                                         "image/png", 1, lambda s: None,
                                         lambda m: None)
            self.assertEqual(cm.exception.usage["out"], 3)
            self.assertEqual(cm.exception.retries, 1)
        finally:
            M.ai_generate = real

    def test_a_failed_row_records_its_billed_tokens(self):
        entry = {"path": __file__, "name": "x.py", "rel": "x.py", "ctx": "",
                 "article": "", "title": "", "size": 1, "admin_url": "",
                 "sidecar": ""}
        cfg = {"dest": "beside", "skip": False, "have_pymupdf": False,
               "max_dim": 2000, "retries": 2, "max_tokens": 300}

        def refuse(*_a, **_k):
            e = M.AIError("The endpoint stopped generating early after 21 "
                          "characters (the provider gave the reason "
                          "'MAX_TOKENS'), so the reply is incomplete")
            e.usage = {"in": 1189, "out": 300, "think": 279,
                       "cache_read": 0}
            e.retries = 0
            raise e
        real = M.describe_one
        M.describe_one = refuse
        try:
            row = M.process_one(entry, 1, cfg, ep("gemini"),
                                {"name": "P", "max_alt_chars": 125})
        finally:
            M.describe_one = real
        self.assertTrue(row["status"].startswith("Failed:"), row["status"])
        self.assertEqual((row["in_tok"], row["out_tok"], row["think_tok"]),
                         (1189, 300, 279))

    def test_gemini_normal_stop_is_kept(self):
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"' + REPLY.replace("\n", "\\n") + '"}]},'
                 '"finishReason":"STOP"}]}']
        with StreamPatch(lines):
            text, _u = M.ai_generate(ep("gemini"), "p", b"img")
        self.assertIn("LVX ET VERITAS", text)

    def test_anthropic_max_tokens_stop_is_refused(self):
        lines = [
            'data: {"type":"message_start","message":{"usage":'
            '{"input_tokens":10}}}',
            'data: {"type":"content_block_delta","delta":{"text":"x"}}',
            'data: {"type":"message_delta","delta":{"stop_reason":'
            '"max_tokens"},"usage":{"output_tokens":4000}}',
            'data: {"type":"message_stop"}',
        ]
        with StreamPatch(lines):
            self.assertRaises(M.AIError, M.ai_generate,
                              ep("anthropic"), "p", b"img")

    def test_anthropic_end_turn_is_kept(self):
        lines = [
            'data: {"type":"message_start","message":{"usage":'
            '{"input_tokens":10}}}',
            'data: {"type":"content_block_delta","delta":{"text":"done"}}',
            'data: {"type":"message_delta","delta":{"stop_reason":'
            '"end_turn"},"usage":{"output_tokens":2}}',
            'data: {"type":"message_stop"}',
        ]
        with StreamPatch(lines):
            text, usage = M.ai_generate(ep("anthropic"), "p", b"img")
        self.assertEqual(text, "done")
        self.assertEqual(usage["out"], 2)

    def test_openai_length_stop_is_refused(self):
        lines = ['data: {"choices":[{"delta":{"content":"x"},'
                 '"finish_reason":"length"}]}',
                 'data: [DONE]']
        with StreamPatch(lines):
            self.assertRaises(M.AIError, M.ai_generate,
                              ep("openai"), "p", b"img")

    def test_a_silent_provider_still_passes(self):
        """No finish reason at all must not become a failure — that is the
        ordinary shape of a Gemini chunk mid-stream."""
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"x"}]}}]}']
        with StreamPatch(lines):
            text, _u = M.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(text, "x")

    def test_an_early_stop_is_not_retried(self):
        """Deterministic: retrying a length or recitation stop four times
        only spends the backoff. The row fails with the reason named."""
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"SAFETY"}]}']
        slept = []
        with StreamPatch(lines):
            with self.assertRaises(M.AIError):
                M.ai_generate_with_retry(
                    ep("gemini"), "p", b"img", "image/png", 4,
                    slept.append, lambda m: None)
        self.assertEqual(slept, [])

    def test_both_modules_agree_on_what_a_normal_stop_is(self):
        self.assertEqual(M._NORMAL_STOP, OCR._NORMAL_STOP)
        for kind, obj in (
                ("gemini", {"candidates": [{"finishReason": "RECITATION"}]}),
                ("anthropic", {"type": "message_delta",
                               "delta": {"stop_reason": "max_tokens"}}),
                ("openai", {"choices": [{"finish_reason": "length"}]}),
                ("gemini", {"candidates": [{}]})):
            self.assertEqual(M.stop_reason(kind, obj),
                             OCR.stop_reason(kind, obj))

    def test_the_ocr_client_refuses_an_early_stop_too(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"MAX_TOKENS"}]}']
        with StreamPatch(lines):
            self.assertRaises(OCR.AIError, OCR.ai_generate,
                              ep("gemini"), "p", b"img")


# ---------------------------------------------------------------------------
# 8b. The color of a finished run (DC-TONE, 1.0.1)
# ---------------------------------------------------------------------------
class RunTone(unittest.TestCase):
    """The run that started this: "2 described, 6 failed" was
    shown green. Driven through describe_worker with process_one stubbed."""

    def run_with(self, statuses):
        tmp = tempfile.mkdtemp()
        entries = [{"name": "i%d.jpg" % n, "rel": "i%d.jpg" % n,
                    "path": "i%d.jpg" % n} for n in range(len(statuses))]

        def fake(entry, idx, cfg, ep_, profile):
            st = statuses[idx - 1]
            if st.startswith("Failed"):
                M.add_warning()
            return {"order": idx, "status": st, "over": "", "uncertain": "",
                    "in_tok": 0, "out_tok": 0, "think_tok": 0,
                    "cache_tok": 0, "tchars": 0, "uncertain_state": "absent",
                    "has_notes": False, "flags": ""}
        real = (M.process_one, M.write_report, M.log)
        M.process_one = fake
        M.write_report = lambda *a, **k: None
        M.log = lambda *a, **k: None
        try:
            cfg = {"entries": entries, "dest": "beside", "concurrency": 1,
                   "delay": 0, "out_dir": tmp, "run_stamp": "t",
                   "source": "test", "max_dim": 2000, "retries": 0,
                   "max_tokens": 8000, "skip": True, "endpoint": "G",
                   "profile": "P", "have_pymupdf": False}
            M.describe_worker({"branding": {}}, cfg, ep("gemini"),
                              {"name": "P", "max_alt_chars": 125})
            with M.LOCK:
                return M.STATE["phase"], M.STATE.get("outcome")
        finally:
            M.process_one, M.write_report, M.log = real
            shutil.rmtree(tmp, ignore_errors=True)

    def test_all_described_is_green(self):
        self.assertEqual(self.run_with(["Described"] * 3), ("done", "green"))

    def test_some_failed_is_amber(self):
        self.assertEqual(
            self.run_with(["Described", "Described"] + ["Failed: x"] * 6),
            ("done", "amber"))

    def test_none_described_is_red(self):
        self.assertEqual(self.run_with(["Failed: x"] * 3), ("done", "red"))

    def test_skipped_because_already_done_is_green(self):
        self.assertEqual(self.run_with(["Skipped (sidecar exists)"] * 2),
                         ("done", "green"))


# ---------------------------------------------------------------------------
# 9. Client drift between the two AI modules
# ---------------------------------------------------------------------------
class ClientDrift(unittest.TestCase):

    def test_both_modules_read_an_uncertain_line_the_same_way(self):
        for raw in ("Uncertain: None.", "None", "  the date ",
                    "Uncertain:Uncertain: None", "Uncertain: Uncertain: None.",
                    "UNCERTAIN :  uncertain:the 3 or 8", "uncertain: the 3 or 8",
                    ""):
            self.assertEqual(M.uncertain_said(raw), OCR.uncertain_said(raw),
                             raw)

    def test_both_modules_declare_the_same_client(self):
        self.assertEqual(M.AI_CLIENT_VERSION, "1.6")
        self.assertEqual(M.AI_CLIENT_VERSION, OCR.AI_CLIENT_VERSION)

    def test_the_usage_normaliser_is_the_same_in_both(self):
        for kind, payload in (
                ("anthropic", {"input_tokens": 5, "output_tokens": 6,
                               "cache_read_input_tokens": 7}),
                ("gemini", {"promptTokenCount": 5,
                            "candidatesTokenCount": 6}),
                ("openai", {"prompt_tokens": 5, "completion_tokens": 6,
                            "completion_tokens_details":
                                {"reasoning_tokens": 2}}),
                ("gemini", {"candidatesTokenCount": 5,
                            "thoughtsTokenCount": 9}),
                ("openai", None)):
            self.assertEqual(M.normalize_usage(kind, payload),
                             OCR.normalize_usage(kind, payload))

    def test_the_ocr_client_returns_usage_too(self):
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"x"}]}}],"usageMetadata":'
                 '{"promptTokenCount":9,"candidatesTokenCount":3}}']
        with StreamPatch(lines):
            text, usage = OCR.ai_generate(ep("gemini"), "p", b"img")
        self.assertEqual(text, "x")
        self.assertEqual(usage, {"in": 9, "out": 3, "think": 0, "cache_read": 0})

    def test_alt_usage_goes_to_the_sink_not_the_return(self):
        """The OCR module's usage boundary, pinned from this side.

        Renamed at v1.9. As `..._still_return_plain_text` this asserted only
        half the contract — that the return type had not changed — which was
        true both before usage was captured at all and after. A refactor
        could have dropped the capture entirely and left it green.

        The asymmetry it guards is deliberate: ai_ocr_page returns usage to
        an AI-aware caller, while ai_alt_text keeps a bare string and writes
        into the ai_ctx sink, so tag_pdf and the docx/pptx processors never
        have to know about tokens. Both halves are asserted here."""
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"A stone bridge."}]}}],"usageMetadata":'
                 '{"promptTokenCount":11,"candidatesTokenCount":7}}']
        sink = {}
        with StreamPatch(lines):
            alt = OCR.ai_alt_text(ep("gemini"), b"img", "image/png",
                                  retries=0, sink=sink)
        self.assertEqual(alt, "A stone bridge.")
        self.assertIsInstance(alt, str)
        self.assertEqual(sink["usage"], {"in": 11, "out": 7, "think": 0,
                                         "cache_read": 0})


# ---------------------------------------------------------------------------
# 10. Provider-aware sizing is offered, not applied
# ---------------------------------------------------------------------------
class RecommendedSizing(unittest.TestCase):

    def test_the_shipped_default_is_unchanged(self):
        self.assertEqual(M.DEFAULT_MAX_DIM, 2000)

    def test_every_endpoint_kind_has_a_recommendation(self):
        for kind in M.AI_KINDS:
            self.assertIn(kind, M.RECOMMENDED_MAX_DIM)
        self.assertEqual(M.RECOMMENDED_MAX_DIM["gemini"], 1536)

    def test_the_recommendation_reaches_the_page(self):
        html = M.build_page({"branding": {}}).decode("utf-8")
        self.assertNotIn("__RECDIM__", html)
        self.assertIn('"gemini": 1536', html.replace("'", '"'))


# ---------------------------------------------------------------------------
# 11. Duplicate profile (2026-10-02): copy a profile, then edit it
# ---------------------------------------------------------------------------
PROFILE_JS_HARNESS = r"""
const els = {};
function mk(id){ return {id:id, value:'', checked:false, textContent:'',
  style:{display:''}, hidden:false, listeners:{}, children:[],
  addEventListener(t,f){ this.listeners[t]=f; }, focus(){}, select(){},
  append(...c){ this.children.push(...c); }, className:'' }; }
function $(id){ return els[id] || (els[id] = mk(id)); }
const document = {activeElement:null, createElement(t){ return mk(t); }};
let saved = [], said = [];
let refuse = '';
async function api(path, body){
  if (refuse) return {error: refuse};
  saved.push(JSON.parse(JSON.stringify(body)));
  return {ok:true, config: body}; }
function showOk(m){ said.push('ok:'+m); } function showErr(m){ said.push('err:'+m); }
function clearErr(){} function closeModal(){ said.push('closed'); }
function confirm(){ return true; }
let profIndex=-1, lastFocus=null;
let profEdited=new Set(), profLoaded={version:'',prompt_sha:''};
const LONG = 'Describe the image. --- ALT TEXT --- then the alt text, briefly.';
let profCfg = {profiles:[
  {name:'Archival', description:'full', prompt:LONG, max_alt_chars:125},
  {name:'archival (COPY)', description:'taken', prompt:LONG, max_alt_chars:125}],
  'default':'Archival'};
__SECTION__
(async function(){
  const out = {};
  openProf(0);
  out.dupShownForAnExisting = $('p_dup').style.display;
  $('p_prompt').value = LONG + ' EDITED';
  $('p_default').checked = true;
  $('p_dup').listeners.click();
  out.name = $('p_name').value;
  out.defaultBox = $('p_default').checked;
  out.title = $('ptitle').textContent;
  out.deleteShown = $('p_delete').style.display;
  out.savedBeforeSave = saved.length;
  await $('p_save').listeners.click();
  const c = saved[saved.length - 1];
  out.count = c.profiles.length;
  out.original = c.profiles[0].prompt === LONG;
  out.copy = c.profiles[2];
  out.def = c['default'];
  /* Delete asks first (2026-10-02). Keep saves nothing; Delete saves the
     list without that profile. */
  openProf(1);
  const before = saved.length;
  $('p_delete').listeners.click();
  out.askShown = !$('p_delask').hidden;
  out.savedOnFirstClick = saved.length - before;
  $('p_delno').listeners.click();
  out.askHiddenAfterKeep = $('p_delask').hidden;
  out.savedAfterKeep = saved.length - before;
  $('p_delete').listeners.click();
  await $('p_delyes').listeners.click();
  out.afterDelete = saved.length > before ?
    saved[saved.length - 1].profiles.map(p => p.name) : null;
  /* Asked and not answered, then another profile opened: the question
     must not carry over. (Answering it first would hide it anyway, which
     is how the first version of this check passed with the line gone.) */
  openProf(1);
  $('p_delete').listeners.click();
  openProf(0);
  out.askHiddenOnOpen = $('p_delask').hidden;
  /* A Save the module refuses answers IN the dialog, which stays open;
     the page callout behind it is not used (2026-10-02). */
  said.length = 0;
  openProf(0);
  $('pback').style.display = 'flex';
  refuse = "Profile 'Archival': the prompt is too short to be useful.";
  await $('p_save').listeners.click();
  out.dialogErr = $('p_err').hidden ? '' : $('p_err').textContent;
  out.calloutUsed = said.filter(m => m.indexOf('err:') === 0).length;
  out.closedOnRefusal = said.indexOf('closed') >= 0;
  refuse = '';
  openProf(0);
  out.errClearedOnOpen = $('p_err').hidden;
  /* Shown again first: a stub left at 'none' by the click above would
     hide the very thing this asks (found by planting). */
  $('p_dup').style.display = '';
  openProf(-1);
  out.dupShownForANew = $('p_dup').style.display;
  console.log(JSON.stringify(out));
})();
"""


class ProfileDuplicate(unittest.TestCase):
    """Driven in node: the page's own profile code against a stub DOM.

    The section between the page's "profiles" and "endpoints" markers is
    run as it is served. A copy takes the form's current values, gets the
    first free name ignoring case (the module refuses a duplicate name
    case-insensitively), is never the default, and leaves the profile it
    came from as it was saved.
    """

    def setUp(self):
        self.node = shutil.which("node")
        if not self.node:
            self.skipTest("node is not on PATH")

    def run_page(self):
        import re
        import subprocess
        html = M.build_page({"branding": {}}).decode("utf-8")
        script = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
        a = script.index("/* ---- profiles ---")
        b = script.index("/* ---- endpoints ---", a)
        js = PROFILE_JS_HARNESS.replace("__SECTION__", script[a:b])
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(js)
            tmp = fh.name
        try:
            done = subprocess.run([self.node, tmp], capture_output=True,
                                  text=True, encoding="utf-8",
                                  errors="replace", timeout=30)
        finally:
            os.unlink(tmp)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_the_run_sends_the_forms_reply_limit(self):
        """1.0.1, behavioral: runBody() reads #maxtok and sends it as typed,
        so a blank field reaches the server, which names the field."""
        import re
        import subprocess
        html = M.build_page({"branding": {}}).decode("utf-8")
        self.assertIn('id="maxtok"', html)
        self.assertNotIn('id="p_tok"', html)
        script = "\n".join(re.findall(r"<script>(.*?)</script>", html,
                                       re.S))
        a = script.index("function runBody(){")
        b = script.index("\n}\n", a) + 3
        js = ("const vals={outdir:'~/r',delay:'2',retries:'4',maxdim:'2000',"
              "conc:'1',maxtok:' 2500 ',endpoint:'G',profile:'Archival'};"
              "function $(id){return {value:vals[id]||'',checked:false};}"
              "const checked=new Set(['a.jpg']);" + script[a:b] +
              "console.log(JSON.stringify(runBody()));")
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(js)
            tmp = fh.name
        try:
            done = subprocess.run([self.node, tmp], capture_output=True,
                                  text=True, encoding="utf-8",
                                  errors="replace", timeout=30)
        finally:
            os.unlink(tmp)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        body = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(body["max_tokens"], "2500")
        msg, cfg = M.parse_reply_limit(body["max_tokens"])
        self.assertEqual((msg, cfg), (2500, ""))

    def test_a_copy_is_a_new_profile_with_a_free_name(self):
        out = self.run_page()
        self.assertEqual(out["dupShownForAnExisting"], "")
        self.assertEqual(out["dupShownForANew"], "none")
        self.assertEqual(out["name"], "Archival (copy 2)")
        self.assertFalse(out["defaultBox"])
        self.assertIn("not saved yet", out["title"])
        self.assertEqual(out["deleteShown"], "none")
        self.assertEqual(out["savedBeforeSave"], 0)

    def test_saving_the_copy_keeps_the_original_and_the_default(self):
        out = self.run_page()
        self.assertEqual(out["count"], 3)
        self.assertTrue(out["original"], "the original's prompt changed")
        self.assertEqual(out["copy"]["name"], "Archival (copy 2)")
        self.assertTrue(out["copy"]["prompt"].endswith(" EDITED"))
        self.assertNotIn("max_tokens", out["copy"])
        self.assertEqual(out["def"], "Archival")

    def test_delete_asks_first_and_keep_keeps(self):
        out = self.run_page()
        self.assertTrue(out["askShown"], "Delete did not ask")
        self.assertEqual(out["savedOnFirstClick"], 0)
        self.assertTrue(out["askHiddenAfterKeep"])
        self.assertEqual(out["savedAfterKeep"], 0)
        self.assertEqual(out["afterDelete"], ["Archival", "Archival (copy 2)"])
        self.assertTrue(out["askHiddenOnOpen"])

    def test_a_refused_save_answers_inside_the_dialog(self):
        out = self.run_page()
        self.assertIn("too short", out["dialogErr"])
        self.assertEqual(out["calloutUsed"], 0)
        self.assertFalse(out["closedOnRefusal"])
        self.assertTrue(out["errClearedOnOpen"])

    def test_the_module_accepts_what_the_page_saves(self):
        cand = M.backfill_profiles({"profiles": [
            dict(p) for p in M.FACTORY_PROFILES] + [
            dict(M.FACTORY_PROFILES[0], name=M.FACTORY_PROFILES[0]["name"]
                 + " (copy)")], "default": "Archival"})
        self.assertEqual(M.validate_profiles(cand), "")
        cand["profiles"][-1]["name"] = cand["profiles"][0]["name"].upper()
        self.assertIn("Duplicate profile name", M.validate_profiles(cand))


# ---------------------------------------------------------------------------
# 1.9.0 / client 1.6 — the model the provider says answered
# ---------------------------------------------------------------------------
# Captured reply shapes, one per provider. Each names the model that
# answered somewhere different; the request named "test-model" throughout.
SERVED_STREAMS = {
    "gemini": ['data: {"candidates":[{"content":{"parts":[{"text":"OK"}]},'
               '"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":4,'
               '"candidatesTokenCount":1},"modelVersion":"gemini-3.8-flash"}'],
    "anthropic": ['event: message_start',
                  'data: {"type":"message_start","message":{"model":'
                  '"claude-opus-5-5","usage":{"input_tokens":4}}}',
                  'data: {"type":"content_block_delta","delta":{"type":'
                  '"text_delta","text":"OK"}}',
                  'data: {"type":"message_delta","delta":{"stop_reason":'
                  '"end_turn"},"usage":{"output_tokens":1}}',
                  'event: message_stop', 'data: {"type":"message_stop"}'],
    "openai": ['data: {"model":"gpt-x-2026-01-01","choices":[{"delta":'
               '{"content":"OK"},"finish_reason":"stop"}]}',
               'data: {"model":"gpt-x-2026-01-01","choices":[],"usage":'
               '{"prompt_tokens":4,"completion_tokens":1}}',
               'data: [DONE]'],
}
SERVED_NAMES = {"gemini": "gemini-3.8-flash", "anthropic": "claude-opus-5-5",
                "openai": "gpt-x-2026-01-01"}
SHARED_SERVED = ("served_model", "merge_served", "same_model",
                 "served_note", "with_served")


def _ast_of(path, name):
    import ast
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for node in tree.body:
        if getattr(node, "name", None) == name:
            return ast.dump(node)
        if isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) == name for t in node.targets):
            return ast.dump(node)
    return None


class ServedModel(unittest.TestCase):

    def test_the_three_copies_are_the_same_code(self):
        copies = (M.__file__, OCR.__file__, SHELL.__file__)
        for name in SHARED_SERVED + ("_SNAPSHOT_SUFFIX_RE",):
            dumps = [_ast_of(p, name) for p in copies]
            self.assertIsNotNone(dumps[0], name)
            self.assertEqual(dumps.count(dumps[0]), 3,
                             "{} differs between the copies".format(name))

    def test_each_provider_names_the_model_in_its_own_place(self):
        self.assertEqual(M.served_model("gemini", {"modelVersion": " g-1 "}),
                         "g-1")
        self.assertEqual(M.served_model(
            "anthropic", {"type": "message_start",
                          "message": {"model": "c-1"}}), "c-1")
        self.assertEqual(M.served_model(
            "anthropic", {"type": "message", "model": "c-1"}), "c-1")
        self.assertIsNone(M.served_model(
            "anthropic", {"type": "message_delta", "model": "c-1"}))
        self.assertEqual(M.served_model("openai", {"model": "o-1"}), "o-1")
        for kind in ("gemini", "anthropic", "openai"):
            self.assertIsNone(M.served_model(kind, {}))
            self.assertIsNone(M.served_model(kind, None))
            self.assertIsNone(M.served_model(kind, "text"))

    def test_a_dated_snapshot_is_the_same_model_and_a_sibling_is_not(self):
        same = M.same_model
        self.assertTrue(same("gemini-3.8-flash", "gemini-3.8-flash"))
        self.assertTrue(same("gemini-3.8-flash", "models/gemini-3.8-flash"))
        self.assertTrue(same("gemini-3.8-flash", "gemini-3.8-flash-001"))
        self.assertTrue(same("claude-opus-5-5", "claude-opus-5-5-20261001"))
        self.assertFalse(same("gemini-3.8-flash", "gemini-3.8-flash-lite"))
        self.assertFalse(same("gemini-3.7-flash", "gemini-3.8-flash"))
        self.assertFalse(same("gemini-3.8-flash", ""))
        self.assertFalse(same("", "gemini-3.8-flash"))

    def test_the_note_says_what_was_observed(self):
        self.assertEqual(M.served_note("gemini-3.8-flash", "gemini-3.8-flash"),
                         "Answered by gemini-3.8-flash.")
        self.assertEqual(
            M.served_note("gemini-3.7-flash", "gemini-3.8-flash"),
            "Requested gemini-3.7-flash, but the provider says "
            "gemini-3.8-flash answered.")
        self.assertEqual(
            M.served_note("gemini-3.8-flash", None),
            "The provider did not say which model answered (requested "
            "gemini-3.8-flash).")
        self.assertIn("gemini-3.7-flash, gemini-3.8-flash", M.served_note(
            "gemini-3.7-flash", "gemini-3.7-flash, gemini-3.8-flash"))
        for mod in (OCR, SHELL):
            for args in (("a", "a"), ("a", "b"), ("a", None), ("a", "a-1")):
                self.assertEqual(mod.served_note(*args),
                                 M.served_note(*args), args)

    def test_merging_keeps_each_model_once_in_order(self):
        self.assertEqual(M.merge_served("", "a"), "a")
        self.assertEqual(M.merge_served("a", "a"), "a")
        self.assertEqual(M.merge_served("a", "b"), "a, b")
        self.assertEqual(M.merge_served("a, b", "a"), "a, b")
        self.assertEqual(M.merge_served(None, None), "")

    def test_usage_sums_counts_and_merges_the_model(self):
        total = M.sum_usage({"in": 1, "out": 2, "think": 0, "cache_read": 0,
                             "model": "a"},
                            {"in": 3, "out": 4, "model": "b"})
        self.assertEqual(total, {"in": 4, "out": 6, "think": 0,
                                 "cache_read": 0, "model": "a, b"})
        # No name anywhere: no key at all, so an absence stays an absence.
        self.assertNotIn("model", M.sum_usage(None, {"in": 1}))

    def test_every_provider_stream_carries_the_served_model(self):
        for mod in (M, OCR):
            for kind, lines in SERVED_STREAMS.items():
                with StreamPatch(lines):
                    text, usage = mod.ai_generate(ep(kind), "p", b"img")
                self.assertEqual(text, "OK", (mod.__name__, kind))
                self.assertEqual(usage.get("model"), SERVED_NAMES[kind],
                                 (mod.__name__, kind))

    def test_a_stream_that_names_no_model_adds_no_key(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]}}],'
                 '"usageMetadata":{"promptTokenCount":9,'
                 '"candidatesTokenCount":3}}']
        for mod in (M, OCR):
            with StreamPatch(lines):
                _t, usage = mod.ai_generate(ep("gemini"), "p", b"img")
            self.assertEqual(usage, {"in": 9, "out": 3, "think": 0,
                                     "cache_read": 0})

    def test_a_refused_reply_still_says_who_refused(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"MAX_TOKENS"}],"modelVersion":"g-9"}']
        for mod in (M, OCR):
            with StreamPatch(lines):
                with self.assertRaises(mod.AIError) as cm:
                    mod.ai_generate(ep("gemini"), "p", b"img")
            self.assertEqual(cm.exception.usage.get("model"), "g-9")

    def test_the_endpoint_ping_reads_the_served_model(self):
        replies = {
            "gemini": {"candidates": [{"content": {"parts": [{"text": "OK"}]}}],
                       "modelVersion": "gemini-3.8-flash"},
            "anthropic": {"type": "message", "model": "claude-opus-5-5",
                          "content": [{"type": "text", "text": "OK"}]},
            "openai": {"model": "gpt-x-2026-01-01", "choices": [
                {"message": {"content": "OK"}}]}}
        for mod in (M, OCR):
            for kind, reply in replies.items():
                with StreamPatch([json.dumps(reply)]):
                    text, usage = mod.ai_generate(ep(kind), "p",
                                                  stream=False)
                self.assertEqual(text, "OK")
                self.assertEqual(usage.get("model"), SERVED_NAMES[kind])

    def test_retries_record_every_model_that_answered(self):
        calls = []

        def flaky(*_a, **_k):
            calls.append(1)
            if len(calls) == 1:
                err = M.AIError("cut off", transient=True)
                err.usage = {"in": 1, "out": 1, "think": 0, "cache_read": 0,
                             "model": "g-old"}
                raise err
            return "OK", {"in": 2, "out": 2, "think": 0, "cache_read": 0,
                          "model": "g-new"}
        real = M.ai_generate
        M.ai_generate = flaky
        try:
            _t, usage, tries = M.ai_generate_with_retry(
                ep("gemini"), "p", b"i", "image/png", 2, lambda s: None,
                lambda m: None)
        finally:
            M.ai_generate = real
        self.assertEqual(tries, 1)
        self.assertEqual(usage["model"], "g-old, g-new")
        self.assertEqual(usage["in"], 3)


class ServedModelInTheRun(unittest.TestCase):
    """Driven through describe_worker with the REAL process_one, the real
    client and a replayed stream: only the image read and the workbook write
    are stubbed. The request names gemini-3.7-flash; the stream says
    gemini-3.8-flash answered — a silent redirect, replayed."""

    def run_worker(self, lines, statuses_of=None):
        tmp = tempfile.mkdtemp()
        img = os.path.join(tmp, "a.jpg")
        Path(img).write_bytes(b"x")
        entry = {"path": img, "name": "a.jpg", "rel": "a.jpg", "ctx": "",
                 "article": "", "title": "", "size": 1, "admin_url": "",
                 "sidecar": ""}
        written = {}

        def capture(path, rows, pairs, rgb):
            written["rows"], written["pairs"] = rows, dict(pairs)
        said = []
        real = (M.prepare_image, M.write_report, M.log)
        M.prepare_image = lambda p, d, h: (b"img", "image/png", "")
        M.write_report = capture
        M.log = lambda m, *a: said.append(str(m))
        try:
            cfg = {"entries": [entry], "dest": "beside", "concurrency": 1,
                   "delay": 0, "out_dir": tmp, "run_stamp": "t",
                   "source": "test", "max_dim": 2000, "retries": 0,
                   "max_tokens": 8000, "skip": False, "endpoint": "G",
                   "profile": "P", "have_pymupdf": False}
            with StreamPatch(lines):
                M.describe_worker({"branding": {}}, cfg,
                                  ep("gemini", model="gemini-3.7-flash"),
                                  {"name": "P", "prompt": "p",
                                   "max_alt_chars": 125})
            sidecar = Path(M.sidecar_for(img)).read_text(encoding="utf-8")
            return written, sidecar, said
        finally:
            M.prepare_image, M.write_report, M.log = real
            shutil.rmtree(tmp, ignore_errors=True)

    def reply(self, model=None):
        body = {"candidates": [{"content": {"parts": [{"text": REPLY}]},
                                "finishReason": "STOP"}]}
        if model:
            body["modelVersion"] = model
        return ["data: " + json.dumps(body)]

    def test_the_redirect_is_on_the_sidecar_the_row_and_the_summary(self):
        written, sidecar, said = self.run_worker(
            self.reply("gemini-3.8-flash"))
        self.assertIn("Model:         gemini-3.7-flash", sidecar)
        self.assertIn("Served by:     gemini-3.8-flash", sidecar)
        row = written["rows"][0]
        self.assertTrue(str(row[M.REPORT_HEADERS.index("Status")])
                        .startswith("Described"), row)
        self.assertEqual(row[M.REPORT_HEADERS.index("Served Model")],
                         "gemini-3.8-flash")
        note = ("Requested gemini-3.7-flash, but the provider says "
                "gemini-3.8-flash answered.")
        self.assertEqual(written["pairs"]["Model served"], note)
        self.assertIn("Model: " + note, said)

    def test_an_unnamed_model_is_said_to_be_unnamed(self):
        written, sidecar, _said = self.run_worker(self.reply(None))
        self.assertIn("Served by:     not named by the provider", sidecar)
        self.assertEqual(
            written["rows"][0][M.REPORT_HEADERS.index("Served Model")], "")
        self.assertIn("did not say which model answered",
                      written["pairs"]["Model served"])

    def test_a_failed_row_keeps_the_model_that_refused(self):
        body = {"candidates": [{"content": {"parts": [{"text": "x"}]},
                                "finishReason": "MAX_TOKENS"}],
                "modelVersion": "gemini-3.8-flash"}
        tmp = tempfile.mkdtemp()
        try:
            img = os.path.join(tmp, "a.jpg")
            Path(img).write_bytes(b"x")
            entry = {"path": img, "name": "a.jpg", "rel": "a.jpg", "ctx": "",
                     "article": "", "title": "", "size": 1, "admin_url": "",
                     "sidecar": ""}
            cfg = {"dest": "beside", "skip": False, "have_pymupdf": False,
                   "max_dim": 2000, "retries": 0, "max_tokens": 300}
            real = (M.prepare_image, M.log)
            M.prepare_image = lambda p, d, h: (b"img", "image/png", "")
            M.log = lambda *a, **k: None
            try:
                with StreamPatch(["data: " + json.dumps(body)]):
                    row = M.process_one(entry, 1, cfg, ep("gemini"),
                                        {"name": "P", "prompt": "p",
                                         "max_alt_chars": 125})
            finally:
                M.prepare_image, M.log = real
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertTrue(row["status"].startswith("Failed:"), row["status"])
        self.assertEqual(row["served"], "gemini-3.8-flash")

    def test_a_skipped_row_asked_nothing(self):
        rows = [{"status": "Skipped (sidecar exists)", "served": ""}]
        self.assertEqual(M.run_served_note(rows, {"model": "m"}),
                         "No request was sent in this run.")

    def test_the_served_model_is_appended_after_the_link_column(self):
        """By name: 1.13.0 / 1.11.0 appended columns after it, so it is no
        longer the last one in either report. The AI Gate column went with
        the gate (OCR toolkit 1.16.0, describer 1.13.0); the describer's
        Record URL link moved from column 27 to 26."""
        for mod in (M, OCR):
            self.assertGreater(mod.REPORT_HEADERS.index("Served Model"),
                               mod.REPORT_LINK_COLS[0] - 1, mod.__name__)
            self.assertNotIn("AI Gate", mod.REPORT_HEADERS, mod.__name__)
            self.assertEqual(len(mod.REPORT_WIDTHS),
                             len(mod.REPORT_HEADERS), mod.__name__)
        self.assertEqual([M.REPORT_HEADERS[c - 1]
                          for c in M.REPORT_LINK_COLS],
                         ["Admin Record URL", "Record URL"])



class NoAIGate(unittest.TestCase):
    """1.13.0 (with the OCR toolkit's 1.16.0): the AI gate is gone. An
    image the downloader marks hidden or restricted is described like any
    other, in a run and in Preview; the report and summary say nothing of a
    gate."""

    HIDDEN = {"record": True, "visibility": "hidden", "access": "restricted"}
    PROFILE = {"name": "P", "prompt": "p", "max_alt_chars": 125}

    def _entry(self, tmp, meta=None):
        img = os.path.join(tmp, "a.jpg")
        Path(img).write_bytes(b"x")
        return M._entry(img, "a.jpg", meta)

    def _describing(self):
        """describe_one replaced: every image it is given is recorded and
        described."""
        asked = []
        real = M.describe_one

        def fake(entry, *a, **k):
            asked.append(entry["name"])
            sections = {"ALT TEXT": "A drafted description.",
                        "NOTES": "Uncertain: None."}
            return ("ALT TEXT\nA drafted description.\n", sections, [], 0,
                    "", {"in": 1, "out": 1}, {"url": "", "status": ""})
        M.describe_one = fake
        self.addCleanup(setattr, M, "describe_one", real)
        return asked

    def test_a_hidden_restricted_image_is_described(self):
        asked = self._describing()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        real = M.log
        M.log = lambda *a, **k: None
        try:
            cfg = {"dest": "beside", "skip": False, "have_pymupdf": False,
                   "max_dim": 2000, "retries": 0, "max_tokens": 300}
            row = M.process_one(self._entry(tmp, dict(self.HIDDEN)), 1, cfg,
                                ep("gemini"), self.PROFILE)
        finally:
            M.log = real
        self.assertEqual(asked, ["a.jpg"])
        self.assertEqual(row["status"], "Described")
        self.assertNotIn("gate", row)

    def test_the_worker_counts_no_held_back_images(self):
        self._describing()
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        written = {}
        real = (M.write_report, M.log)
        M.write_report = (lambda path, rows, pairs, rgb:
                          written.update(rows=rows, pairs=dict(pairs)))
        M.log = lambda *a, **k: None
        try:
            cfg = {"entries": [self._entry(tmp, dict(self.HIDDEN))],
                   "dest": "beside", "concurrency": 1, "delay": 0,
                   "out_dir": tmp, "run_stamp": "t", "source": "test",
                   "max_dim": 2000, "retries": 0, "max_tokens": 8000,
                   "skip": False, "endpoint": "G", "profile": "P",
                   "have_pymupdf": False}
            M.describe_worker({"branding": {}}, cfg, ep("gemini"),
                              self.PROFILE)
            with M.LOCK:
                summary = M.STATE.get("summary", "")
        finally:
            M.write_report, M.log = real
        self.assertEqual([k for k in written["pairs"]
                          if "gate" in k.lower() or "held back" in k.lower()],
                         [])
        self.assertNotIn("AI Gate", M.REPORT_HEADERS)
        self.assertTrue(summary.startswith("1 described"), summary)
        self.assertNotIn("not sent", summary)

    def test_preview_describes_a_hidden_image(self):
        import threading
        import urllib.request as ur
        from http.server import ThreadingHTTPServer
        asked = self._describing()
        tmp = tempfile.mkdtemp()
        entry = self._entry(tmp, dict(self.HIDDEN))
        target = ep("gemini", name="G")
        saved = (M.load_ai_config, M.MODEL, M.load_profiles)
        M.load_ai_config = lambda: {"endpoints": [target], "default": "G"}
        M.load_profiles = lambda: {"profiles": [
            {"name": "P", "prompt": "p", "max_alt_chars": 125,
             "description": ""}], "default": "P"}
        M.MODEL = [entry]
        session = M.load_session(Path("/nonexistent/session.json"))
        srv = ThreadingHTTPServer(("127.0.0.1", 0),
                                  M.make_handler(session,
                                                 M.build_page(session)))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = ur.build_opener(ur.ProxyHandler({}))
        try:
            body = {"paths": [entry["path"]], "dest": "beside",
                    "out_dir": tmp, "endpoint": "G", "profile": "P",
                    "max_tokens": "8000"}
            req = ur.Request(
                "http://127.0.0.1:{}/api/preview".format(port),
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Host": "127.0.0.1:{}".format(port)},
                method="POST")
            try:
                with opener.open(req, timeout=10) as resp:
                    out = json.loads(resp.read().decode("utf-8"))
            except ur.HTTPError as e:
                out = json.loads(e.read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()
            (M.load_ai_config, M.MODEL, M.load_profiles) = saved
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertEqual(asked, ["a.jpg"])
        self.assertNotIn("gate", (out.get("error") or "").lower())

    def test_the_page_has_no_override(self):
        """SOURCE check, said so: the body is built in runBody()."""
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ("aioverride", "ai_override", "gatehint", "AI Gate"):
            self.assertNotIn(token, page)
        self.assertNotIn("aioverride", M.FORM_FIELDS)

class ServedModelInTheEndpointTests(unittest.TestCase):
    """The three Test buttons: the shell's Settings page and each AI
    module's endpoint list. Each server is driven over HTTP (the modules)
    or through test_endpoint (the shell)."""

    REPLY = {"candidates": [{"content": {"parts": [{"text": "OK"}]}}],
             "modelVersion": "gemini-3.8-flash"}
    NOTE = ("Requested gemini-3.7-flash, but the provider says "
            "gemini-3.8-flash answered.")

    def test_the_shell_test_says_which_model_answered(self):
        real = SHELL.urllib.request.urlopen
        SHELL.urllib.request.urlopen = (
            lambda req, timeout=None: FakeResponse(
                json.dumps(self.REPLY).encode("utf-8")))
        try:
            out = SHELL.test_endpoint(ep("gemini", model="gemini-3.7-flash"))
        finally:
            SHELL.urllib.request.urlopen = real
        self.assertEqual(out, {"ok": True, "reply": "OK", "note": self.NOTE})

    def test_each_module_test_says_which_model_answered(self):
        import threading
        import urllib.request as ur
        from http.server import ThreadingHTTPServer
        target = ep("gemini", name="G", model="gemini-3.7-flash")
        for mod in (M, OCR):
            real = (mod.load_ai_config, mod.urllib.request.urlopen)
            mod.load_ai_config = lambda: {"endpoints": [target],
                                          "default": "G"}
            session = mod.load_session(Path("/nonexistent/session.json"))
            srv = ThreadingHTTPServer(
                ("127.0.0.1", 0),
                mod.make_handler(session, mod.build_page(session)))
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            # The module's own outbound call is faked AFTER the server is
            # up, and the test's own request goes through a saved opener.
            opener = ur.build_opener(ur.ProxyHandler({}))
            mod.urllib.request.urlopen = (
                lambda req, timeout=None: FakeResponse(
                    json.dumps(self.REPLY).encode("utf-8")))
            try:
                req = ur.Request(
                    "http://127.0.0.1:{}/api/ai/test".format(port),
                    data=json.dumps({"name": "G"}).encode("utf-8"),
                    headers={"Content-Type": "application/json",
                             "Host": "127.0.0.1:{}".format(port)},
                    method="POST")
                with opener.open(req, timeout=10) as resp:
                    out = json.loads(resp.read().decode("utf-8"))
            finally:
                srv.shutdown()
                srv.server_close()
                mod.load_ai_config, mod.urllib.request.urlopen = real
            self.assertEqual(out.get("note"), self.NOTE, mod.__name__)

    def test_each_page_shows_the_note(self):
        """Text, not behavior: the line is one expression inside a click
        handler that needs a page's worth of stubs to drive. What is
        asserted is that the served bytes carry it."""
        for mod in (M, OCR):
            html = mod.build_page({"branding": {}}).decode("utf-8")
            self.assertIn("(data.note?' · '+data.note:'')", html,
                          mod.__name__)
        ui = (ROOT / "app" / "ui.py").read_text(encoding="utf-8")
        self.assertIn('(r.note ? " · " + esc(r.note) : "")', ui)


# ---------------------------------------------------------------------------
# 1.12.0: the sidecar header, the accessibility notice, record metadata and
# the record check. Fixtures name no real collection, person or institution.
# ---------------------------------------------------------------------------
from unittest import mock   # noqa: E402

REC_EP = {"name": "Example Endpoint", "kind": "anthropic",
          "model": "example-model-1"}
REC_RECORD = {"url": "https://repository.example.edu/sample-gallery/94",
              "fields": [("Record title", "Ada Example"),
                         ("Birth date (record)", "July 15, 1950"),
                         ("Death date (record)", "June 16, 1994")],
              "state": "published"}
REC_NOTICE = "Example notice for this install. Ask the example desk."
REC_EXPECTED = """\
================================================================================
TEXT EQUIVALENT     **AI GENERATED**
================================================================================
Source:        sample-gallery_1008_native_public_current_X.jpeg
Generated:     2026-10-17 14:52 · DC Admin Suite · {name} {version}
Endpoint:      Example Endpoint (anthropic)
Model:         example-model-1
Served by:     example-model-1
Profile:       Example profile
Context ID:    sample-gallery
Article ID:    1008
Record URL:    https://repository.example.edu/sample-gallery/94
Record check:  2026-10-26 · record reconciliation by Example Endpoint (settled)

--- ACCESSIBILITY NOTICE -------------------------------------------------------
Example notice for this install. Ask the example desk.

--- ALT TEXT -------------------------------------------------------------------
Headstone for Ada Example.

--- TRANSCRIPTION --------------------------------------------------------------
[Headstone face]
ADA EXAMPLE[?]
Reading: Ada Example.

--- NOTES ----------------------------------------------------------------------
Object type: headstone
Uncertain: None remaining.

--- RECORD ---------------------------------------------------------------------
Record title:         Ada Example
Birth date (record):  July 15, 1950
Death date (record):  June 16, 1994
Agreement:            The record agrees.
The record is a second, independent reading by the cataloguer. The transcription above is unchanged; the Reading, alt text, description and Uncertain line use the record only where it agrees with the image.
================================================================================
"""


class SidecarFormat112(unittest.TestCase):
    def entry(self):
        return {"name": "sample-gallery_1008_native_public_current_X.jpeg",
                "ctx": "sample-gallery", "article": "1008"}

    def sections(self):
        return {"ALT TEXT": "Headstone for Ada Example.",
                "TRANSCRIPTION": "[Headstone face]\nADA EXAMPLE[?]\n"
                                 "Reading: Ada Example.",
                "NOTES": "Object type: headstone\nUncertain: None remaining."}

    def test_whole_sidecar_line_for_line(self):
        text = M.build_sidecar(
            self.entry(), self.sections(), REC_EP, "Example profile",
            "2026-10-17 14:52", served="example-model-1", record=REC_RECORD,
            check={"verdict": "settled", "agreement": "The record agrees.",
                   "by": "Example Endpoint", "date": "2026-10-26"},
            notice=REC_NOTICE)
        want = REC_EXPECTED.format(name=M.MANIFEST["name"],
                                   version=M.MANIFEST["version"])
        self.assertEqual(text.splitlines(), want.splitlines())

    def test_no_status_line_and_old_labels_gone(self):
        text = M.build_sidecar(self.entry(), self.sections(), REC_EP, "P",
                               "2026-01-01 00:00")
        self.assertNotIn("Status:", text)
        self.assertNotIn("Source image:", text)
        self.assertIn("\nSource:        ", text)

    def test_unchecked_record_gets_url_but_no_record_section(self):
        text = M.build_sidecar(self.entry(), self.sections(), REC_EP, "P",
                               "2026-01-01 00:00", record=REC_RECORD,
                               check={"status": "not run (no doubts listed)",
                                      "verdict": ""})
        self.assertIn("Record URL:    https://repository.example.edu/", text)
        self.assertNotIn("Record check:", text)
        self.assertNotIn("--- RECORD ---", text)

    def test_notice_falls_back_to_neutral(self):
        self.assertEqual(M.ai_notice({}), M.NEUTRAL_AI_NOTICE)
        self.assertEqual(M.ai_notice({"branding": {"ai_notice": "  "}}),
                         M.NEUTRAL_AI_NOTICE)
        self.assertEqual(M.ai_notice({"branding": {"ai_notice": "Ours.\n"}}),
                         "Ours.")
        text = M.build_sidecar(self.entry(), self.sections(), REC_EP, "P",
                               "2026-01-01 00:00", notice=None)
        lines = text.splitlines()
        at = lines.index(M.rule_line("ACCESSIBILITY NOTICE"))
        self.assertEqual(lines[at + 1], M.NEUTRAL_AI_NOTICE)
        self.assertLess(at, lines.index(M.rule_line("ALT TEXT")))

    def test_neutral_notice_names_no_one(self):
        self.assertNotIn("@", M.NEUTRAL_AI_NOTICE)
        self.assertNotIn("Librar", M.NEUTRAL_AI_NOTICE)


def _workbook(path, header, rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.append(header)
    for r in rows:
        ws.append(r)
    wb.save(path)


REC_HEADER = ["manuscript_id", "publication", "front_end_url", "title",
              "submitted_by", "authors", "author1_fname", "author1_lname",
              "author1_email", "abstract", "publication_date", "alt_text",
              "native_filename", "keywords"]


def _rec_row(article, ctx="sample-gallery", url=None):
    import datetime as _dt
    return [article, ctx,
            url or "https://repository.example.edu/{}/{}".format(ctx, 7),
            "Planting <b>peas</b> &amp; beans", "submitter@example.edu",
            json.dumps([{"FNAME": "Pat", "MNAME": "Q.", "LNAME": "Example",
                         "EMAIL": "pat@example.edu", "SUFFIX": "Jr."},
                        {"CORPORATE_AUTHOR": "Example Class",
                         "IS_CORPORATE_AUTHOR": 1}]),
            "Pat", "Example", "pat@example.edu", "<p>An abstract.</p>",
            _dt.datetime(1933, 4, 12), "Existing alt text", "f.gif",
            "Book 1, Page 2"]


class RecordWorkbook112(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dcid-rec-")
        self.path = os.path.join(self.tmp, "inv.xlsx")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_join_key_fields_and_what_is_never_read(self):
        _workbook(self.path, REC_HEADER,
                  [_rec_row(1046), _rec_row(1046), _rec_row(1047, url="x")])
        recs, dupes = M.load_record_workbook(self.path)
        self.assertEqual(dupes, 1)
        rec = recs[("sample-gallery", "1046")]
        self.assertEqual(rec["url"],
                         "https://repository.example.edu/sample-gallery/7")
        self.assertEqual(recs[("sample-gallery", "1047")]["url"], "")
        got = dict(rec["fields"])
        self.assertEqual(got["Record title"], "Planting peas & beans")
        self.assertEqual(got["Creator (record)"],
                         "Pat Q. Example, Jr.; Example Class")
        self.assertEqual(got["Abstract"], "An abstract.")
        self.assertEqual(got["Publication date (record)"], "1933-04-12")
        self.assertEqual(got["Keywords"], "Book 1, Page 2")
        flat = json.dumps(rec)
        for never in ("@", "Existing alt text", "f.gif"):
            self.assertNotIn(never, flat)

    def test_missing_join_columns_refused_by_name(self):
        _workbook(self.path, ["title", "front_end_url"], [["t", "u"]])
        with self.assertRaises(ValueError) as cm:
            M.load_record_workbook(self.path)
        self.assertIn("manuscript_id", str(cm.exception))
        self.assertIn("publication", str(cm.exception))

    def test_unreadable_and_empty_workbooks_say_so(self):
        bad = os.path.join(self.tmp, "bad.xlsx")
        with open(bad, "w") as f:
            f.write("not a workbook")
        with self.assertRaises(ValueError):
            M.load_record_workbook(bad)
        _workbook(self.path, REC_HEADER, [])
        with self.assertRaises(ValueError) as cm:
            M.load_record_workbook(self.path)
        self.assertIn("no row", str(cm.exception))


class RecordRules1125(unittest.TestCase):
    """1.12.5: a date read out of a creator's name, a creator written as
    the image's maker, and a label in the record's title that may be quoted
    once, attributed."""
    TITLE = "Label--Example St., Between First & Second"
    REC = {"url": "", "fields": [
        ("Record title", TITLE),
        ("Creator (record)", "The Example Class 1910-11"),
        ("Keywords", "Book 9, Page 99, Image no. 09")], "state": ""}

    def test_the_prompt_carries_the_rules(self):
        p = M.RECORD_CHECK_PROMPT
        self.assertNotIn("__DATELABELS__", p)
        for label in M.RECORD_DATE_LABELS:
            self.assertIn(label, p)
        self.assertIn("a group or class named for a year is a name", p)
        self.assertIn("say only that the record lists them as creator", p)
        self.assertIn("The record's title reads", p)
        self.assertIn("Never put the record's label in the ALT TEXT", p)

    def test_every_date_label_is_a_record_field_label(self):
        labels = {label for _col, label in M.RECORD_FIELDS}
        for label in M.RECORD_DATE_LABELS:
            self.assertIn(label, labels)

    def test_a_year_from_a_name_is_reported(self):
        first = {"ALT TEXT": "Two children.", "DESCRIPTION": "Two children."}
        merged = dict(first, DESCRIPTION="Two children in a yard "
                      "(identified in the record, dating to 1910\u20131911).")
        self.assertEqual(M.record_year_not_dated(first, merged, "", self.REC),
                         ["1910", "1911"])
        self.assertEqual(M.record_year_not_dated(
            first, dict(first), "It dates the photograph to 1910.",
            self.REC), ["1910"])

    def test_a_name_repeated_as_written_gives_no_year(self):
        first = {"ALT TEXT": "Two children.", "DESCRIPTION": "Two children."}
        said = "The record lists The Example Class 1910-11 as creator."
        self.assertEqual(M.record_year_not_dated(first, dict(first), said,
                                                 self.REC), [])
        said += " It dates the image to 1910-11."
        self.assertEqual(M.record_year_not_dated(first, dict(first), said,
                                                 self.REC), ["1910", "1911"])

    def test_a_year_the_record_dates_or_the_image_shows_is_not(self):
        rec = {"url": "", "fields": [("Date range (record)", "1910-11")],
               "state": ""}
        first = {"ALT TEXT": "A house.", "DESCRIPTION": "A house.",
                 "TRANSCRIPTION": "[Caption]\nBuilt 1938"}
        merged = dict(first, DESCRIPTION="A house built in 1938, dated in "
                      "the record 1910\u20131911.")
        self.assertEqual(M.record_year_not_dated(first, merged, "", rec), [])
        quoted = dict(first, DESCRIPTION='The record\'s title reads '
                      '"Example House, Moved 1952".')
        self.assertEqual(M.record_year_not_dated(first, quoted, "", rec), [])
        self.assertEqual(M.record_year_not_dated(first, merged, "", None), [])
        self.assertEqual(M.years_in("1910-11 and 1802/03"),
                         {"1910", "1911", "1802", "1803"})

    def test_the_merge_reports_a_year_from_a_name(self):
        first = {"ALT TEXT": "Two children.", "NOTES": "Uncertain: None."}
        raw = ("--- ALT TEXT ---\nTwo children.\n--- DESCRIPTION ---\nTwo "
               "children, dating to 1910.\n--- AGREEMENT ---\nVerdict: "
               "agrees\nIt agrees.\n")
        _m, _v, _s, notes = M.merge_record_reply(first, raw, self.REC)
        self.assertTrue(any("gives a year" in n and "1910" in n
                            for n in notes))
        clean = raw.replace(", dating to 1910", "")
        _m, _v, _s, notes = M.merge_record_reply(first, clean, self.REC)
        self.assertFalse(any("gives a year" in n for n in notes))

    def test_the_title_quoted_once_and_attributed_is_allowed(self):
        sec = {"ALT TEXT": "A board house.",
               "DESCRIPTION": 'A board house. The record\u2019s title reads '
                              '"' + self.TITLE + '".'}
        self.assertEqual(M.quoted_record_wording(sec, self.REC), [])
        sec["DESCRIPTION"] = sec["DESCRIPTION"].replace("\u2019", "'")
        self.assertEqual(M.quoted_record_wording(sec, self.REC), [])

    def test_the_title_anywhere_else_is_still_reported(self):
        q = '"' + self.TITLE + '"'
        want = [M._plain(self.TITLE)]
        alt = {"ALT TEXT": "The record's title reads " + q + ".",
               "DESCRIPTION": "A house."}
        self.assertEqual(M.quoted_record_wording(alt, self.REC), want)
        unnamed = {"DESCRIPTION": "Identified in the record as " + q + "."}
        self.assertEqual(M.quoted_record_wording(unnamed, self.REC), want)
        part = {"DESCRIPTION": 'The record\'s title reads "Label--Example '
                               'St., Between First".'}
        self.assertEqual(M.quoted_record_wording(part, self.REC),
                         ["label example st between first"])
        twice = {"DESCRIPTION": "The record's title reads " + q + ". The "
                                "record's title reads " + q + "."}
        self.assertEqual(M.quoted_record_wording(twice, self.REC), want)
        earlier = {"DESCRIPTION": "The record's title is long. A house "
                                  "called " + q + "."}
        self.assertEqual(M.quoted_record_wording(earlier, self.REC), want)


class KeptSpellings(unittest.TestCase):
    """1.14.2: once the image's spelling is put back, the Uncertain line,
    the Agreement and the verdict no longer say the record settled it."""
    TITLE = "Label--Example St., Between First & Second"
    REC = {"url": "", "fields": [("Record title", TITLE)], "state": ""}
    TRANS = "[Caption below photograph]\nLabel- Example St., between First + Secnd"
    FIRST = {"ALT TEXT": 'A house, "Label- Example St., between First + '
                         'Secnd".', "TRANSCRIPTION": TRANS,
             "NOTES": "Uncertain: the last word."}

    def reply(self, uncertain="None; the record's title settled Second.",
              verdict="settled"):
        return ('--- ALT TEXT ---\nA house, "Label- Example St., between '
                'First + Second".\n--- NOTES ---\nObject type: photograph\n'
                'Uncertain: ' + uncertain + '\n--- AGREEMENT ---\nVerdict: '
                + verdict + '\nThe title settles Second.\n')

    def test_a_settled_word_kept_as_the_image_spells_it(self):
        merged, verdict, said, notes = M.merge_record_reply(
            self.FIRST, self.reply(), self.REC)
        self.assertEqual(merged["ALT TEXT"], 'A house, "Label- Example St., '
                         'between First + Secnd [sic]".')
        self.assertIn('Uncertain: The image reads "Secnd" where the record '
                      'check quoted "Second"; the image\'s spelling is '
                      'quoted.', merged["NOTES"])
        self.assertNotIn("settled", merged["NOTES"])
        self.assertIn("Object type: photograph", merged["NOTES"])
        self.assertEqual(verdict, "conflict")
        self.assertTrue(said.startswith("The image's spelling was kept where "
                                        'the record check quoted it '
                                        'otherwise: "Secnd" (the record '
                                        'check quoted "Second").'), said)
        self.assertTrue(said.endswith("The title settles Second."), said)
        self.assertIn("verdict conflict", " ".join(notes))

    def test_other_doubts_are_kept(self):
        merged, verdict, _s, _n = M.merge_record_reply(
            self.FIRST, self.reply("the first word.", "partly"), self.REC)
        self.assertIn('Uncertain: the first word; the image reads "Secnd"',
                      merged["NOTES"])
        self.assertEqual(verdict, "partly")

    def test_a_record_that_does_not_spell_it_is_not_a_conflict(self):
        other = {"url": "", "fields": [("Record title", "Another title")],
                 "state": ""}
        _m, verdict, said, _n = M.merge_record_reply(
            self.FIRST, self.reply(), other)
        self.assertEqual(verdict, "settled")
        self.assertTrue(said.startswith("The image's spelling was kept"))

    def test_nothing_restored_leaves_all_as_it_was(self):
        good = self.reply().replace("First + Second", "First + Secnd [sic]")
        merged, verdict, said, _n = M.merge_record_reply(
            self.FIRST, good, self.REC)
        self.assertIn("Uncertain: None; the record's title settled Second.",
                      merged["NOTES"])
        self.assertEqual((verdict, said), ("settled",
                                           "The title settles Second."))

    def test_the_helpers(self):
        self.assertEqual(M._cased("hartwell", 'x "Hartwell" y'),
                         "Hartwell")
        self.assertEqual(M.kept_spellings(
            ["sts -> st"], {"ALT TEXT": '"37th and Harmon Sts"'},
            {"TRANSCRIPTION": "37th and Harmon St"}), [("Sts", "St")])
        self.assertEqual(M.note_kept_spellings({"NOTES": "Process: print"},
                                               [("Sts", "St")])["NOTES"],
                         'Process: print\nUncertain: The image reads "St" '
                         'where the record check quoted "Sts"; the image\'s '
                         'spelling is quoted.')
        self.assertTrue(M.record_spells(self.REC, ["SECOND"]))
        self.assertFalse(M.record_spells(self.REC, ["Secon"]))


class RecordRules1126(unittest.TestCase):
    """1.12.6: the image's text quoted letter for letter, never in the
    record's spelling; the record's labeled title quoted every time."""
    TITLE = "Label--Example St., Between First & Second"
    REC = {"url": "", "fields": [("Record title", TITLE)], "state": ""}
    TRANS = ("[Caption below photograph]\nLabel- Example St., between\n"
             "First + Secnd [?]")

    def test_the_prompt_carries_the_rules(self):
        p = M.RECORD_CHECK_PROMPT
        self.assertIn("letter for letter", p)
        self.assertIn("give the record's spelling in the AGREEMENT", p)
        self.assertIn("the DESCRIPTION quotes the whole", p)
        self.assertNotIn("may quote the whole", p)

    def test_a_respelled_caption_is_reported(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "ALT TEXT": 'A house, "Label- Example St., between First + '
                           'Second".'}
        self.assertEqual(M.respelled_quotes(sec),
                         [("label example st between first second",
                           "secnd -> second")])

    def test_the_caption_as_written_is_not(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "ALT TEXT": 'A house, "Label- Example St., between First + '
                           'Secnd".',
               "DESCRIPTION": 'A house. The record\'s title reads "'
                              + self.TITLE + '".'}
        self.assertEqual(M.respelled_quotes(sec), [])

    def test_the_title_unnamed_in_the_description_is_reported(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "DESCRIPTION": 'A house captioned "' + self.TITLE + '".'}
        self.assertEqual(len(M.respelled_quotes(sec)), 1)

    def test_short_or_different_quotes_are_not(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "ALT TEXT": 'A house, "First + Second", "Label- Other Rd., '
                           'near Third + Fourth".'}
        self.assertEqual(M.respelled_quotes(sec), [])
        self.assertEqual(M.respelled_quotes({"ALT TEXT": '"a b c"'}), [])

    def test_the_merge_names_it_once(self):
        first = {"ALT TEXT": 'A house, "Label- Example St., between First '
                             '+ Secnd".', "TRANSCRIPTION": self.TRANS,
                 "NOTES": "Uncertain: last word"}
        raw = ('--- ALT TEXT ---\nA house, "Label- Example St., between '
               'First + Second".\n--- NOTES ---\nUncertain: last word\n'
               '--- AGREEMENT ---\nVerdict: no help\nIt helps.\n')
        merged, _v, _s, notes = M.merge_record_reply(first, raw, self.REC)
        # 1.14.1: restored, not only reported; the draft doubted the word
        # ([?] in the transcription), so no [sic].
        self.assertIn("the image's spelling was restored (second -> secnd)",
                      " ".join(notes))
        self.assertFalse(any("changes its spelling (" in n for n in notes),
                         notes)
        self.assertFalse(any("quotes the record" in n for n in notes), notes)
        self.assertEqual(merged["ALT TEXT"], 'A house, "Label- Example St., '
                         'between First + Secnd".')



class RecordSic114(unittest.TestCase):
    """1.14.0: the image's spelling kept, with [sic] after a word the
    record spells differently; the checks read past the mark."""
    TRANS = ("[Caption below photograph]\nLabel- Example St., between\n"
             "First + Secnd")
    REC = {"url": "", "fields": [("Record title",
                                  "Label Example St between First Second")],
           "state": ""}

    def test_the_prompt_carries_the_rule(self):
        p = M.RECORD_CHECK_PROMPT
        self.assertIn("write [sic] right after that word", p)
        self.assertIn("neither marks it [?] nor names it as uncertain", p)
        self.assertIn("give the record's spelling in the AGREEMENT", p)
        self.assertNotIn("AGREEMENT instead", p)

    def test_without_sic(self):
        self.assertEqual(M._without_sic("First + Secnd [sic] St."),
                         "First + Secnd St.")
        self.assertEqual(M._without_sic("Secnd [SIC]"), "Secnd")
        self.assertEqual(M._without_sic(None), "")

    def test_a_caption_as_written_with_sic_is_not_respelled(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "ALT TEXT": 'A house, "Label- Example St., between First + '
                           'Secnd [sic]".'}
        self.assertEqual(M.respelled_quotes(sec), [])
        self.assertEqual(M.sic_not_in_image(sec), [])
        # The caption runs on past the marked word, as real ones do: read
        # as a word, the mark would shift the rest of the quotation.
        sec = {"TRANSCRIPTION": self.TRANS + " Ave. North",
               "ALT TEXT": 'A house, "Label- Example St., between First + '
                           'Secnd [sic] Ave.".'}
        self.assertEqual(M.respelled_quotes(sec), [])
        self.assertEqual(M.sic_not_in_image(sec), [])

    def test_the_record_spelling_with_sic_is_still_respelled(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "ALT TEXT": 'A house, "Label- Example St., between First + '
                           'Second [sic]".'}
        self.assertEqual(M.respelled_quotes(sec),
                         [("label example st between first second",
                           "secnd -> second")])
        self.assertEqual(M.sic_not_in_image(sec), ["second"])

    def test_sic_outside_a_quotation(self):
        sec = {"TRANSCRIPTION": self.TRANS,
               "DESCRIPTION": "The caption names Secnd [sic] and Second "
                              "[sic] Street."}
        self.assertEqual(M.sic_not_in_image(sec), ["second"])
        self.assertEqual(M.sic_not_in_image(
            {"ALT TEXT": "A house, Smyth [sic]."}), ["smyth"])

    def test_record_wording_is_read_past_sic(self):
        sec = {"TRANSCRIPTION": "",
               "ALT TEXT": 'A house, "Label Example St between First '
                           '[sic] Second".'}
        self.assertEqual(M.quoted_record_wording(sec, self.REC),
                         ["label example st between first second"])

    def test_the_merge(self):
        first = {"ALT TEXT": 'A house, "Label- Example St., between First '
                             '+ Secnd".', "TRANSCRIPTION": self.TRANS,
                 "NOTES": "Uncertain: None."}
        good = ('--- ALT TEXT ---\nA house, "Label- Example St., between '
                'First + Secnd [sic]".\n--- NOTES ---\nUncertain: None.\n'
                '--- AGREEMENT ---\nVerdict: conflict\nThe record spells '
                'it Second.\n')
        _m, _v, _s, notes = M.merge_record_reply(first, good, self.REC)
        self.assertFalse(any("spelling" in n or "[sic]" in n
                             for n in notes), notes)
        bad = good.replace("First + Secnd [sic]", "First + Second [sic]")
        merged, _v, _s, notes = M.merge_record_reply(first, bad, self.REC)
        # 1.14.1: the image's word put back before [sic] is judged, so the
        # mark now follows the image's spelling, once.
        self.assertEqual(merged["ALT TEXT"], 'A house, "Label- Example St., '
                         'between First + Secnd [sic]".')
        self.assertIn("the image's spelling was restored (second -> secnd)",
                      " ".join(notes))
        self.assertFalse(any("[sic] follows" in n for n in notes), notes)



class RestoreSpelling1141(unittest.TestCase):
    """1.14.1: a respelled quotation gets the transcription's words back."""
    SURE = "[Caption below photograph]\nAda Street, between Main & Smyth Lane"
    DOUBT = ("[Caption below photograph]\nAda Street, between Main & "
             "Smyth [?] Lane")

    def test_a_sure_word_is_restored_with_sic(self):
        sec = {"TRANSCRIPTION": self.SURE,
               "ALT TEXT": 'A house, "Ada Street, between Main & Smith '
                           'Lane".'}
        out, done = M.restore_image_spelling(sec)
        self.assertEqual(out["ALT TEXT"], 'A house, "Ada Street, between '
                         'Main & Smyth [sic] Lane".')
        self.assertEqual(done, ["smith -> smyth"])
        self.assertEqual(M.respelled_quotes(out), [])
        self.assertEqual(M.sic_not_in_image(out), [])

    def test_a_doubted_word_is_restored_without_sic(self):
        sec = {"TRANSCRIPTION": self.DOUBT,
               "DESCRIPTION": 'The caption reads "Ada Street, between Main '
                              '& Smith Lane." More.'}
        out, done = M.restore_image_spelling(sec)
        self.assertEqual(out["DESCRIPTION"], 'The caption reads "Ada Street, '
                         'between Main & Smyth Lane." More.')
        self.assertEqual(done, ["smith -> smyth"])

    def test_an_existing_sic_is_not_doubled(self):
        sec = {"TRANSCRIPTION": self.SURE,
               "ALT TEXT": 'A house, "Ada Street, between Main & Smith [sic] '
                           'Lane".'}
        out, _done = M.restore_image_spelling(sec)
        self.assertEqual(out["ALT TEXT"], 'A house, "Ada Street, between '
                         'Main & Smyth [sic] Lane".')

    def test_what_is_left_alone(self):
        title = "Ada Street, between Main & Smith Lane"
        sec = {"TRANSCRIPTION": self.SURE,
               "ALT TEXT": 'A house, "Ada Street, between Main & Smyth '
                           'Lane", "Other Road, near North & South".',
               "DESCRIPTION": 'A house. The record\'s title reads "' + title
                              + '".'}
        out, done = M.restore_image_spelling(sec)
        self.assertEqual((out, done), (sec, []))
        self.assertEqual(M.restore_image_spelling({"ALT TEXT": '"a b c d"'}),
                         ({"ALT TEXT": '"a b c d"'}, []))

    def test_two_words_in_one_quotation(self):
        sec = {"TRANSCRIPTION": "[Sign]\nGrand Opening of the Colonel Hotle "
                                "Barbr Shop Today",
               "ALT TEXT": 'A sign, "Grand Opening of the Colonel Hotel '
                           'Barber Shop Today".'}
        out, done = M.restore_image_spelling(sec)
        self.assertEqual(out["ALT TEXT"], 'A sign, "Grand Opening of the '
                         'Colonel Hotle [sic] Barbr [sic] Shop Today".')
        self.assertEqual(done, ["hotel -> hotle, barber -> barbr"])


class Respelling1144(unittest.TestCase):
    """1.14.4: a quotation is restored only where it is the image's text
    with a word respelled — not where it reads past a bracketed note, a
    word split across lines or spaced out, or another phrase of the image."""

    def same(self, trans, quote):
        sec = {"TRANSCRIPTION": trans, "ALT TEXT": 'A sign, "' + quote + '".'}
        out, done = M.restore_image_spelling(sec)
        self.assertEqual((out, done), (sec, []))
        self.assertEqual(M.respelled_quotes(sec), [])
        return sec

    def test_a_bracketed_note_is_not_the_images_text(self):
        self.same("[Text above entrance]\nGENERAL STORE\nOPEN SUNDAYS",
                  "Entrances GENERAL STORE OPEN SUNDAYS")

    def test_a_word_touching_a_note_is_never_respelled(self):
        self.same("[Sign]\nFRESH BAKED BRE[faded] DAILY TREATS",
                  "FRESH BAKED BREAD DAILY TREATS")
        self.same("[Sign]\nFRESH BAKED [faded]READ DAILY TREATS",
                  "FRESH BAKED BREAD DAILY TREATS")

    def test_a_word_split_across_lines_reads_whole(self):
        # "MIDNIG" is like "MIDNIGHT" (0.86): only reading the letters
        # whole, the note between the words left out, keeps it as written.
        self.same("[Sign]\nOPEN EVERY DAY [torn] UNTIL MIDNIG\nHT",
                  "OPEN EVERY DAY UNTIL MIDNIGHT")

    def test_letters_spaced_out_read_whole(self):
        self.same("[Banner]\nF·R·E·S·H fish sold here daily",
                  "FRESH fish sold here daily")

    def test_another_phrase_of_the_image_is_not_a_respelling(self):
        self.same("[Lettering]\nMary's & Tom's\nFRESH FISH CRAB HOUSE "
                  "FRESH FISH", "Mary's & Tom's Crab House")

    def test_a_respelling_beside_a_mark_is_still_restored(self):
        sec = {"TRANSCRIPTION": "[Sign]\nGrand Opening of the Colonel "
                                "Hotle [?] Barber Shop Today",
               "ALT TEXT": 'A sign, "Grand Opening of the Colonel Hotel '
                           'Barber Shop Today".'}
        out, done = M.restore_image_spelling(sec)
        self.assertEqual(out["ALT TEXT"], 'A sign, "Grand Opening of the '
                         'Colonel Hotle Barber Shop Today".')
        self.assertEqual(done, ["hotel -> hotle"])
        self.assertEqual(M.respelled_quotes(sec),
                         [("grand opening of the colonel hotel barber shop "
                           "today", "hotle -> hotel")])
        # A mark written against its word is still a mark, not a note.
        sec["TRANSCRIPTION"] = sec["TRANSCRIPTION"].replace("Hotle [?]",
                                                            "Hotle[?]")
        out, done = M.restore_image_spelling(sec)
        self.assertEqual(done, ["hotel -> hotle"])
        self.assertIn('Colonel Hotle Barber', out["ALT TEXT"])

    def test_the_two_functions_agree(self):
        cases = [("[Note]\nAda Street, between Main & Smyth Lane",
                  "Ada Street, between Main & Smith Lane"),
                 ("[Text above entrance]\nGENERAL STORE\nOPEN SUNDAYS",
                  "Entrances GENERAL STORE OPEN SUNDAYS"),
                 ("[Sign]\nOPEN EVERY DAY UNTIL MID\nNIGHT",
                  "OPEN EVERY DAY UNTIL MIDNIGHT")]
        for trans, quote in cases:
            sec = {"TRANSCRIPTION": trans,
                   "ALT TEXT": 'A sign, "' + quote + '".'}
            self.assertEqual(bool(M.restore_image_spelling(sec)[1]),
                             bool(M.respelled_quotes(sec)), quote)


class Fallback1150(unittest.TestCase):
    """1.15.0: when the endpoint gives no usable answer for an image, the
    whole image is described again on the fallback endpoint, at most
    cfg["fallbacks"] times a run."""

    REPLY = ("--- ALT TEXT ---\nA printed page with a title.\n"
             "--- NOTES ---\nObject type: page\nUncertain: None.\n")

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dcid-fb-")
        self.img = os.path.join(self.dir, "page.jpg")
        Path(self.img).write_bytes(b"\xff\xd8 not decoded here")
        self.entry = M._entry(self.img, "page.jpg", {})
        self.gem = dict(ep("gemini"), name="G", model="g-model")
        self.cla = dict(ep("anthropic"), name="C", model="c-model")
        self.asked = []
        real = (M.prepare_image, M.ai_generate_with_retry, M.log)
        M.prepare_image = lambda p, d, h: (b"img", "image/jpeg", "")
        M.log = lambda *a, **k: None

        def generate(endpoint, *a, **k):
            self.asked.append(endpoint["name"])
            how = self.behave.get(endpoint["name"], "answer")
            if how == "answer":
                return self.REPLY, {"in": 10, "out": 20, "think": 5,
                                    "cache_read": 0,
                                    "model": endpoint["model"]}, 0
            e = M.AIError(how)
            e.usage = {"in": 7, "out": 3, "think": 0, "cache_read": 0,
                       "model": endpoint["model"]}
            e.retries = 1
            raise e
        M.ai_generate_with_retry = generate
        self.addCleanup(self.restore, real)
        self.behave = {}

    def restore(self, real):
        M.prepare_image, M.ai_generate_with_retry, M.log = real
        shutil.rmtree(self.dir, ignore_errors=True)

    def cfg(self, fallback=True, cap=50):
        return {"dest": "beside", "skip": False, "have_pymupdf": False,
                "max_dim": 2000, "retries": 0, "max_tokens": 1000,
                "fallback_ep": self.cla if fallback else None,
                "fallbacks": cap, "fallbacks_used": 0}

    def row(self, cfg):
        return M.process_one(self.entry, 1, cfg, self.gem,
                             {"name": "P", "prompt": "p",
                              "max_alt_chars": 125})

    def sidecar(self):
        return Path(M.sidecar_for(self.img)).read_text(encoding="utf-8")

    def test_a_provider_stop_goes_to_the_fallback(self):
        self.behave = {"G": "The endpoint stopped generating early (the "
                            "provider gave the reason 'recitation')"}
        cfg = self.cfg()
        row = self.row(cfg)
        self.assertEqual(self.asked, ["G", "C"])
        self.assertTrue(row["status"].startswith("Described (described by "
                                                 "the fallback C after G:"),
                        row["status"])
        self.assertTrue(row["fallback"].startswith("C after G: "),
                        row["fallback"])
        self.assertIn("recitation", row["fallback"])
        self.assertEqual(row["served"], "c-model")
        self.assertEqual((row["in_tok"], row["out_tok"]), (17, 23))
        self.assertEqual(row["retries"], 1)
        side = self.sidecar()
        self.assertIn("Endpoint:      C (anthropic)", side)
        self.assertIn("Served by:     c-model", side)
        self.assertIn("Fallback:      after G: ", side)
        self.assertEqual(cfg["fallbacks_used"], 1)

    def test_an_answer_is_never_sent_to_the_fallback(self):
        cfg = self.cfg()
        row = self.row(cfg)
        self.assertEqual(self.asked, ["G"])
        self.assertEqual((row["status"], row["fallback"]), ("Described", ""))
        self.assertNotIn("Fallback:", self.sidecar())
        self.assertEqual(cfg["fallbacks_used"], 0)

    def test_without_a_fallback_the_row_fails_as_before(self):
        self.behave = {"G": "HTTP 401: bad key"}
        row = self.row(self.cfg(fallback=False))
        self.assertEqual(self.asked, ["G"])
        self.assertTrue(row["status"].startswith("Failed: HTTP 401"),
                        row["status"])
        self.assertEqual(row["fallback"], "")

    def test_a_file_that_cannot_be_read_is_not_the_endpoints_fault(self):
        def unreadable(*_a):
            raise M.FileError("Could not read the image")
        M.prepare_image = unreadable
        cfg = self.cfg()
        row = self.row(cfg)
        self.assertEqual(self.asked, [])
        self.assertTrue(row["status"].startswith("Failed: Could not read"))
        self.assertEqual(cfg["fallbacks_used"], 0)

    def test_both_failing_fails_the_row_with_both_reasons(self):
        self.behave = {"G": "first stop", "C": "second stop"}
        row = self.row(self.cfg())
        self.assertEqual(self.asked, ["G", "C"])
        self.assertIn("first stop", row["status"])
        self.assertIn("second stop", row["status"])
        self.assertTrue(row["fallback"].startswith("asked C after G: "),
                        row["fallback"])
        self.assertEqual((row["in_tok"], row["out_tok"]), (14, 6))
        self.assertEqual(row["retries"], 2)

    def test_the_cap_is_shared_by_the_run(self):
        self.behave = {"G": "stop"}
        cfg = self.cfg(cap=1)
        first = self.row(cfg)
        second = self.row(cfg)
        self.assertTrue(first["fallback"].startswith("C after G: "))
        self.assertTrue(second["status"].startswith("Failed: stop"),
                        second["status"])
        self.assertIn("cap of 1", second["fallback"])
        self.assertEqual(self.asked, ["G", "C", "G"])
        self.assertEqual(cfg["fallbacks_used"], 1)
        zero = self.cfg(cap=0)
        self.row(zero)
        self.assertEqual(zero["fallbacks_used"], 0)

    def test_a_failed_record_check_sends_the_image_to_the_fallback(self):
        calls = []
        real = M.describe_one

        def fake(entry, endpoint, *a, **k):
            calls.append((endpoint["name"], k.get("fallback", "")))
            failed = endpoint["name"] == "G"
            return ("text " + endpoint["name"], {"ALT TEXT": "x"},
                    ["record check failed: stop"] if failed else [], 0, "",
                    {"in": 1, "out": 1, "model": endpoint["model"]},
                    {"url": "", "status": "failed: stop" if failed
                     else "agrees"})
        M.describe_one = fake
        self.addCleanup(setattr, M, "describe_one", real)
        out = M.describe_with_fallback(self.entry, self.cfg(), self.gem,
                                       {"name": "P", "prompt": "p"})
        self.assertEqual([c[0] for c in calls], ["G", "C"])
        self.assertTrue(calls[1][1].startswith("after G: record check "
                                               "failed: stop"), calls[1][1])
        self.assertEqual(out[0], "text C")
        self.assertEqual(out[7]["by"], "C")

    def test_a_failed_fallback_keeps_the_first_reading(self):
        real = M.describe_one

        def fake(entry, endpoint, *a, **k):
            if endpoint["name"] == "C":
                raise M.AIError("second stop")
            return ("text G", {"ALT TEXT": "x"}, [], 0, "",
                    {"in": 1, "out": 1, "model": "g-model"},
                    {"url": "", "status": "failed: stop"})
        M.describe_one = fake
        self.addCleanup(setattr, M, "describe_one", real)
        out = M.describe_with_fallback(self.entry, self.cfg(), self.gem,
                                       {"name": "P", "prompt": "p"})
        self.assertEqual(out[0], "text G")
        self.assertIn("fallback C failed too: second stop", out[2])
        self.assertEqual(out[5]["model"], "g-model")
        self.assertEqual(out[7]["by"], "")

    def test_fallback_reason(self):
        self.assertEqual(M.fallback_reason(M.AIError("x stop")), "x stop")
        self.assertEqual(M.fallback_reason(None, {"status": "failed: y"}),
                         "record check failed: y")
        for status in ("agrees", "no help", "conflict", "", "no record",
                       "not run (no doubts listed)"):
            self.assertEqual(M.fallback_reason(None, {"status": status}), "")
        self.assertEqual(M.fallback_reason(M.FileError("z")), "")

    def test_parse_fallbacks(self):
        self.assertEqual(M.parse_fallbacks(None), (50, ""))
        self.assertEqual(M.parse_fallbacks("0"), (0, ""))
        self.assertEqual(M.parse_fallbacks("1000"), (1000, ""))
        for bad in ("", "-1", "1001", "two"):
            cap, err = M.parse_fallbacks(bad)
            self.assertIsNone(cap)
            self.assertIn("Fallbacks per run", err)

    def test_the_summary_and_the_served_note(self):
        rows = [{"status": "Described", "served": "g-model", "fallback": ""},
                {"status": "Described (x)", "served": "c-model",
                 "fallback": "C after G: stop"},
                {"status": "Failed: a; fallback C failed too: b",
                 "served": "", "fallback": "asked C after G: a; C failed "
                                           "too: b"}]
        note = M.run_served_note(rows, self.gem, self.cla)
        self.assertTrue(note.startswith("Answered by g-model."), note)
        self.assertIn("Fallback (1 image(s)): Answered by c-model.", note)
        cfg = self.cfg()
        cfg["fallbacks_used"] = 2
        line = M.fallback_summary(cfg, rows)
        self.assertIn("C (anthropic) · model c-model · up to 50 per run", line)
        self.assertIn("answered for 1 image(s); asked 2 time(s)", line)
        self.assertEqual(M.fallback_summary(self.cfg(fallback=False), rows),
                         "None")
        self.assertEqual(M.REPORT_HEADERS[-2:], ["Fallback",
                                                  "Translation Chars"])
        self.assertEqual(len(M.REPORT_HEADERS), len(M.REPORT_WIDTHS))
        row = dict.fromkeys(("order", "file", "folder", "ctx", "article",
                             "title", "pixels", "size", "alt", "alt_chars",
                             "over", "sections", "uncertain", "sidecar",
                             "status", "retries", "time", "admin_url",
                             "in_tok", "out_tok", "think_tok", "cache_tok",
                             "tchars", "flags"), "")
        row["fallback"] = "C after G: stop"
        values = M._row_values(row)
        self.assertEqual(len(values), len(M.REPORT_HEADERS))
        self.assertEqual(values[-2], "C after G: stop")


class FallbackStart1150(unittest.TestCase):
    """1.15.0: Start and Preview refuse the same fallback settings."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.img = os.path.join(self.tmp, "a.jpg")
        Path(self.img).write_bytes(b"x")
        self.model = [M._entry(self.img, "a.jpg", {})]
        self.ai = {"endpoints": [dict(ep("gemini"), name="G"),
                                 dict(ep("anthropic"), name="C"),
                                 dict(ep("anthropic"), name="K",
                                      api_key="")],
                   "default": "G", "fallback": "C"}
        self.prof = {"profiles": [{"name": "P", "description": "",
                                   "prompt": "x", "max_alt_chars": 125}],
                     "default": "P"}
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def start(self, **extra):
        req = {"paths": [self.img], "dest": "folder", "out_dir": self.tmp,
               "endpoint": "G", "profile": "P"}
        req.update(extra)
        return M.validate_start(req, self.model,
                                {"openpyxl": True, "pymupdf": True},
                                self.ai, self.prof)

    def test_choices(self):
        msg, cfg, _ep, _p = self.start(fallback="C", fallbacks="7")
        self.assertEqual(msg, "")
        self.assertEqual((cfg["fallback_ep"]["name"], cfg["fallbacks"],
                          cfg["fallbacks_used"]), ("C", 7, 0))
        for none in ("none", "", None):
            msg, cfg, _ep, _p = self.start(fallback=none)
            self.assertEqual((msg, cfg["fallback_ep"], cfg["fallbacks"]),
                             ("", None, 50))

    def test_refusals(self):
        for fallback, words in (("G", "must differ"), ("X", "not in the list"),
                                ("K", "has no API key")):
            msg, cfg, _ep, _p = self.start(fallback=fallback)
            self.assertIn(words, msg)
            self.assertIsNone(cfg)
        msg, cfg, _ep, _p = self.start(fallback="C", fallbacks="-3")
        self.assertIn("Fallbacks per run", msg)


class RegistryFallback1150(unittest.TestCase):
    """Shell 1.15.0: the default fallback survives the shell's normalize()
    and the describer's backfill, and is never the default itself."""

    def test_round_trip(self):
        cand = {"endpoints": [dict(ep("gemini"), name="G"),
                              dict(ep("anthropic"), name="C")],
                "default": "G", "fallback": "C"}
        self.assertEqual(SHELL.validate(cand), "")
        saved = SHELL.normalize(cand)
        self.assertEqual(saved["fallback"], "C")
        self.assertEqual(M.backfill_ai_config(saved)["fallback"], "C")

    def test_what_is_refused_or_dropped(self):
        eps = [dict(ep("gemini"), name="G"), dict(ep("anthropic"), name="C")]
        self.assertIn("must differ", SHELL.validate(
            {"endpoints": eps, "default": "G", "fallback": "G"}))
        self.assertIn("not in the list", SHELL.validate(
            {"endpoints": eps, "default": "G", "fallback": "Z"}))
        for bad in ("G", "Z"):
            for f in (SHELL.normalize, M.backfill_ai_config):
                self.assertEqual(f({"endpoints": eps, "default": "G",
                                    "fallback": bad})["fallback"], "",
                                 (f.__name__, bad))
        self.assertEqual(SHELL.normalize({"endpoints": eps})["fallback"], "")

    def test_the_settings_page_sets_it(self):
        ui = (Path(SHELL.__file__).parent / "ui.py").read_text(
            encoding="utf-8")
        self.assertIn('id="aiMFallback"', ui)
        self.assertIn('pill ok">fallback</span>', ui)
        self.assertEqual(ui.count("fallback: AI_CFG.fallback"), 2)

    def test_the_form_keeps_both_controls(self):
        self.assertIn("fallback", M.FORM_FIELDS)
        self.assertIn("fallbacks", M.FORM_FIELDS)
        self.assertIn('<label for="fallback">Fallback endpoint</label>',
                      M.PAGE)
        self.assertIn('<label for="fallbacks">Fallbacks per run</label>',
                      M.PAGE)
        self.assertIn("fallback:$('fallback').value", M.PAGE)


class HistoricalTexts1160(unittest.TestCase):
    """1.16.0: the factory profile Archival is now Historical Texts, v1.5;
    its version is said wherever the profile is named."""

    def test_the_factory_profiles(self):
        self.assertEqual([p["name"] for p in M.FACTORY_PROFILES],
                         ["Historical Texts", "Alt text only"])
        self.assertEqual(M.DEFAULT_PROFILE_CONFIG["default"],
                         "Historical Texts")
        self.assertEqual(M.validate_profiles(
            {"profiles": M.FACTORY_PROFILES,
             "default": "Historical Texts"}), "")
        self.assertIn('Formerly "Archival"',
                      M.FACTORY_PROFILES[0]["description"])

    def test_the_prompt_carries_the_reviewed_rules(self):
        p = M.HISTORICAL_TEXTS_PROMPT
        for phrase in ("in your own words throughout",
                       "keeps the spelling it has in the image",
                       "ink stamps, bookplates, labels, shelf marks",
                       "both pages are the subject",
                       "a logo or watermark added to the scan file",
                       "describe it briefly as what it looks like",
                       "Do not correct a misspelling",
                       "transcribe it as &",
                       "Object type: exactly one of",
                       "Historical language:",
                       "Possible identification:",
                       "Rules about people",
                       "--- ALT TEXT ---", "--- DESCRIPTION ---",
                       "--- TRANSCRIPTION ---", "--- NOTES ---"):
            self.assertIn(phrase, p)
        self.assertNotIn("Write in American English (gray", p)

    def test_the_version_is_the_factory_texts(self):
        ht = dict(M.FACTORY_PROFILES[0])
        self.assertEqual(M.prompt_version(ht), "1.6")
        self.assertEqual(M.profile_label(ht),
                         "Historical Texts (prompt v1.6)")
        edited = dict(ht, prompt=ht["prompt"] + " ")
        self.assertEqual((M.prompt_version(edited), M.profile_label(edited)),
                         ("1.6", "Historical Texts (prompt v1.6, edited)"))
        old = {"name": "Archival", "prompt": M.ARCHIVAL_PROMPT}
        self.assertEqual(M.profile_label(old), "Archival (prompt v1.3)")
        named = {"name": "Archival v1.3", "prompt": M.ARCHIVAL_PROMPT}
        self.assertEqual(M.profile_label(named), "Archival v1.3")
        other = {"name": "Historical Photographs v1.4", "prompt": "x"}
        self.assertEqual(M.profile_label(other),
                         "Historical Photographs v1.4")
        self.assertEqual(M.profile_label(M.FACTORY_PROFILES[1]),
                         "Alt text only")

    def test_the_sidecar_says_the_version(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        img = os.path.join(tmp, "page.jpg")
        Path(img).write_bytes(b"x")
        entry = M._entry(img, "page.jpg", {})
        real = (M.prepare_image, M.ai_generate_with_retry)
        self.addCleanup(lambda: (setattr(M, "prepare_image", real[0]),
                                 setattr(M, "ai_generate_with_retry",
                                         real[1])))
        M.prepare_image = lambda p, d, h: (b"img", "image/jpeg", "")
        M.ai_generate_with_retry = lambda *a, **k: (
            "--- ALT TEXT ---\nA title page.\n--- NOTES ---\n"
            "Uncertain: None.\n",
            {"in": 1, "out": 1, "think": 0, "cache_read": 0}, 0)
        text = M.describe_one(entry, ep("gemini"), dict(M.FACTORY_PROFILES[0]),
                              2000, 0, False, lambda s: None,
                              lambda *a, **k: None)[0]
        self.assertIn("Profile:       Historical Texts (prompt v1.6)\n", text)

    def _state_from_the_page(self, prompt):
        """GET /api/state from the real handler, with a remembered form
        naming Archival and a profile file whose Archival has `prompt`."""
        import threading
        import urllib.request as ur
        from http.server import ThreadingHTTPServer
        tmp = Path(tempfile.mkdtemp())
        real = (M.FORM_PATH, M.PROFILE_PATH, dict(M.STATE))
        M.PROFILE_PATH = tmp / "image_describer.json"
        M.PROFILE_PATH.write_text(json.dumps({
            "profiles": [{"name": "Archival", "description": "d",
                          "prompt": prompt, "max_alt_chars": 125}],
            "default": "Archival"}), encoding="utf-8")
        M.FORM_PATH = tmp / "form.json"
        M.FORM_PATH.write_text(json.dumps({
            "fields": {"profile": "Archival", "delay": "2"},
            "parents": []}), encoding="utf-8")
        for key in ("form_loaded", "form_followed", "form"):
            M.STATE.pop(key, None)
        session = M.load_session(Path("/nonexistent/session.json"))
        srv = ThreadingHTTPServer(("127.0.0.1", 0),
                                  M.make_handler(session,
                                                 M.build_page(session)))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = ur.build_opener(ur.ProxyHandler({}))
        try:
            req = ur.Request("http://127.0.0.1:{}/api/state".format(port),
                             headers={"Host": "127.0.0.1:{}".format(port)})
            with opener.open(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()
            M.FORM_PATH, M.PROFILE_PATH = real[0], real[1]
            M.STATE.clear()
            M.STATE.update(real[2])
            M._set_prompt_notice("")
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_saved_form_follows_archival(self):
        """Driven through the page's GET /api/state."""
        form = self._state_from_the_page(M.ARCHIVAL_PROMPT)["form"]
        self.assertEqual(form["fields"]["profile"], "Historical Texts")
        self.assertEqual(form["fields"]["delay"], "2")

    def test_a_saved_form_keeps_an_edited_archival(self):
        form = self._state_from_the_page(M.ARCHIVAL_PROMPT + "!")["form"]
        self.assertEqual(form["fields"]["profile"], "Archival")

    def test_the_run_names_the_version(self):
        """Driven through describe_worker: the start line and the Summary's
        Profile line carry the version, as the sidecar does."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        img = os.path.join(tmp, "a.jpg")
        Path(img).write_bytes(b"x")
        entry = {"path": img, "name": "a.jpg", "rel": "a.jpg", "ctx": "",
                 "article": "", "title": "", "size": 1, "admin_url": "",
                 "sidecar": ""}
        written, said = {}, []

        def capture(path, rows, pairs, rgb):
            written["pairs"] = dict(pairs)
        real = (M.prepare_image, M.write_report, M.log)
        self.addCleanup(lambda: setattr(M, "prepare_image", real[0]) or
                        setattr(M, "write_report", real[1]) or
                        setattr(M, "log", real[2]))
        M.prepare_image = lambda p, d, h: (b"img", "image/png", "")
        M.write_report = capture
        M.log = lambda m, *a: said.append(str(m))
        body = {"candidates": [{"content": {"parts": [{"text": REPLY}]},
                                "finishReason": "STOP"}]}
        cfg = {"entries": [entry], "dest": "beside", "concurrency": 1,
               "delay": 0, "out_dir": tmp, "run_stamp": "t",
               "source": "test", "max_dim": 2000, "retries": 0,
               "max_tokens": 8000, "skip": False, "endpoint": "G",
               "profile": "Historical Texts", "have_pymupdf": False}
        with StreamPatch(["data: " + json.dumps(body)]):
            M.describe_worker({"branding": {}}, cfg, ep("gemini"),
                              dict(M.FACTORY_PROFILES[0]))
        self.assertTrue(any("profile 'Historical Texts (prompt v1.6)'" in m
                            for m in said), said)
        self.assertTrue(written["pairs"]["Profile"].startswith(
            "Historical Texts (prompt v1.6) (alt-text limit"))

    def test_the_record_check_forbids_outside_knowledge(self):
        p = M.RECORD_CHECK_PROMPT
        self.assertIn("not what you may know from elsewhere", p)
        self.assertIn("when a design, product, building, vehicle or style "
                      "first appeared", p)
        self.assertIn("Do not date the image from what it shows", p)


class RecordReplyMerge112(unittest.TestCase):
    FIRST = {"ALT TEXT": "Headstone for Ada Exampl[?].",
             "DESCRIPTION": "A stone.",
             "TRANSCRIPTION": "[Face]\nADA EXAMPL[?]\nReading: Ada Exampl[?].",
             "NOTES": "Object type: headstone\nUncertain: last letter"}

    def reply(self, reading="Reading: Ada Exampl.", verdict="settled",
              extra=""):
        return ("--- ALT TEXT ---\nHeadstone for Ada Example.\n"
                "--- DESCRIPTION ---\nA stone, identified in the record.\n"
                + ("--- READING ---\n" + reading + "\n" if reading else "")
                + extra +
                "--- NOTES ---\nObject type: headstone\nUncertain: None.\n"
                "--- AGREEMENT ---\nVerdict: " + verdict +
                "\nThe record settles the last letter.\n")

    def test_transcription_is_the_first_readings_whatever_the_reply(self):
        merged, verdict, said, notes = M.merge_record_reply(
            self.FIRST, self.reply(
                extra="--- TRANSCRIPTION ---\nADA EXAMPLE\n"))
        self.assertTrue(merged["TRANSCRIPTION"].startswith(
            "[Face]\nADA EXAMPL[?]\n"))
        self.assertEqual(verdict, "settled")
        self.assertEqual(said, "The record settles the last letter.")
        self.assertEqual(merged["ALT TEXT"], "Headstone for Ada Example.")
        self.assertTrue(any("ignored" in n for n in notes))
        # And with no READING section, so nothing else rebuilds the text.
        merged, _v, _s, _n = M.merge_record_reply(
            self.FIRST, self.reply(
                reading=None, extra="--- TRANSCRIPTION ---\nADA EXAMPLE\n"))
        self.assertEqual(merged["TRANSCRIPTION"],
                         self.FIRST["TRANSCRIPTION"])

    def test_reading_may_only_lose_marks(self):
        merged, _v, _s, notes = M.merge_record_reply(self.FIRST, self.reply())
        self.assertTrue(merged["TRANSCRIPTION"].endswith(
            "Reading: Ada Exampl."))
        self.assertEqual(notes, [])
        merged, _v, _s, notes = M.merge_record_reply(
            self.FIRST, self.reply(reading="Reading: Ada Example."))
        self.assertTrue(merged["TRANSCRIPTION"].endswith(
            "Reading: Ada Exampl[?]."))
        self.assertTrue(any("Reading" in n for n in notes))

    def test_verdicts(self):
        _m, v, _s, _n = M.merge_record_reply(self.FIRST,
                                             self.reply(verdict="No_help."))
        self.assertEqual(v, "no help")
        # 1.12.1: the verdict is fixed to whether the draft listed a doubt.
        _m, v, _s, _n = M.merge_record_reply(self.FIRST,
                                             self.reply(verdict="agrees"))
        self.assertEqual(v, "no help")
        clean = dict(self.FIRST, NOTES="Object type: headstone\n"
                                       "Uncertain: None.")
        for said, want in (("settled", "agrees"), ("partly", "agrees"),
                           ("no help", "agrees"), ("agrees", "agrees"),
                           ("conflict", "conflict")):
            _m, v, _s, _n = M.merge_record_reply(clean,
                                                 self.reply(verdict=said))
            self.assertEqual(v, want, said)
        for bad in ("maybe", ""):
            with self.assertRaises(M.FileError):
                M.merge_record_reply(self.FIRST, self.reply(verdict=bad))
        with self.assertRaises(M.FileError):
            M.merge_record_reply(self.FIRST, "--- AGREEMENT ---\n"
                                             "Verdict: settled\n")


class RecordRules1121(unittest.TestCase):
    """1.12.1, from the first live test: a creator promoted to
    photographer, and record titles quoted in the description."""
    REC = {"url": "", "fields": [
        ("Record title", "Example House, Example Road"),
        ("Creator (record)", "Pat Example")], "state": ""}

    def test_the_prompt_carries_both_rules(self):
        p = M.RECORD_CHECK_PROMPT
        self.assertIn("only in the role the record gives them", p)
        self.assertIn("Do not quote or repeat the record's title", p)
        self.assertIn("agrees", p)

    def test_quoting_the_record_is_reported(self):
        sec = {"ALT TEXT": "A house.",
               "DESCRIPTION": 'Identified in the record as "Example House, '
                              'Example Road".'}
        self.assertEqual(M.quoted_record_wording(sec, self.REC),
                         ["example house example road"])

    def test_quoting_the_image_is_not(self):
        sec = {"ALT TEXT": 'A house, captioned "Example House, Example '
                           'Road".',
               "TRANSCRIPTION": "[Caption below photograph]\n"
                                "Example House - Example Road"}
        self.assertEqual(M.quoted_record_wording(sec, self.REC), [])
        self.assertEqual(M.quoted_record_wording(
            {"DESCRIPTION": '"a phrase of our own"'}, self.REC), [])
        self.assertEqual(M.quoted_record_wording(sec, None), [])

    def test_the_merge_reports_it(self):
        first = {"ALT TEXT": "A house.", "NOTES": "Uncertain: None."}
        raw = ('--- ALT TEXT ---\nA house.\n--- DESCRIPTION ---\nThe '
               'record calls it "Example House, Example Road".\n'
               '--- AGREEMENT ---\nVerdict: agrees\nIt agrees.\n')
        _m, v, _s, notes = M.merge_record_reply(first, raw, self.REC)
        self.assertEqual(v, "agrees")
        self.assertTrue(any("quotes the record" in n for n in notes))


class RecordPlaces1122(unittest.TestCase):
    """1.12.2: a check against known answers found the record's place
    added to most alt texts, where the collection already gives it."""
    REC = {"url": "", "fields": [
        ("Record title", "Ada Example"),
        ("Cemetery", "Example Chapel Cemetery"),
        ("Location", "Sampletown, Georgia")], "state": ""}

    def test_the_prompt_keeps_places_out_of_the_alt_text(self):
        p = M.RECORD_CHECK_PROMPT
        self.assertIn("Do not add a place from the record", p)
        self.assertNotIn("supplies a name, place or date", p)

    def test_a_place_added_to_the_alt_text_is_reported(self):
        first = {"ALT TEXT": "Headstone for Ada Example."}
        merged = {"ALT TEXT": "Headstone for Ada Example, Sampletown, "
                              "Georgia."}
        self.assertEqual(M.record_place_in_alt(first, merged, self.REC),
                         ["sampletown", "georgia"])

    def test_a_place_already_there_or_on_the_stone_is_not(self):
        rec = self.REC
        same = {"ALT TEXT": "Headstone for Ada Example, Sampletown."}
        self.assertEqual(M.record_place_in_alt(same, dict(same), rec), [])
        cut = {"ALT TEXT": "Marker from Example Chapel Cemetery.",
               "TRANSCRIPTION": "[Face]\nEXAMPLE CHAPEL CEMETERY"}
        self.assertEqual(M.record_place_in_alt({"ALT TEXT": "Marker."},
                                               cut, rec), [])
        self.assertEqual(M.record_place_in_alt({}, same, None), [])
        desc = {"ALT TEXT": "Headstone.", "DESCRIPTION": "In Sampletown."}
        self.assertEqual(M.record_place_in_alt({"ALT TEXT": "Headstone."},
                                               desc, rec), [])

    def test_a_name_or_date_from_the_record_is_not_a_place(self):
        rec = {"url": "", "fields": [
            ("Record title", "Ada Example"),
            ("Death date (record)", "June 16, 1994"),
            ("Location", "Sampletown, Georgia")], "state": ""}
        first = {"ALT TEXT": "Headstone for Ada Exampl[?]."}
        merged = {"ALT TEXT": "Headstone for Ada Example, died June 16, "
                              "1994."}
        self.assertEqual(M.record_place_in_alt(first, merged, rec), [])

    def test_the_merge_reports_it(self):
        first = {"ALT TEXT": "Headstone for Ada Example.",
                 "NOTES": "Uncertain: None."}
        raw = ("--- ALT TEXT ---\nHeadstone for Ada Example, Sampletown, "
               "Georgia.\n--- AGREEMENT ---\nVerdict: agrees\nIt agrees.\n")
        _m, _v, _s, notes = M.merge_record_reply(first, raw, self.REC)
        self.assertTrue(any("adds a place from the record" in n
                            for n in notes))


class MarkedDoubts1123(unittest.TestCase):
    """1.12.3: a reply said "None remaining" while the transcription it
    kept still marked text hidden and a digit unsure."""
    FIRST = {"ALT TEXT": "Headstone for Ada.",
             "TRANSCRIPTION": "[Face]\n[illegible]EY\nADA 193[?]\n"
                              "Reading: [illegible]ey. Ada 193[?].",
             "NOTES": "Object type: headstone\nUncertain: text hidden by "
                      "flowers; last digit of the year"}

    def reply(self, unc, reading=None):
        return ("--- ALT TEXT ---\nHeadstone for Ada Example.\n"
                + ("--- READING ---\n" + reading + "\n" if reading else "")
                + "--- NOTES ---\nObject type: headstone\nUncertain: "
                + unc + "\n--- AGREEMENT ---\nVerdict: partly\nSome.\n")

    def test_none_remaining_counts_as_a_claim_of_no_doubt(self):
        for unc in ("None.", "None remaining. The record settles it.",
                    "none"):
            self.assertTrue(M.claims_no_doubt({"NOTES": "Uncertain: " + unc}),
                            unc)
        self.assertFalse(M.claims_no_doubt(
            {"NOTES": "Uncertain: Nonetheless the year is worn"}))
        self.assertFalse(M.claims_no_doubt({"NOTES": "Object type: x"}))

    def test_the_first_uncertain_line_is_kept_while_text_is_marked(self):
        merged, _v, _s, notes = M.merge_record_reply(
            self.FIRST, self.reply("None remaining. The record settles it."))
        self.assertIn("Uncertain: text hidden by flowers; last digit of the "
                      "year", merged["NOTES"])
        self.assertNotIn("None remaining", merged["NOTES"])
        self.assertIn("Object type: headstone", merged["NOTES"])
        self.assertTrue(any("first Uncertain line was kept" in n
                            for n in notes))

    def test_a_mark_settled_in_the_reading_is_not_a_remaining_doubt(self):
        # The adopted sidecar format: the zone line keeps its [?] as cut,
        # the Reading drops it once the record settles it, and the
        # Uncertain line says none remain.
        first = {"ALT TEXT": "Headstone for Ada Exampl[?].",
                 "TRANSCRIPTION": "[Face]\nADA EXAMPL[?]\n"
                                  "Reading: Ada Exampl[?].",
                 "NOTES": "Object type: headstone\nUncertain: last letter"}
        merged, _v, _s, notes = M.merge_record_reply(
            first, self.reply("None remaining. The record settles it.",
                              reading="Reading: Ada Exampl."))
        self.assertIn("Uncertain: None remaining.", merged["NOTES"])
        self.assertTrue(merged["TRANSCRIPTION"].startswith(
            "[Face]\nADA EXAMPL[?]"))
        self.assertFalse(any("Uncertain" in n for n in notes))

    def test_a_clean_transcription_keeps_the_replys_line(self):
        first = dict(self.FIRST, TRANSCRIPTION="[Face]\nADA 1935\n"
                                               "Reading: Ada 1935.")
        merged, _v, _s, notes = M.merge_record_reply(
            first, self.reply("None remaining."))
        self.assertIn("Uncertain: None remaining.", merged["NOTES"])
        self.assertFalse(any("Uncertain" in n for n in notes))

    def test_a_reply_that_keeps_a_doubt_is_left_alone(self):
        merged, _v, _s, notes = M.merge_record_reply(
            self.FIRST, self.reply("text hidden by flowers"))
        self.assertIn("Uncertain: text hidden by flowers", merged["NOTES"])
        self.assertFalse(any("Uncertain" in n for n in notes))

    def test_nothing_to_restore_is_still_reported(self):
        first = dict(self.FIRST, NOTES="Object type: headstone\n"
                                       "Uncertain: None.")
        merged, _v, _s, notes = M.merge_record_reply(first,
                                                     self.reply("None."))
        self.assertTrue(any("still marks text" in n for n in notes))

    def test_the_guard_runs_in_describe_one(self):
        first = ("--- ALT TEXT ---\nHeadstone for Ada.\n--- TRANSCRIPTION "
                 "---\n[Face]\nADA 193[?]\n--- NOTES ---\nObject type: "
                 "headstone\nUncertain: last digit of the year\n")
        calls = []

        def fake(ep, prompt, data, mime, *a, **k):
            calls.append(prompt)
            u = {"in": 1, "out": 1, "think": 0, "cache_read": 0}
            return (first if len(calls) == 1 else
                    self.reply("None remaining.")), u, 0
        rec = {("g", "1"): {"url": "", "fields": [("Record title", "Ada")],
                            "state": ""}}
        with mock.patch.object(M, "prepare_image",
                               lambda *a: (b"x", "image/jpeg", "")), \
                mock.patch.object(M, "ai_generate_with_retry", fake):
            (_t, sec, warnings, _r, _n, _u, _c) = M.describe_one(
                {"path": "/x/g_article_1.jpg", "name": "g_article_1.jpg",
                 "ctx": "g", "article": "1"}, REC_EP,
                {"name": "P", "prompt": "D", "max_alt_chars": 125}, 2000, 0,
                False, lambda s: None, lambda m: None, records=rec,
                record_check="all", notice="N.")
        self.assertIn("Uncertain: last digit of the year", sec["NOTES"])
        self.assertTrue(any("first Uncertain line was kept" in w
                            for w in warnings))


class RecordCheckInDescribeOne112(unittest.TestCase):
    """describe_one() is what a run AND Preview call, so the record pass is
    driven here, with the image preparation and the endpoint faked."""
    PROFILE = {"name": "Example", "prompt": "Describe.", "max_alt_chars": 125}
    ENTRY = {"path": "/nowhere/sample-gallery_article_1046.jpg",
             "name": "sample-gallery_article_1046.jpg",
             "ctx": "sample-gallery", "article": "1046"}
    RECORDS = {("sample-gallery", "1046"): {
        "url": "https://repository.example.edu/sample-gallery/7",
        "fields": [("Record title", "Planting peas"),
                   ("Creator", "Pat Example")], "state": "published"}}

    def run_one(self, first_uncertain="None.", mode="doubts", records=None,
                fail_second=False, check_reply=None):
        prompts = []

        def fake(ep, prompt, data, mime, *a, **k):
            prompts.append(prompt)
            u = {"in": 10, "out": 5, "think": 0, "cache_read": 0,
                 "model": "example-model-1"}
            if len(prompts) == 1:
                return ("--- ALT TEXT ---\nTwo people plant a field.\n"
                        "--- NOTES ---\nObject type: photograph\n"
                        "Uncertain: " + first_uncertain + "\n"), u, 0
            if fail_second:
                e = M.AIError("HTTP 500 from the endpoint")
                e.usage = u
                raise e
            return (check_reply or
                    "--- ALT TEXT ---\nPat Example plants peas.\n"
                    "--- NOTES ---\nObject type: photograph\n"
                    "Uncertain: None.\n--- AGREEMENT ---\nVerdict: partly\n"
                    "Names from the record.\n"), u, 0
        with mock.patch.object(M, "prepare_image",
                               lambda *a: (b"img", "image/jpeg", "")), \
                mock.patch.object(M, "ai_generate_with_retry", fake):
            out = M.describe_one(
                self.ENTRY, REC_EP, self.PROFILE, 2000, 0, False,
                lambda s: None, lambda m: None,
                records=self.RECORDS if records is None else records,
                record_check=mode, notice="N.")
        return out, prompts

    def test_doubts_mode_skips_a_clean_first_reading(self):
        (text, _s, _w, _r, _n, usage, check), prompts = self.run_one()
        self.assertEqual(len(prompts), 1)
        self.assertEqual(check["status"], "not run (no doubts listed)")
        self.assertIn("Record URL:    https://repository.example.edu/", text)
        self.assertNotIn("--- RECORD ---", text)

    def test_doubts_mode_checks_a_listed_doubt(self):
        (text, sec, _w, _r, _n, usage, check), prompts = self.run_one(
            first_uncertain="second word of the caption")
        self.assertEqual(len(prompts), 2)
        self.assertEqual(check["status"], "partly")
        self.assertIn("(partly)", text)
        self.assertIn("Record title:         Planting peas", text)
        self.assertEqual(sec["ALT TEXT"], "Pat Example plants peas.")
        self.assertEqual(usage["in"], 20)
        self.assertIn("[RECORD]\nRecord URL: https://repository.example.edu/",
                      prompts[1])
        self.assertIn("Two people plant a field.", prompts[1])
        self.assertIn("UNDER 125 CHARACTERS", prompts[1])

    def test_all_mode_checks_every_image_with_a_record(self):
        (_t, _s, _w, _r, _n, _u, check), prompts = self.run_one(mode="all")
        self.assertEqual(len(prompts), 2)
        # The first reading listed no doubt, so "partly" cannot be true
        # of it: 1.12.1 records the reply's verdict as agrees.
        self.assertEqual(check["verdict"], "agrees")

    def test_a_quoted_record_title_is_reported_on_the_row(self):
        reply = ("--- ALT TEXT ---\nTwo people plant a field.\n"
                 "--- DESCRIPTION ---\nThe record calls it \"Planting "
                 "peas\".\n--- AGREEMENT ---\nVerdict: agrees\nIt agrees.\n")
        (_t, _s, warnings, _r, _n, _u, check), _p = self.run_one(
            mode="all", check_reply=reply)
        self.assertEqual(check["verdict"], "agrees")
        self.assertTrue(any("quotes the record" in w for w in warnings))

    def test_no_record_and_no_workbook(self):
        (text, _s, _w, _r, _n, _u, check), prompts = self.run_one(
            mode="all", records={("other", "1"): self.RECORDS[
                ("sample-gallery", "1046")]})
        self.assertEqual((len(prompts), check["status"]), (1, "no record"))
        self.assertNotIn("Record URL:", text)
        (text, _s, _w, _r, _n, _u, check), prompts = self.run_one(
            mode="all", records={})
        self.assertEqual((len(prompts), check["status"]), (1, ""))

    def test_a_failed_check_keeps_the_first_reading(self):
        (text, sec, warnings, _r, _n, usage, check), prompts = self.run_one(
            mode="all", fail_second=True)
        self.assertEqual(len(prompts), 2)
        self.assertTrue(check["status"].startswith("failed:"))
        self.assertEqual(sec["ALT TEXT"], "Two people plant a field.")
        self.assertNotIn("--- RECORD ---", text)
        self.assertIn("Record URL:", text)
        self.assertTrue(any("record check failed" in w for w in warnings))
        self.assertEqual(usage["in"], 20)    # the failed request was billed
        (_t, sec, warnings, _r, _n, _u, check), _p = self.run_one(
            mode="all", check_reply="no sections at all")
        self.assertTrue(check["status"].startswith("failed:"))
        self.assertEqual(sec["ALT TEXT"], "Two people plant a field.")


class RecordWiring112(unittest.TestCase):
    """Count the group: every describe_one() call and every validate_start()
    call in the module, found by ast, passes what 1.12.0 added."""
    def calls(self, name):
        import ast
        tree = ast.parse(Path(M.__file__).read_text(encoding="utf-8"))
        return [n for n in ast.walk(tree) if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name) and n.func.id == name]

    def test_every_describe_one_call_passes_the_record_settings(self):
        found = self.calls("describe_one")
        self.assertGreaterEqual(len(found), 1)    # describe_with_fallback()
        # 1.15.0: the run and Preview reach it through describe_with_fallback
        self.assertGreaterEqual(len(self.calls("describe_with_fallback")), 2)
        for c in found:
            self.assertEqual({k.arg for k in c.keywords} &
                             {"records", "record_check", "notice"},
                             {"records", "record_check", "notice"},
                             "line {}".format(c.lineno))

    def test_every_validate_start_call_passes_the_session(self):
        found = self.calls("validate_start")
        self.assertGreaterEqual(len(found), 2)    # Start and Preview
        for c in found:
            self.assertIn("session", {k.arg for k in c.keywords},
                          "line {}".format(c.lineno))

    def test_report_columns_appended_and_linked(self):
        # 1.15.0 appended Fallback after them, 1.18.1 Translation Chars.
        self.assertEqual(M.REPORT_HEADERS[-4:-2], ["Record URL",
                                                   "Record Check"])
        self.assertIn(M.REPORT_HEADERS.index("Record URL") + 1,
                      M.REPORT_LINK_COLS)
        self.assertEqual(M.REPORT_HEADERS[17], "Admin Record URL")

    def test_a_failed_row_still_names_its_record(self):
        cfg = {"dest": "folder", "out_dir": tempfile.mkdtemp(),
               "run_stamp": "x", "skip": False, "max_dim": 2000,
               "retries": 0, "have_pymupdf": False,
               "records": RecordCheckInDescribeOne112.RECORDS,
               "record_check": "all", "notice": "N."}
        entry = dict(RecordCheckInDescribeOne112.ENTRY, rel="a.jpg", size=0,
                     sidecar=False, record=False, reported=False,
                     visibility="", access="", title="", admin_url="")

        def boom(*a):
            raise M.FileError("cannot read the image")
        with mock.patch.object(M, "prepare_image", boom):
            row = M.process_one(entry, 1, cfg, REC_EP,
                                RecordCheckInDescribeOne112.PROFILE)
        self.assertTrue(row["status"].startswith("Failed"))
        self.assertEqual(row["record_url"],
                         "https://repository.example.edu/sample-gallery/7")


class PastedPathsJoinRecords112(unittest.TestCase):
    """A folder scan and pasted paths are a pair: both infer the context
    and article an image's record is joined by."""
    def test_both_sources_infer_context_and_article(self):
        tmp = tempfile.mkdtemp(prefix="dcid-paths-")
        try:
            d = os.path.join(tmp, "sample-gallery")
            os.makedirs(d)
            img = os.path.join(d, "sample-gallery_article_1046.jpg")
            open(img, "wb").close()
            pasted, bad = M.scan_paths(img + "\n")
            self.assertEqual(bad, [])
            folder = M.scan_folder(tmp, True)
            folder = folder[0] if isinstance(folder, tuple) else folder
            for e in (pasted[0], folder[0]):
                self.assertEqual((e["ctx"], e["article"]),
                                 ("sample-gallery", "1046"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ValidateStartRecords112(unittest.TestCase):
    def base(self, **kw):
        img = os.path.join(self.tmp, "a.jpg")
        open(img, "wb").close()
        entry = {"path": img, "name": "a.jpg"}
        req = {"paths": [img], "endpoint": "e", "profile": "p",
               "out_dir": self.tmp}
        req.update(kw)
        ai = {"endpoints": [{"name": "e", "kind": "gemini", "model": "m",
                             "api_key": "k"}]}
        prof = {"profiles": [{"name": "p", "prompt": "x" * 50,
                              "max_alt_chars": 125}], "default": "p"}
        return M.validate_start(req, [entry], {"openpyxl": True,
                                               "pymupdf": True}, ai, prof,
                                session={"branding": {"ai_notice": "Ours."}})

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dcid-vs-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_defaults_and_notice(self):
        msg, cfg, _e, _p = self.base()
        self.assertEqual(msg, "")
        self.assertEqual((cfg["records"], cfg["record_check"],
                          cfg["notice"]), (None, "doubts", "Ours."))

    def test_refusals(self):
        self.assertEqual(self.base(record_check="sometimes")[0],
                         "Bad request.")
        self.assertIn("no .xlsx file",
                      self.base(record_book=os.path.join(
                          self.tmp, "none.xlsx"))[0])
        bad = os.path.join(self.tmp, "cols.xlsx")
        _workbook(bad, ["title"], [["t"]])
        self.assertIn("manuscript_id", self.base(record_book=bad)[0])

    def test_a_good_workbook_is_loaded(self):
        good = os.path.join(self.tmp, "inv.xlsx")
        _workbook(good, REC_HEADER, [_rec_row(1046)])
        msg, cfg, _e, _p = self.base(record_book=good, record_check="all")
        self.assertEqual(msg, "")
        self.assertIn(("sample-gallery", "1046"), cfg["records"])


def _write_tiff(path, w, h, dpi):
    """A baseline uncompressed RGB TIFF with its resolution tags, written
    by hand: PyMuPDF reads TIFF but does not write it."""
    import struct
    raw = bytes([90, 120, 200]) * (w * h)
    entries = [(256, 4, 1, w), (257, 4, 1, h), (258, 3, 3, None),
               (259, 3, 1, 1), (262, 3, 1, 2), (273, 4, 1, None),
               (277, 3, 1, 3), (278, 4, 1, h), (279, 4, 1, len(raw)),
               (282, 5, 1, None), (283, 5, 1, None), (296, 3, 1, 2)]
    after = 8 + 2 + len(entries) * 12 + 4
    bps, xres = after, after + 6
    yres, strip = xres + 8, xres + 16
    out = bytearray(b"II*\x00" + struct.pack("<I", 8)
                    + struct.pack("<H", len(entries)))
    for tag, typ, cnt, val in entries:
        val = {258: bps, 273: strip, 282: xres, 283: yres}.get(tag, val)
        if typ == 3 and cnt == 1:
            out += struct.pack("<HHIHH", tag, typ, cnt, val, 0)
        else:
            out += struct.pack("<HHII", tag, typ, cnt, val)
    out += struct.pack("<I", 0) + struct.pack("<HHH", 8, 8, 8)
    out += struct.pack("<II", dpi, 1) + struct.pack("<II", dpi, 1) + raw
    Path(path).write_bytes(bytes(out))


try:
    import fitz as _FITZ                # noqa: E402
except ImportError:
    _FITZ = None


@unittest.skipIf(_FITZ is None, "PyMuPDF is not installed")
class ImagePixels1143(unittest.TestCase):
    """1.14.3: PyMuPDF's page for an image file is in points (pixels x 72 /
    dpi); the describer measures and sends in pixels. Each fixture is a
    real high-resolution file, so the old code sends it far smaller."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="dcid-px-")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def raster(self, name, w, h, dpi, fmt):
        pix = _FITZ.Pixmap(_FITZ.csRGB, _FITZ.IRect(0, 0, w, h), False)
        pix.clear_with(200)
        pix.set_dpi(dpi, dpi)
        path = os.path.join(self.dir, name)
        Path(path).write_bytes(pix.tobytes(fmt))
        return path

    def sent_size(self, data):
        pix = _FITZ.Pixmap(data)
        return pix.width, pix.height

    def near(self, got, want):
        self.assertTrue(all(abs(g - w) <= 1 for g, w in zip(got, want)),
                        (got, want))

    def test_dimensions_are_pixels_not_points(self):
        path = self.raster("a.jpg", 2400, 1600, 300, "jpeg")
        doc = _FITZ.open(path)
        self.assertLess(doc[0].rect.width, 600)   # the fixture is high-dpi
        doc.close()
        self.assertEqual(M.image_dimensions(path), (2400, 1600))

    def test_a_high_dpi_tiff_is_sent_at_its_pixels(self):
        path = os.path.join(self.dir, "scan.tif")
        _write_tiff(path, 600, 900, 400)
        data, mime, note = M.prepare_image(path, 2000, True)
        self.near(self.sent_size(data), (600, 900))
        self.assertEqual(mime, "image/jpeg")
        self.assertTrue(note.startswith("converted from TIF, sent at"), note)
        self.assertIn("600×900 px", note)
        self.assertNotIn("the image is", note)

    def test_a_tiff_over_the_limit_is_scaled_by_its_pixels(self):
        path = os.path.join(self.dir, "wide.tif")
        _write_tiff(path, 1200, 800, 400)
        data, _mime, note = M.prepare_image(path, 600, True)
        self.near(self.sent_size(data), (600, 400))
        self.assertIn("(the image is 1200×800 px)", note)

    def test_a_jpeg_over_the_limit_is_downscaled_though_its_points_are_not(self):
        path = self.raster("big.jpg", 2400, 1600, 300, "jpeg")
        self.assertLess(os.path.getsize(path), M.MAX_SEND_BYTES)
        data, _mime, note = M.prepare_image(path, 2000, True)
        self.near(self.sent_size(data), (2000, 1333))
        self.assertEqual(note, "downscaled from 2400×1600 to {}×{} px".format(
            *self.sent_size(data)))

    def test_a_file_too_large_to_send_keeps_its_pixels(self):
        # Noise: the PNG is large and its JPEG re-encoding smaller, so a
        # send limit just under the PNG forces a re-encode that then fits.
        pix = _FITZ.Pixmap(_FITZ.csRGB, 900, 600,
                           bytes(os.urandom(900 * 600 * 3)), False)
        pix.set_dpi(300, 300)
        path = os.path.join(self.dir, "heavy.png")
        Path(path).write_bytes(pix.tobytes("png"))
        real = M.MAX_SEND_BYTES
        M.MAX_SEND_BYTES = os.path.getsize(path) - 1
        try:
            data, _mime, note = M.prepare_image(path, 2000, True)
        finally:
            M.MAX_SEND_BYTES = real
        self.near(self.sent_size(data), (900, 600))
        self.assertTrue(note.startswith("re-encoded at 900×600 px"), note)

    def test_a_small_image_is_sent_as_it_is(self):
        path = self.raster("small.jpg", 1024, 698, 300, "jpeg")
        raw = Path(path).read_bytes()
        data, _mime, note = M.prepare_image(path, 2000, True)
        self.assertEqual((data, note), (raw, ""))


PROFILE_VERSION_HARNESS = r"""
const els = {};
function mk(id){ return {id:id, value:'', checked:false, textContent:'',
  style:{display:''}, hidden:false, listeners:{}, children:[],
  addEventListener(t,f){ this.listeners[t]=f; }, focus(){}, select(){},
  append(...c){ this.children.push(...c); }, className:'' }; }
function $(id){ return els[id] || (els[id] = mk(id)); }
const document = {activeElement:null, createElement(t){ return mk(t); }};
let saved = [];
async function api(path, body){
  saved.push(JSON.parse(JSON.stringify(body)));
  return {ok:true, config: body, edited: []}; }
function showOk(){} function showErr(){} function clearErr(){}
function closeModal(){} function confirm(){ return true; }
let profIndex=-1, lastFocus=null;
let profEdited=new Set(), profLoaded={version:'',prompt_sha:''};
const LONG = 'Describe the image. --- ALT TEXT --- then the alt text, briefly.';
const SHA = 'a'.repeat(64);
let profCfg = {profiles:[
  {name:'Photographs', description:'d', prompt:LONG, max_alt_chars:125,
   version:'1.4', prompt_sha:SHA},
  {name:'Plain', description:'d', prompt:LONG, max_alt_chars:125,
   version:'', prompt_sha:''}], 'default':'Photographs'};
__SECTION__
(async function(){
  const out = {};
  const last = () => saved[saved.length - 1];
  /* The prompt changed, the version kept: the old fingerprint goes back,
     so the module can tell the prompt was edited. */
  openProf(0);
  out.verShown = $('p_ver').value;
  $('p_prompt').value = LONG + ' EDITED';
  await $('p_save').listeners.click();
  out.keptVersion = last().profiles[0].version;
  out.keptSha = last().profiles[0].prompt_sha;
  /* A new version: no fingerprint, so the module stamps the prompt as
     saved now. */
  openProf(0);
  $('p_ver').value = ' 1.5 ';
  await $('p_save').listeners.click();
  out.newVersion = last().profiles[0].version;
  out.newSha = last().profiles[0].prompt_sha;
  /* The version cleared: no fingerprint either. */
  openProf(0);
  $('p_ver').value = '';
  await $('p_save').listeners.click();
  out.clearedSha = last().profiles[0].prompt_sha;
  /* A new profile with a version: stamped by the module. */
  profCfg.profiles[0].version = '1.4'; profCfg.profiles[0].prompt_sha = SHA;
  openProf(-1);
  $('p_name').value = 'Fresh'; $('p_prompt').value = LONG;
  $('p_ver').value = '2';
  await $('p_save').listeners.click();
  const fresh = last().profiles.find(p => p.name === 'Fresh');
  out.freshSha = fresh.prompt_sha; out.freshVersion = fresh.version;
  /* A copy keeps the version and the fingerprint it came with. */
  profCfg.profiles[0].version = '1.4'; profCfg.profiles[0].prompt_sha = SHA;
  openProf(0);
  $('p_dup').listeners.click();
  await $('p_save').listeners.click();
  const copy = last().profiles[last().profiles.length - 1];
  out.copyVersion = copy.version; out.copySha = copy.prompt_sha;
  /* An edited prompt is said in the dialog and in the table. */
  profCfg.profiles = profCfg.profiles.slice(0, 2);
  profCfg.profiles[0].version = '1.4'; profCfg.profiles[0].prompt_sha = SHA;
  profEdited = new Set(['Photographs']);
  openProf(0);
  out.noteShown = !$('p_vnote').hidden;
  out.note = $('p_vnote').textContent;
  openProf(1);
  out.noteHiddenForAnother = $('p_vnote').hidden;
  /* The stub keeps children across renders; the page's own
     textContent='' clears a real table. */
  $('profbody').children = [];
  renderProfiles();
  const rows = $('profbody').children;
  out.cells = rows.map(r => r.children[1].textContent);
  console.log(JSON.stringify(out));
})();
"""


class ProfileVersion1170(unittest.TestCase):
    """1.17.0: a stored prompt version, and the fingerprint of the prompt it
    was given to, so a label never claims a version the text no longer
    is."""

    def p(self, **kw):
        base = {"name": "Photographs", "description": "d",
                "prompt": "Describe it. --- ALT TEXT --- " + "x" * 40,
                "max_alt_chars": 125}
        base.update(kw)
        return base

    def test_the_label(self):
        p = self.p(version="1.4")
        p["prompt_sha"] = M.prompt_fingerprint(p["prompt"])
        self.assertEqual(M.profile_label(p), "Photographs (prompt v1.4)")
        self.assertFalse(M.prompt_edited(p))
        edited = dict(p, prompt=p["prompt"] + " ")
        self.assertTrue(M.prompt_edited(edited))
        self.assertEqual(M.profile_label(edited),
                         "Photographs (prompt v1.4, edited)")
        named = dict(p, name="Photographs v1.4")
        self.assertEqual(M.profile_label(named), "Photographs v1.4")
        self.assertEqual(M.profile_label(dict(named, prompt="changed")),
                         "Photographs v1.4 (prompt v1.4, edited)")
        self.assertEqual(M.profile_label(self.p(version="", prompt_sha="")),
                         "Photographs")
        # A profile saved before 1.17.0 (no version key) with a factory text
        # gets that text's version; with any other text, none.
        old = {"name": "Archival", "prompt": M.ARCHIVAL_PROMPT}
        self.assertEqual(M.profile_label(old), "Archival (prompt v1.3)")
        self.assertEqual(M.profile_label({"name": "Mine", "prompt": "p"}),
                         "Mine")

    def test_the_factory_profiles_carry_their_versions(self):
        ht, alt = M.FACTORY_PROFILES
        self.assertEqual((ht["version"], ht["prompt_sha"]),
                         ("1.6", M.prompt_fingerprint(ht["prompt"])))
        self.assertEqual((alt["version"], alt["prompt_sha"]), ("", ""))
        self.assertEqual(M.profile_label(ht),
                         "Historical Texts (prompt v1.6)")

    def test_backfill_stamps_and_keeps(self):
        given = self.p(version="1.4")
        kept = self.p(name="Kept", version="2", prompt_sha="b" * 64)
        none = self.p(name="None", version="", prompt_sha="c" * 64)
        old = {"name": "Old", "prompt": M.ARCHIVAL_PROMPT,
               "max_alt_chars": 125}
        cfg = M.backfill_profiles({"profiles": [given, kept, none, old],
                                   "default": "Kept"})
        by = {p["name"]: p for p in cfg["profiles"]}
        self.assertEqual(by["Photographs"]["prompt_sha"],
                         M.prompt_fingerprint(given["prompt"]))
        self.assertEqual(by["Kept"]["prompt_sha"], "b" * 64)
        self.assertEqual((by["None"]["version"], by["None"]["prompt_sha"]),
                         ("", ""))
        self.assertEqual((by["Old"]["version"], by["Old"]["prompt_sha"]),
                         ("1.3", M.prompt_fingerprint(M.ARCHIVAL_PROMPT)))
        self.assertEqual(M.profiles_edited(cfg), ["Kept"])

    def test_the_upgrade_gives_historical_texts_its_version(self):
        cfg = M.backfill_profiles({"profiles": [
            {"name": "Archival", "prompt": M.ARCHIVAL_PROMPT_V12,
             "max_alt_chars": 125}], "default": "Archival"}, migrate=True)
        ht = cfg["profiles"][0]
        self.assertEqual((ht["name"], ht["version"], ht["prompt_sha"]),
                         ("Historical Texts", "1.6",
                          M.prompt_fingerprint(M.HISTORICAL_TEXTS_PROMPT)))

    def test_validation(self):
        def check(**kw):
            return M.validate_profiles({"profiles": [self.p(**kw)],
                                        "default": ""})
        self.assertEqual(check(version="1.4"), "")
        self.assertEqual(check(version=""), "")
        self.assertEqual(check(version="5.1", prompt_sha="d" * 64), "")
        self.assertIn("numbers separated by dots", check(version="v1.4"))
        self.assertIn("numbers separated by dots", check(version="1.4 beta"))
        self.assertIn("fingerprint", check(version="1.4", prompt_sha="zz"))

    def test_the_sidecar_says_edited(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        img = os.path.join(tmp, "page.jpg")
        Path(img).write_bytes(b"x")
        entry = M._entry(img, "page.jpg", {})
        real = (M.prepare_image, M.ai_generate_with_retry)
        self.addCleanup(lambda: (setattr(M, "prepare_image", real[0]),
                                 setattr(M, "ai_generate_with_retry",
                                         real[1])))
        M.prepare_image = lambda p, d, h: (b"img", "image/jpeg", "")
        M.ai_generate_with_retry = lambda *a, **k: (
            "--- ALT TEXT ---\nA page.\n--- NOTES ---\nUncertain: None.\n",
            {"in": 1, "out": 1, "think": 0, "cache_read": 0}, 0)
        p = self.p(version="1.4", prompt_sha="e" * 64)
        text = M.describe_one(entry, ep("gemini"), p, 2000, 0, False,
                              lambda s: None, lambda *a, **k: None)[0]
        self.assertIn("Profile:       Photographs (prompt v1.4, edited)\n",
                      text)

    def _post(self, path, body=None):
        """POST (or GET when body is None) to the real handler."""
        import threading
        import urllib.request as ur
        from http.server import ThreadingHTTPServer
        session = M.load_session(Path("/nonexistent/session.json"))
        srv = ThreadingHTTPServer(("127.0.0.1", 0),
                                  M.make_handler(session,
                                                 M.build_page(session)))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = ur.build_opener(ur.ProxyHandler({}))
        try:
            headers = {"Host": "127.0.0.1:{}".format(port)}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body).encode("utf-8")
            req = ur.Request("http://127.0.0.1:{}{}".format(port, path),
                             data=data, headers=headers,
                             method="POST" if body is not None else "GET")
            try:
                with opener.open(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except ur.HTTPError as e:
                return json.loads(e.read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_saving_through_the_page_route(self):
        """Driven through POST and GET /api/profiles: a new version is
        stamped with the prompt as saved; the prompt changed under the same
        version is reported edited, and the sidecar label says so."""
        tmp = Path(tempfile.mkdtemp())
        real = M.PROFILE_PATH
        M.PROFILE_PATH = tmp / "image_describer.json"
        self.addCleanup(lambda: (setattr(M, "PROFILE_PATH", real),
                                 shutil.rmtree(tmp, True),
                                 M._set_prompt_notice("")))
        first = self._post("/api/profiles", {
            "profiles": [self.p(version="1.4", prompt_sha="")],
            "default": "Photographs"})
        prof = first["config"]["profiles"][0]
        self.assertEqual(prof["prompt_sha"],
                         M.prompt_fingerprint(prof["prompt"]))
        self.assertEqual(first["edited"], [])
        changed = dict(prof, prompt=prof["prompt"] + " More.")
        second = self._post("/api/profiles", {"profiles": [changed],
                                              "default": "Photographs"})
        self.assertEqual(second["edited"], ["Photographs"])
        got = self._post("/api/profiles")
        self.assertEqual(got["edited"], ["Photographs"])
        self.assertEqual(M.profile_label(got["config"]["profiles"][0]),
                         "Photographs (prompt v1.4, edited)")
        refused = self._post("/api/profiles", {
            "profiles": [self.p(version="one")], "default": ""})
        self.assertIn("numbers separated by dots", refused.get("error", ""))

    def test_the_page_keeps_or_clears_the_fingerprint(self):
        """Driven in node: the page's own profile code against a stub DOM."""
        import re
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not on PATH")
        html = M.build_page({"branding": {}}).decode("utf-8")
        self.assertIn('id="p_ver"', html)
        script = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S))
        a = script.index("/* ---- profiles ---")
        b = script.index("/* ---- endpoints ---", a)
        js = PROFILE_VERSION_HARNESS.replace("__SECTION__", script[a:b])
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(js)
            name = fh.name
        try:
            done = subprocess.run([node, name], capture_output=True,
                                  text=True, encoding="utf-8",
                                  errors="replace", timeout=30)
        finally:
            os.unlink(name)
        self.assertEqual(done.returncode, 0, done.stderr[-800:])
        out = json.loads(done.stdout.strip().splitlines()[-1])
        self.assertEqual(out["verShown"], "1.4")
        self.assertEqual((out["keptVersion"], out["keptSha"]),
                         ("1.4", "a" * 64))
        self.assertEqual((out["newVersion"], out["newSha"]), ("1.5", ""))
        self.assertEqual(out["clearedSha"], "")
        self.assertEqual((out["freshVersion"], out["freshSha"]), ("2", ""))
        self.assertEqual((out["copyVersion"], out["copySha"]),
                         ("1.4", "a" * 64))
        self.assertTrue(out["noteShown"])
        self.assertIn("version 1.4", out["note"])
        self.assertTrue(out["noteHiddenForAnother"])
        self.assertEqual(out["cells"], ["v1.4, prompt edited", ""])


class RomanYears1170(unittest.TestCase):
    """1.17.0: a title page that dates itself in Roman numerals shows its
    year, so the record check's year warning does not call it unseen."""

    def test_the_forms(self):
        R = M.roman_years_in
        self.assertEqual(R("Printed M. DC. XIII."), {"1613"})
        self.assertEqual(R("ANNO MDCXIII"), {"1613"})
        self.assertEqual(R("m.dc.xiij"), {"1613"})
        self.assertEqual(R("M.D.XXVIII."), {"1528"})
        self.assertEqual(R("M DCC LXXVI"), {"1776"})
        self.assertEqual(R("M. DC. XIII.\nI saw it"), {"1613"})
        self.assertEqual(R("M. DC. XIII. C. Smith"), {"1613"})
        self.assertEqual(R("MIX of words; Mme Curie; MCMXCIX"), {"1999"})
        self.assertEqual(R("a M. CCCC. LXX. incunable"), set())
        self.assertEqual(R("MDCXIIII"), set())
        self.assertEqual(R("M; DC; XIII"), set())
        self.assertEqual(R("Vol. C. MDCXIII"), {"1613"})
        self.assertEqual(R(""), set())

    def test_the_warning(self):
        record = {"fields": [("Publication date (record)", "1614-01-01"),
                             ("Title", "A Treatise of the Church")]}
        first = {"TRANSCRIPTION": "OF THE CHVRCH\nM. DC. XIII.",
                 "ALT TEXT": "Title page.", "DESCRIPTION": ""}
        said = "The title page is dated 1613 (M. DC. XIII.)."
        self.assertEqual(M.record_year_not_dated(first, dict(first), said,
                                                 record), [])
        bare = dict(first, TRANSCRIPTION="OF THE CHVRCH")
        self.assertEqual(M.record_year_not_dated(bare, dict(bare), said,
                                                 record), ["1613"])


class FallbackLog1170(unittest.TestCase):
    """1.17.0: the end-of-run Model log line says what the Summary's Model
    served line says, fallback included. Driven through describe_worker
    with the real process_one and fallback; only the image read, the model
    and the workbook are stubbed."""

    REPLY = Fallback1150.REPLY
    setUp = Fallback1150.setUp
    restore = Fallback1150.restore

    def test_the_log_line_matches_the_summary(self):
        said, written = [], {}
        M.log = lambda m, *a, **k: said.append(str(m))
        real = M.write_report
        self.addCleanup(lambda: setattr(M, "write_report", real))

        def capture(path, rows, pairs, rgb):
            written["pairs"] = dict(pairs)
        M.write_report = capture
        self.behave = {"G": "The endpoint stopped generating early (the "
                            "provider gave the reason 'recitation')"}
        cfg = {"entries": [self.entry], "dest": "beside", "concurrency": 1,
               "delay": 0, "out_dir": self.dir, "run_stamp": "t",
               "source": "test", "max_dim": 2000, "retries": 0,
               "max_tokens": 1000, "skip": False, "endpoint": "G",
               "profile": "P", "have_pymupdf": False,
               "fallback_ep": self.cla, "fallbacks": 50,
               "fallbacks_used": 0}
        M.describe_worker({"branding": {}}, cfg, self.gem,
                          {"name": "P", "prompt": "p",
                           "max_alt_chars": 125})
        lines = [m for m in said if m.startswith("Model: ")]
        self.assertEqual(len(lines), 1, said)
        self.assertEqual(lines[0], "Model: " + written["pairs"]["Model served"])
        self.assertNotIn("but the provider says", lines[0])


class HistoricalTexts1180(unittest.TestCase):
    """1.18.0: Historical Texts prompt v1.6 translates all text not in
    English; an untouched v1.5 is upgraded, an edited one kept."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.real = (M.PROFILE_PATH, M.log)
        M.PROFILE_PATH = self.tmp / "image_describer.json"
        self.said = []
        M.log = lambda m, *a, **k: self.said.append(str(m))
        M._set_prompt_notice("")

    def tearDown(self):
        M.PROFILE_PATH, M.log = self.real
        M._set_prompt_notice("")
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, profiles, default="Historical Texts"):
        M.PROFILE_PATH.write_text(json.dumps({"profiles": profiles,
                                              "default": default}),
                                  encoding="utf-8")

    def test_the_texts_are_the_reviewed_drafts(self):
        import hashlib
        md5 = lambda t: hashlib.md5((t + "\n").encode("utf-8")).hexdigest()
        self.assertEqual(md5(M.HISTORICAL_TEXTS_PROMPT_V15),
                         "8313e4d18c1562ed68f070bc105feca4")
        self.assertEqual(md5(M.HISTORICAL_TEXTS_PROMPT),
                         "399446c3abbf8430565a4a62e4dc7f72")

    def test_the_translation_rule(self):
        p = M.HISTORICAL_TEXTS_PROMPT
        for phrase in ("add an English translation of all of it",
                       "headings, body text, captions, inscriptions and "
                       "marginal notes",
                       "[English translation (machine-generated, not "
                       "verified)]",
                       "zone by zone under the same labels as the "
                       "transcription",
                       "carry its [?] into the translation",
                       "Never write a translation section for English text"):
            self.assertIn(phrase, p)
        self.assertNotIn("not of the body text", p)
        self.assertIn("not of the body text", M.HISTORICAL_TEXTS_PROMPT_V15)
        self.assertIn("v1.6 translates all text not in English",
                      M.HISTORICAL_TEXTS_DESCRIPTION)

    def test_the_versions(self):
        self.assertEqual(M.prompt_version(
            {"prompt": M.HISTORICAL_TEXTS_PROMPT_V15}), "1.5")
        self.assertEqual(M.prompt_version(
            {"prompt": M.HISTORICAL_TEXTS_PROMPT}), "1.6")
        self.assertEqual(M.FACTORY_PROFILES[0]["version"], "1.6")
        self.assertIn("prompt v1.6", M.STALE_PROMPT_NOTICE)

    def test_an_untouched_v15_is_upgraded(self):
        old = M.HISTORICAL_TEXTS_PROMPT_V15
        self.write([{"name": "Historical Texts", "description": "d",
                     "prompt": old, "max_alt_chars": 125, "version": "1.5",
                     "prompt_sha": M.prompt_fingerprint(old)},
                    {"name": "Mine", "description": "",
                     "prompt": "x" * 50 + " --- ALT TEXT ---",
                     "max_alt_chars": 125}], default="Mine")
        cfg = M.load_profiles()
        ht = cfg["profiles"][0]
        self.assertEqual((ht["prompt"], ht["version"], ht["prompt_sha"],
                          ht["description"]),
                         (M.HISTORICAL_TEXTS_PROMPT, "1.6",
                          M.prompt_fingerprint(M.HISTORICAL_TEXTS_PROMPT),
                          M.HISTORICAL_TEXTS_DESCRIPTION))
        self.assertEqual(cfg["default"], "Mine")
        on_disk = json.loads(M.PROFILE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["profiles"][0]["version"], "1.6")
        self.assertTrue(any("now has prompt v1.6" in m for m in self.said),
                        self.said)
        self.assertEqual(M.take_prompt_notice(), "")
        # The next launch finds nothing to do.
        before = M.PROFILE_PATH.read_text(encoding="utf-8")
        self.said.clear()
        M.load_profiles()
        self.assertEqual(M.PROFILE_PATH.read_text(encoding="utf-8"), before)
        self.assertEqual(self.said, [])

    def test_a_file_from_before_stored_versions_is_upgraded_too(self):
        self.write([{"name": "Historical Texts", "description": "d",
                     "prompt": M.HISTORICAL_TEXTS_PROMPT_V15,
                     "max_alt_chars": 125}])
        cfg = M.load_profiles()
        self.assertEqual((cfg["profiles"][0]["prompt"],
                          cfg["profiles"][0]["version"]),
                         (M.HISTORICAL_TEXTS_PROMPT, "1.6"))

    def test_an_edited_v15_is_kept_and_says_so(self):
        old = M.HISTORICAL_TEXTS_PROMPT_V15
        self.write([{"name": "Historical Texts", "description": "d",
                     "prompt": old + " Mine.", "max_alt_chars": 125,
                     "version": "1.5",
                     "prompt_sha": M.prompt_fingerprint(old)}])
        before = M.PROFILE_PATH.read_text(encoding="utf-8")
        cfg = M.load_profiles()
        ht = cfg["profiles"][0]
        self.assertEqual((ht["prompt"], ht["version"]), (old + " Mine.", "1.5"))
        self.assertEqual(M.profile_label(ht),
                         "Historical Texts (prompt v1.5, edited)")
        self.assertEqual(M.PROFILE_PATH.read_text(encoding="utf-8"), before)
        self.assertEqual(self.said, [])

    def test_archival_goes_straight_to_v16(self):
        self.write([{"name": "Archival", "description": "d",
                     "prompt": M.ARCHIVAL_PROMPT, "max_alt_chars": 125}],
                   default="Archival")
        cfg = M.load_profiles()
        self.assertEqual((cfg["profiles"][0]["name"],
                          cfg["profiles"][0]["version"]),
                         ("Historical Texts", "1.6"))
        self.assertTrue(any("(prompt v1.6, formerly Archival)" in m
                            for m in self.said), self.said)


class Translation1181(unittest.TestCase):
    """1.18.1: the translation block Historical Texts v1.6 adds at the end
    of the TRANSCRIPTION section is counted apart, and the checks that
    compare quotations with the image's text read the image's text only."""

    LABEL = "[English translation (machine-generated, not verified)]"
    TRANS = ("[Title page]\nTRACTATVS DE ECCLESIA\nOF THE CHVRCH AND "
             "STATE\nM. DC. XIII.\n"
             "[English translation (machine-generated, not verified)]\n"
             "[Title page]\nA Treatise of the Church\nOf the church and "
             "state\n1613")

    def test_the_split(self):
        shown, tr = M.split_translation(self.TRANS)
        self.assertEqual(shown, "[Title page]\nTRACTATVS DE ECCLESIA\n"
                                "OF THE CHVRCH AND STATE\nM. DC. XIII.")
        self.assertTrue(tr.startswith(self.LABEL + "\n[Title page]"))
        self.assertEqual(M.split_translation("[Top]\nWORDS"),
                         ("[Top]\nWORDS", ""))
        self.assertEqual(M.split_translation(None), ("", ""))
        # A line that only mentions a translation is not the label.
        self.assertEqual(M.split_translation("See [English translation] below"
                                             " no")[1], "")
        self.assertEqual(M.image_text(self.TRANS), M.split_translation(
            self.TRANS)[0])

    def test_a_respelling_is_judged_against_the_image(self):
        merged = {"TRANSCRIPTION": self.TRANS,
                  "ALT TEXT": 'Title page: "of the church and state".',
                  "DESCRIPTION": ""}
        self.assertEqual([c for _q, c in M.respelled_quotes(merged)],
                         ["chvrch -> church"])
        out, restored = M.restore_image_spelling(merged)
        self.assertEqual(restored, ["church -> chvrch"])
        self.assertIn('CHVRCH [sic]', out["ALT TEXT"])

    def test_record_wording_is_judged_against_the_image(self):
        record = {"fields": [("Record title", "Tractatus"),
                             ("Description", "A Treatise of the Church, "
                                             "printed 1613")]}
        sections = {"TRANSCRIPTION": self.TRANS,
                    "ALT TEXT": 'Title page, "A Treatise of the Church".',
                    "DESCRIPTION": ""}
        self.assertEqual(M.quoted_record_wording(sections, record),
                         ["a treatise of the church"])

    def test_sic_is_judged_against_the_image(self):
        merged = {"TRANSCRIPTION": self.TRANS,
                  "ALT TEXT": "Title page: of the church [sic].",
                  "DESCRIPTION": ""}
        self.assertEqual(M.sic_not_in_image(merged), ["church"])

    def test_the_row_counts_them_apart(self):
        """Driven through process_one with the real describe path; only the
        image read and the model are stubbed."""
        reply = ("--- ALT TEXT ---\nA title page.\n--- TRANSCRIPTION ---\n"
                 + self.TRANS + "\n--- NOTES ---\nObject type: page\n"
                 "Uncertain: None.\n")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        img = os.path.join(tmp, "page.jpg")
        Path(img).write_bytes(b"x")
        real = (M.prepare_image, M.ai_generate_with_retry, M.log)
        self.addCleanup(lambda: (setattr(M, "prepare_image", real[0]),
                                 setattr(M, "ai_generate_with_retry", real[1]),
                                 setattr(M, "log", real[2])))
        M.prepare_image = lambda p, d, h: (b"img", "image/jpeg", "")
        M.log = lambda *a, **k: None
        M.ai_generate_with_retry = lambda *a, **k: (
            reply, {"in": 1, "out": 1, "think": 0, "cache_read": 0}, 0)
        cfg = {"dest": "beside", "skip": False, "have_pymupdf": False,
               "max_dim": 2000, "retries": 0, "max_tokens": 1000,
               "fallback_ep": None, "fallbacks": 0, "fallbacks_used": 0}
        row = M.process_one(M._entry(img, "page.jpg", {}), 1, cfg,
                            ep("gemini"), {"name": "P", "prompt": "p",
                                           "max_alt_chars": 125})
        shown, tr = M.split_translation(self.TRANS)
        self.assertEqual((row["tchars"], row["xchars"]),
                         (len(shown), len(tr)))
        values = M._row_values(row)
        self.assertEqual(len(values), len(M.REPORT_HEADERS))
        self.assertEqual(values[-1], len(tr))
        self.assertEqual(M.REPORT_HEADERS[-1], "Translation Chars")


if __name__ == "__main__":
    # Say which version is under test, read from the module rather than from
    # this file's name. Nothing here hard-codes a version.
    print("Image Description Generator v{} — verification".format(M.MANIFEST["version"]))
    unittest.main(verbosity=2)
