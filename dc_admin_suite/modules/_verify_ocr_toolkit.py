"""Verification suite for OCR & Accessibility Toolkit.

Run it from the suite root with the same Python that launches the suite:

    python3 modules/_verify_ocr_toolkit.py

The leading underscore keeps this file out of the module scanner. That is
not cosmetic: CI asserts the scan finds exactly eleven modules, so a name
without it fails the build with a confusing error instead of an obvious one.

What is covered, and why each one is here rather than left to a real run:

  · max_tokens reaching the request body, for all three providers. This is
    the actual defect of this release — the client accepted the parameter
    from v1.2 and no caller in this module ever passed one, so every request
    silently rode the 4,000 default. Nothing about that is visible by eye;
  · both usage routes, because the split is deliberate and asymmetric.
    ai_ocr_page returns usage; ai_alt_text must keep returning a bare string
    and write into the ai_ctx sink, so the tagger stays ignorant of tokens.
    A test that pins only one half would let a refactor drop the other;
  · page isolation, which is a data-loss fix rather than instrumentation:
    before v1.9 one refused page discarded every completed page in the file,
    and so did a Stop;
  · the systemic guards, because per-page isolation is right per page and
    wrong in aggregate — forty-five refusals is a dead key, not forty-five
    page problems;
  · NO TRANSCRIPTION and INCOMPLETE REPLY staying distinct, and the latter
    keeping the image module's exact meaning. Two modules whose reports are
    read side by side must not use one name for two things; that is the
    report-vocabulary form of the client drift the other suite guards;
  · the raster clamp, which changes the ordinary page and not just the
    pathological one, so it is worth proving it engages where intended;
  · the client drift check, unchanged and still green;
  · 1.13.0 — the accessibility half, which nothing here had touched: the
    structure walk and its verdict, the tagger's output, Alt Missing as a
    count, a tagged PDF never OCR'd, decorative images, AI pages sent and
    transcribed, a Stop part-way through a file, the AI gate (and its
    agreement with the image describer's copy), and the veraPDF adapter
    against a real report. The PDF and Office tests need pikepdf, pymupdf,
    python-docx and python-pptx and are skipped, aloud, without them; CI
    runs this file a second time with them installed.
"""

import io
import json
import os
import re
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

import dc_ocr_toolkit as M              # noqa: E402
# DC-FORM (1.0.1): a test must never write the operator's remembered form.
M.FORM_PATH = os.path.join(tempfile.mkdtemp(prefix="dcocr-form-"), "f.json")
import dc_image_describer as IMG        # noqa: E402


# ---------------------------------------------------------------------------
# A fake urlopen that replays a captured SSE stream, capturing what was sent
# so the request builders can be asserted on too. Same shape as the image
# module's suite, deliberately.
# ---------------------------------------------------------------------------
class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()
        return False


class StreamPatch(object):
    def __init__(self, lines):
        self.payload = "".join(line + "\n" for line in lines).encode("utf-8")
        self.sent = None

    def __enter__(self):
        self._real = M.urllib.request.urlopen

        def fake(req, timeout=None):
            self.sent = json.loads(req.data.decode("utf-8"))
            return FakeResponse(self.payload)

        M.urllib.request.urlopen = fake
        return self

    def __exit__(self, *a):
        M.urllib.request.urlopen = self._real
        return False


def ep(kind, **kw):
    base = {"name": kind, "kind": kind, "url": "https://example.invalid",
            "model": "test-model", "api_key": "k", "prompt_cache": False}
    base.update(kw)
    return base


PAGE_TEXT = "LVX ET VERITAS\nab urbe condita\nUncertain: None."

GEMINI_LINES = ['data: {"candidates":[{"content":{"parts":[{"text":'
                + json.dumps(PAGE_TEXT) +
                '}]},"finishReason":"STOP"}],"usageMetadata":'
                '{"promptTokenCount":975,"candidatesTokenCount":600,'
                '"thoughtsTokenCount":400}}']


# ---------------------------------------------------------------------------
# 1. The reply ceiling reaches the wire
# ---------------------------------------------------------------------------
class RequestCeilings(unittest.TestCase):

    def test_gemini_builder_carries_the_ceiling(self):
        _u, _h, body = M.build_gemini_request(ep("gemini"), "p", b"i",
                                              max_tokens=M.DEFAULT_REPLY_LIMIT)
        self.assertEqual(body["generationConfig"]["maxOutputTokens"],
                         M.DEFAULT_REPLY_LIMIT)

    def test_openai_builder_carries_the_ceiling_and_asks_for_usage(self):
        _u, _h, body = M.build_openai_request(ep("openai"), "p", b"i",
                                              stream=True,
                                              max_tokens=M.DEFAULT_REPLY_LIMIT)
        self.assertEqual(body["max_tokens"], M.DEFAULT_REPLY_LIMIT)
        self.assertEqual(body["stream_options"], {"include_usage": True})

    def test_anthropic_builder_carries_the_ceiling(self):
        _u, _h, body = M.build_anthropic_request(
            ep("anthropic"), "p", b"i", max_tokens=M.DEFAULT_REPLY_LIMIT)
        self.assertEqual(body["max_tokens"], M.DEFAULT_REPLY_LIMIT)

    def test_ocr_ceiling_reaches_the_wire(self):
        """The defect itself: no caller used to pass one."""
        with StreamPatch(GEMINI_LINES) as sp:
            M.ai_ocr_page(ep("gemini"), b"img", retries=0)
        self.assertEqual(sp.sent["generationConfig"]["maxOutputTokens"],
                         M.DEFAULT_REPLY_LIMIT)
        with StreamPatch(GEMINI_LINES) as sp:
            M.ai_ocr_page(ep("gemini"), b"img", retries=0, max_tokens=2500)
        self.assertEqual(sp.sent["generationConfig"]["maxOutputTokens"],
                         2500)

    def test_the_forms_limit_reaches_an_alt_draft_too(self):
        """1.0.1: one limit, from the form, for pages and alt drafts. 1.0.0
        drafted alt text at 300, which a thinking model can spend on its
        reasoning alone."""
        with StreamPatch(GEMINI_LINES) as sp:
            M.ai_alt_text(ep("gemini"), b"img", "image/png", retries=0,
                          sink={"max_tokens": 1234})
        self.assertEqual(sp.sent["generationConfig"]["maxOutputTokens"],
                         1234)
        with StreamPatch(GEMINI_LINES) as sp:
            M.ai_alt_text(ep("gemini"), b"img", "image/png", retries=0)
        self.assertEqual(sp.sent["generationConfig"]["maxOutputTokens"],
                         M.DEFAULT_REPLY_LIMIT)

    def test_the_forms_limit_reaches_a_page_through_the_context(self):
        ctx = M.new_ai_ctx({"max_tokens": 4321}, ep("gemini"))
        self.assertEqual(ctx["max_tokens"], 4321)
        ctx = M.new_ai_ctx({}, ep("gemini"))
        self.assertEqual(ctx["max_tokens"], M.DEFAULT_REPLY_LIMIT)

    def test_the_ceiling_is_not_the_old_silent_default(self):
        self.assertEqual(M.DEFAULT_REPLY_LIMIT, 8000)
        self.assertNotEqual(M.DEFAULT_REPLY_LIMIT, M.DEFAULT_MAX_TOKENS)

    def test_a_refused_alt_draft_still_reports_what_it_cost(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"MAX_TOKENS"}],"usageMetadata":'
                 '{"promptTokenCount":975,"candidatesTokenCount":20,'
                 '"thoughtsTokenCount":280}}']
        sink = M.new_ai_ctx({}, ep("gemini"))
        with StreamPatch(lines):
            with self.assertRaises(M.AIError):
                M.ai_alt_text(ep("gemini"), b"img", "image/png", retries=0,
                              sink=sink)
        self.assertEqual((sink["usage"]["in"], sink["usage"]["out"]),
                         (975, 300))


# ---------------------------------------------------------------------------
# 2. Usage travels by two routes, and both are pinned
# ---------------------------------------------------------------------------
class UsageRoutes(unittest.TestCase):

    def test_ocr_page_returns_usage_by_value(self):
        with StreamPatch(GEMINI_LINES):
            text, usage, tries, stop = M.ai_ocr_page(ep("gemini"), b"i",
                                                     retries=0)
        self.assertIn("LVX ET VERITAS", text)
        # Gemini reports thinking outside candidatesTokenCount, so "out" is
        # the sum — that sum is what the ceiling applies to.
        self.assertEqual(usage, {"in": 975, "out": 1000, "think": 400,
                                 "cache_read": 0})
        self.assertEqual((tries, stop), (0, None))

    def test_alt_text_returns_a_bare_string_and_fills_the_sink(self):
        """The boundary: the tagger must never see a token."""
        sink = M.new_ai_ctx({"ai_retries": 0}, ep("gemini"))
        with StreamPatch(GEMINI_LINES):
            alt = M.ai_alt_text(ep("gemini"), b"i", "image/png", retries=0,
                                sink=sink)
        self.assertIsInstance(alt, str)
        self.assertEqual(sink["usage"]["out"], 1000)
        self.assertEqual(sink["usage"]["think"], 400)

    def test_a_provider_that_reports_nothing_gives_zeros_not_errors(self):
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"x"}]},"finishReason":"STOP"}]}']
        with StreamPatch(lines):
            _t, usage, _r, _s = M.ai_ocr_page(ep("gemini"), b"i", retries=0)
        self.assertEqual(usage, {"in": 0, "out": 0, "think": 0,
                                 "cache_read": 0})

    def test_the_sink_accumulates_across_requests(self):
        sink = {}
        M.add_usage(sink, {"in": 5, "out": 6, "think": 2, "cache_read": 1})
        M.add_usage(sink, {"in": 5, "out": 4})
        self.assertEqual(sink["usage"], {"in": 10, "out": 10, "think": 2,
                                         "cache_read": 1})

    def test_an_empty_dict_sink_is_not_mistaken_for_no_sink(self):
        sink = {}
        M.add_usage(sink, {"in": 3})
        self.assertEqual(sink["usage"]["in"], 3)


# ---------------------------------------------------------------------------
# 3. The coverage line, read back as a tri-state
# ---------------------------------------------------------------------------
class UncertainParsing(unittest.TestCase):

    def test_named_zones_are_listed(self):
        got = M.parse_ocr_reply("Body text\nUncertain: foot of page faint.")
        self.assertEqual(got["state"], "listed")
        self.assertEqual(got["text"], "Body text")
        self.assertIn("faint", got["uncertain"])

    def test_an_explicit_none_is_a_claim(self):
        got = M.parse_ocr_reply("Body text\nUncertain: None.")
        self.assertEqual(got["state"], "none")
        self.assertEqual(got["uncertain"], "")

    def test_a_missing_line_is_absent_and_the_text_survives(self):
        """Tolerate means do not crash and do not discard — not do not
        notice. An absent line is the silent-truncation signal."""
        got = M.parse_ocr_reply("Body text that just stops mid-sen")
        self.assertEqual(got["state"], "absent")
        self.assertEqual(got["text"], "Body text that just stops mid-sen")

    def test_case_and_spacing_are_tolerated(self):
        self.assertEqual(M.parse_ocr_reply("t\nuncertain :  NONE")["state"],
                         "none")

    def test_an_echoed_label_is_the_label_not_a_reading(self):
        got = M.parse_ocr_reply("t\nUncertain: Uncertain: None.")
        self.assertEqual((got["state"], got["uncertain"]), ("none", ""))
        got = M.parse_ocr_reply("t\nUncertain: uncertain: line 4 faint")
        self.assertEqual((got["state"], got["uncertain"]),
                         ("listed", "line 4 faint"))

    def test_a_malformed_empty_line_is_not_a_clean_read(self):
        self.assertEqual(M.parse_ocr_reply("t\nUncertain:")["state"],
                         "listed")

    def test_the_last_line_wins(self):
        """The word can appear inside a transcription; the declaration is
        the reply's final line."""
        got = M.parse_ocr_reply("quoting 'Uncertain: everything' here\n"
                                "Uncertain: None.")
        self.assertEqual(got["state"], "none")


# ---------------------------------------------------------------------------
# 4. Per-page triage flags
# ---------------------------------------------------------------------------
def page(num, chars, state="listed", refused=None):
    return {"page": num, "chars": chars, "state": state, "refused": refused}


class QualityFlags(unittest.TestCase):

    def test_a_uniformly_short_file_flags_nothing(self):
        """A volume of blank plates must not light up every page."""
        pages = [page(i, 40 + i) for i in range(1, 11)]
        flags, counts = M.page_flags(pages)
        self.assertEqual(flags, "")
        self.assertEqual(counts["SHORT PAGE"], 0)

    def test_one_truncated_page_in_a_dense_file_flags(self):
        pages = [page(i, 1900) for i in range(1, 10)] + [page(10, 300)]
        flags, counts = M.page_flags(pages)
        self.assertEqual(counts["SHORT PAGE"], 1)
        self.assertIn("SHORT PAGE p10", flags)

    def test_a_page_just_above_the_ratio_is_left_alone(self):
        pages = [page(i, 1000) for i in range(1, 10)] + [page(10, 401)]
        _f, counts = M.page_flags(pages)
        self.assertEqual(counts["SHORT PAGE"], 0)

    def test_the_median_is_this_file_not_the_run(self):
        dense = M.page_flags([page(i, 2000) for i in range(1, 6)]
                             + [page(6, 100)])[1]
        sparse = M.page_flags([page(i, 100) for i in range(1, 7)])[1]
        self.assertEqual(dense["SHORT PAGE"], 1)
        self.assertEqual(sparse["SHORT PAGE"], 0)

    def test_a_refused_page_is_named_with_its_reason(self):
        flags, counts = M.page_flags([page(1, 1200), page(2, 1200),
                                      page(31, 0, refused="max_tokens")])
        self.assertEqual(counts["NO TRANSCRIPTION"], 1)
        self.assertIn("NO TRANSCRIPTION p31 (max_tokens)", flags)

    def test_the_two_failure_flags_stay_distinct(self):
        """Different remedies: a named stop is deterministic, a missing
        coverage line often clears on a plain re-run."""
        flags, counts = M.page_flags([page(1, 900, refused="recitation"),
                                      page(2, 900, state="absent")])
        self.assertIn("NO TRANSCRIPTION p1 (recitation)", flags)
        self.assertIn("INCOMPLETE REPLY p2", flags)
        self.assertEqual(counts["NO TRANSCRIPTION"], 1)
        self.assertEqual(counts["INCOMPLETE REPLY"], 1)

    def test_a_refused_page_does_not_also_claim_incompleteness(self):
        _f, counts = M.page_flags([page(9, 0, state="absent",
                                        refused="max_tokens")])
        self.assertEqual(counts["INCOMPLETE REPLY"], 0)

    def test_a_page_with_no_text_flags_nothing(self):
        """[NO TEXT] and blank plates claim nothing, so nothing is doubted."""
        flags, counts = M.page_flags([page(1, 0, state="absent"),
                                      page(2, 0, state="absent")])
        self.assertEqual(flags, "")
        self.assertEqual(counts["INCOMPLETE REPLY"], 0)

    def test_claims_clean_read_needs_length_and_an_explicit_none(self):
        _f, counts = M.page_flags([page(1, 1200, state="none"),
                                   page(2, 900, state="none"),
                                   page(3, 1200, state="listed")])
        self.assertEqual(counts["CLAIMS CLEAN READ"], 1)

    def test_incomplete_reply_keeps_the_image_modules_meaning(self):
        """Report-vocabulary drift is the same hazard as client drift.

        The describer fires on `tchars and (not has_notes or
        uncertain_state == "absent")`. This module's reply has no NOTES
        section to be missing — it is a transcription plus one final line —
        so the clause reduces to its second half. Equivalence is asserted on
        the inputs the two formats share, not by textual identity."""
        cases = [(1500, "absent", True), (1500, "listed", False),
                 (1500, "none", False), (0, "absent", False)]
        for chars, state, expected in cases:
            mine = M.page_flags([page(1, chars, state=state)])[1]
            theirs = IMG.apply_quality_flags(
                [{"order": 1, "tchars": chars, "uncertain_state": state,
                  "status": "Described", "has_notes": True, "flags": ""}])[2]
            self.assertEqual(bool(mine["INCOMPLETE REPLY"]), expected)
            self.assertEqual(bool(theirs), expected,
                             "describer disagrees for %r/%r" % (chars, state))

    def test_flags_are_grouped_so_a_page_list_reads_as_one_flag(self):
        flags, _c = M.page_flags([page(1, 900, state="absent"),
                                  page(2, 900, state="absent")])
        self.assertEqual(flags, "INCOMPLETE REPLY p1, p2")


# ---------------------------------------------------------------------------
# 5. Page isolation and the systemic guards
# ---------------------------------------------------------------------------
class FakePage(object):
    def __init__(self):
        self.rect = types.SimpleNamespace(width=612.0, height=792.0)


class FakeDoc(object):
    def __init__(self, count):
        self.page_count = count
        self.closed = False

    def __getitem__(self, i):
        return FakePage()

    def close(self):
        self.closed = True


class PageIsolation(unittest.TestCase):
    """Before v1.9 the sidecar write sat after the loop, so one AIError on
    page 31 of 50 discarded thirty completed transcriptions — and a Stop did
    exactly the same thing."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sidecar = os.path.join(self.tmp, "out_ai_text.txt")
        self._fitz = sys.modules.get("fitz")
        self._raster = M._raster_bytes
        self.pages = 5
        sys.modules["fitz"] = types.SimpleNamespace(
            open=lambda path: FakeDoc(self.pages),
            Matrix=lambda a, b: None, Pixmap=lambda *a: None, csRGB=None)
        M._raster_bytes = lambda pg: (b"img", "image/png")

    def tearDown(self):
        M._raster_bytes = self._raster
        if self._fitz is None:
            sys.modules.pop("fitz", None)
        else:
            sys.modules["fitz"] = self._fitz

    def _run(self, replies, sink=None, check=lambda: None, concurrency=1):
        calls = {"n": 0}

        def fake_page(endpoint, data, mime="image/png", retries=0,
                      max_tokens=None):
            self.__dict__.setdefault("page_limits", []).append(max_tokens)
            idx = calls["n"]
            calls["n"] += 1
            outcome = replies[idx] if idx < len(replies) else "ok"
            if isinstance(outcome, Exception):
                raise outcome
            # Well-formed by default: a reply without a coverage line is a
            # genuine INCOMPLETE REPLY, and a fixture that omits one would
            # be testing the flag rather than the thing under test.
            if "Uncertain:" not in outcome:
                outcome = outcome + "\nUncertain: None."
            return outcome, {"in": 10, "out": 20, "think": 5,
                             "cache_read": 0}, 0, None

        real = M.ai_ocr_page
        M.ai_ocr_page = fake_page
        try:
            M.ai_ocr_pdf_sidecar(ep("gemini"), "x.pdf", self.sidecar,
                                 lambda m: None, check, retries=0,
                                 sink=sink, concurrency=concurrency)
        finally:
            M.ai_ocr_page = real
        return Path(self.sidecar).read_text(encoding="utf-8")

    def _refusal(self, reason="max_tokens"):
        return M.AIError("The endpoint stopped generating early after 900 "
                         "characters (the provider gave the reason '%s'), "
                         "so the reply is incomplete" % reason)

    def test_a_refused_page_does_not_discard_the_others(self):
        sink = M.new_ai_ctx({"ai_retries": 0}, ep("gemini"))
        text = self._run(["p1", "p2", self._refusal(), "p4", "p5"],
                         sink=sink)
        for expected in ("p1", "p2", "p4", "p5"):
            self.assertIn(expected, text)
        self.assertIn("NO TRANSCRIPTION", text)
        self.assertIn("max_tokens", text)
        self.assertEqual(len(sink["pages"]), 5)

    def test_the_placeholder_marks_the_hole_where_it_is(self):
        text = self._run(["p1", self._refusal("recitation"), "p3"])
        block = text.split("\n\n")[1]
        self.assertTrue(block.startswith("--- Page 2 ---"))
        self.assertIn("recitation", block)

    def test_a_stop_still_writes_what_was_already_transcribed(self):
        state = {"n": 0}

        def check():
            state["n"] += 1
            if state["n"] > 3:
                raise M.StopRequested()

        with self.assertRaises(M.StopRequested):
            self._run(["p1", "p2", "p3"], check=check)
        text = Path(self.sidecar).read_text(encoding="utf-8")
        self.assertIn("p1", text)
        self.assertIn("p3", text)
        self.assertNotIn("NO TRANSCRIPTION", text)

    def test_a_stop_is_never_reported_as_a_flagged_page(self):
        """A bare `except Exception` would have turned Stop into a flag."""
        sink = M.new_ai_ctx({"ai_retries": 0}, ep("gemini"))
        state = {"n": 0}

        def check():
            state["n"] += 1
            if state["n"] > 2:
                raise M.StopRequested()

        with self.assertRaises(M.StopRequested):
            self._run(["p1", "p2"], sink=sink, check=check)
        self.assertEqual(M.page_flags(sink["pages"])[0], "")

    def test_a_401_aborts_the_run_rather_than_isolating_fifty_pages(self):
        err = M.AIError("unauthorized")
        err.status = 401
        sink = M.new_ai_ctx({"ai_retries": 0, "ai_fails": M.FailWindow()},
                            ep("gemini"))
        with self.assertRaises(M.SystemicAIFailure):
            self._run([err], sink=sink)

    def test_the_window_trips_on_sustained_transport_failure(self):
        self.pages = 12
        fails = [M.AIError("connection reset") for _ in range(12)]
        sink = M.new_ai_ctx({"ai_retries": 0, "ai_fails": M.FailWindow()},
                            ep("gemini"))
        with self.assertRaises(M.SystemicAIFailure):
            self._run(fails, sink=sink)

    def test_the_window_is_weaker_than_a_consecutive_counter(self):
        """F F F F S F F F F S F F: longest run of four, and it must still
        trip. A consecutive counter would miss this entirely."""
        window = M.FailWindow()
        seq = [1, 1, 1, 1, 0, 1, 1, 1, 1, 0, 1, 1]
        tripped = [i for i, f in enumerate(seq) if window.record(bool(f))]
        self.assertTrue(tripped)
        runs, best = 0, 0
        for f in seq:
            runs = runs + 1 if f else 0
            best = max(best, runs)
        self.assertLess(best, window.limit)

    def test_content_stops_never_trip_the_window(self):
        """Deterministic and genuinely per-page — which is why the client
        does not retry them either."""
        self.pages = 40
        sink = M.new_ai_ctx({"ai_retries": 0, "ai_fails": M.FailWindow()},
                            ep("gemini"))
        text = self._run([self._refusal() for _ in range(40)], sink=sink)
        self.assertEqual(text.count("NO TRANSCRIPTION"), 40)

    def test_a_refused_page_sends_the_file_to_manual_not_to_meets(self):
        row = {}
        manual, review = [], []
        ctx = {"usage": M.new_usage(),
               "pages": [page(1, 900), page(2, 0, refused="max_tokens")]}
        M.apply_ai_results(row, ctx, manual, review)
        self.assertTrue(manual)
        self.assertEqual(M.classify_accessibility(manual, review),
                         M.STATUS_MANUAL)

    def test_a_refused_image_still_writes_a_sidecar(self):
        sidecar = os.path.join(self.tmp, "img_ai_text.txt")
        sink = M.new_ai_ctx({"ai_retries": 0}, ep("gemini"))
        real_bytes, real_page = M._image_send_bytes, M.ai_ocr_page
        M._image_send_bytes = lambda p: (b"img", "image/png")

        def boom(*a, **kw):
            raise self._refusal()

        M.ai_ocr_page = boom
        try:
            M.ai_ocr_image_sidecar(ep("gemini"), "x.jpg", sidecar,
                                   retries=0, sink=sink)
        finally:
            M._image_send_bytes, M.ai_ocr_page = real_bytes, real_page
        self.assertIn("NO TRANSCRIPTION",
                      Path(sidecar).read_text(encoding="utf-8"))
        self.assertEqual(sink["pages"][0]["refused"], "max_tokens")

    def test_a_refused_page_still_reports_what_it_cost(self):
        """Client 1.5: a refused page was billed, so its usage reaches the
        file's totals. 1.0.0 recorded None for every refused page."""
        refused = self._refusal()
        refused.usage = {"in": 900, "out": 8000, "think": 7900,
                         "cache_read": 0}
        sink = M.new_ai_ctx({"ai_retries": 0}, ep("gemini"))
        self._run(["p1", refused], sink=sink)
        ok_pages = self.pages - 1             # every other page answers "ok"
        self.assertEqual(sink["usage"]["out"], 20 * ok_pages + 8000)
        self.assertEqual(sink["usage"]["think"], 5 * ok_pages + 7900)

    def test_every_page_is_sent_the_forms_reply_limit(self):
        """1.0.1: the limit travels from the form, through the per-file AI
        context, to every page request - not a module constant."""
        self.page_limits = []
        sink = M.new_ai_ctx({"ai_retries": 0, "max_tokens": 2222},
                            ep("gemini"))
        self._run(["p1", "p2", "p3"], sink=sink)
        self.assertTrue(self.page_limits)
        self.assertEqual(set(self.page_limits), {2222})


# ---------------------------------------------------------------------------
# 6. Concurrency (C4)
# ---------------------------------------------------------------------------
class Concurrency(PageIsolation):

    def test_pages_are_written_in_page_order_not_completion_order(self):
        """A scrambled transcript is worse than a short one."""
        self.pages = 6
        order = []
        lock = threading.Lock()

        def fake_page(endpoint, data, mime="image/png", retries=0,
                      max_tokens=None):
            self.__dict__.setdefault("page_limits", []).append(max_tokens)
            with lock:
                order.append(len(order))
                n = len(order)
            if n == 1:
                import time
                time.sleep(0.15)        # first submitted, last to finish
            return ("body-%d" % n), {"in": 1, "out": 1, "think": 0,
                                     "cache_read": 0}, 0, None

        real = M.ai_ocr_page
        M.ai_ocr_page = fake_page
        try:
            M.ai_ocr_pdf_sidecar(ep("gemini"), "x.pdf", self.sidecar,
                                 lambda m: None, lambda: None, retries=0,
                                 sink=None, concurrency=4)
        finally:
            M.ai_ocr_page = real
        labels = [b.splitlines()[0] for b in
                  Path(self.sidecar).read_text(encoding="utf-8").split("\n\n")]
        self.assertEqual(labels, ["--- Page %d ---" % i
                                  for i in range(1, 7)])

    def test_one_page_raising_does_not_take_the_file_down(self):
        text = self._run(["p1", self._refusal(), "p3", "p4", "p5"],
                         concurrency=4)
        for expected in ("p1", "p3", "p4", "p5"):
            self.assertIn(expected, text)

    def test_stop_is_honoured_with_workers_in_flight(self):
        state = {"n": 0}
        lock = threading.Lock()

        def check():
            with lock:
                state["n"] += 1
                n = state["n"]
            if n > 2:
                raise M.StopRequested()

        with self.assertRaises(M.StopRequested):
            self._run(["p1", "p2", "p3", "p4", "p5"], check=check,
                      concurrency=4)
        self.assertTrue(os.path.exists(self.sidecar))

    def test_concurrency_one_never_enters_the_pool(self):
        entered = []
        real = M._run_page_pool
        M._run_page_pool = lambda *a, **k: entered.append(True)
        try:
            self._run(["p1", "p2"], concurrency=1)
        finally:
            M._run_page_pool = real
        self.assertEqual(entered, [])


# ---------------------------------------------------------------------------
# 7. The raster clamp
# ---------------------------------------------------------------------------
class RasterClamp(unittest.TestCase):

    def test_an_ordinary_letter_page_is_clamped(self):
        """Not only a guard on oversize scans: 150 dpi puts a letter page at
        1650 px, which is 3x2 Gemini tiles where 1536 is 2x2."""
        scale = M._clamp_scale(612, 792)
        self.assertAlmostEqual(792 * scale, M.AI_OCR_MAX_DIM, places=3)

    def test_a_small_page_keeps_the_dpi_floor(self):
        scale = M._clamp_scale(200, 300)
        self.assertAlmostEqual(scale, M.AI_OCR_DPI / 72.0, places=6)

    def test_the_clamp_never_upscales(self):
        self.assertLessEqual(M._clamp_scale(2000, 3000) * 3000,
                             M.AI_OCR_MAX_DIM + 1)

    def test_the_long_edge_governs_either_orientation(self):
        self.assertAlmostEqual(M._clamp_scale(792, 612),
                               M._clamp_scale(612, 792), places=9)


# ---------------------------------------------------------------------------
# 8. Alt text: reported, never truncated
# ---------------------------------------------------------------------------
class AltTextLimit(unittest.TestCase):

    def test_the_limit_matches_the_image_module(self):
        self.assertEqual(M.AI_ALT_MAX_CHARS, 125)

    def test_a_long_draft_is_flagged_and_not_cut(self):
        long_alt = "x" * 400
        row, manual, review = {}, [], []
        M.apply_ai_results(row, {"usage": M.new_usage(), "pages": [],
                                 "alt_chars": [110, len(long_alt)]},
                           manual, review)
        self.assertEqual(row["alt_chars"], 400)
        self.assertEqual(row["alt_over"], 1)
        self.assertTrue(review)

    def test_nothing_truncates_at_the_reported_limit(self):
        long_alt = "word " * 200
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":'
                 + json.dumps(long_alt) + '}]},"finishReason":"STOP"}]}']
        with StreamPatch(lines):
            alt = M.ai_alt_text(ep("gemini"), b"i", "image/png", retries=0)
        self.assertGreater(len(alt), M.AI_ALT_MAX_CHARS)
        self.assertLessEqual(len(alt), M.AI_ALT_HARD_CAP)

    def test_the_hard_cap_is_far_above_the_reported_limit(self):
        """A cap near the old 500 would reintroduce the mid-word cut into
        /Alt that removing the truncation exists to prevent."""
        self.assertGreaterEqual(M.AI_ALT_HARD_CAP, 2000)

    def test_decorative_still_wins(self):
        lines = ['data: {"candidates":[{"content":{"parts":'
                 '[{"text":"DECORATIVE"}]},"finishReason":"STOP"}]}']
        with StreamPatch(lines):
            self.assertEqual(
                M.ai_alt_text(ep("gemini"), b"i", "image/png", retries=0), "")


# ---------------------------------------------------------------------------
# 9. Prompts
# ---------------------------------------------------------------------------
class Prompts(unittest.TestCase):

    def test_the_ocr_prompt_demands_a_coverage_declaration(self):
        self.assertIn("Uncertain:", M.OCR_PROMPT)
        self.assertIn("asserts that every legible character", M.OCR_PROMPT)

    def test_the_ocr_prompt_quarantines_inference(self):
        self.assertIn("not printed on the page", M.OCR_PROMPT)

    def test_the_ocr_prompt_keeps_the_no_text_sentinel(self):
        self.assertIn("[NO TEXT]", M.OCR_PROMPT)

    def test_the_alt_prompt_asks_for_the_shared_limit(self):
        self.assertIn("125", M.ALT_PROMPT)
        self.assertNotIn("200 characters", M.ALT_PROMPT)
        self.assertIn("DECORATIVE", M.ALT_PROMPT)


# ---------------------------------------------------------------------------
# 10. validate_start
# ---------------------------------------------------------------------------
def _model(tmp):
    path = os.path.join(tmp, "a.pdf")
    Path(path).write_bytes(b"%PDF-1.4\n")
    return [{"path": path, "rel": "a.pdf", "format": "pdf", "ctx": "",
             "article": "", "title": "", "state": "", "admin_url": ""}]


class ValidateStart(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.model = _model(self.tmp)
        self.tools = {"ocrmypdf": True, "tesseract": True,
                      "ghostscript": True, "pikepdf": True,
                      "pymupdf": True, "python-docx": True,
                      "python-pptx": True}
        self.ai = {"endpoints": [ep("gemini", name="G")], "default": "G"}

    def req(self, **kw):
        base = {"paths": [self.model[0]["path"]], "mode": "auto",
                "save": "copy", "out_dir": self.tmp, "engine": "ai",
                "endpoint": "G"}
        base.update(kw)
        return base

    def test_the_default_is_one_so_nothing_changes_unasked(self):
        msg, cfg, _ep = M.validate_start(self.req(), self.model, self.tools,
                                         self.ai)
        self.assertEqual(msg, "")
        self.assertEqual(cfg["ai_concurrency"], M.DEFAULT_AI_CONCURRENCY)

    def test_the_range_is_enforced_with_a_readable_message(self):
        for bad in (0, 5, -1):
            msg, cfg, _ep = M.validate_start(
                self.req(ai_concurrency=bad), self.model, self.tools,
                self.ai)
            self.assertIn("Concurrent AI requests", msg)
            self.assertIsNone(cfg)

    def test_the_top_of_the_range_is_accepted(self):
        msg, cfg, _ep = M.validate_start(
            self.req(ai_concurrency=M.MAX_AI_CONCURRENCY), self.model,
            self.tools, self.ai)
        self.assertEqual(msg, "")
        self.assertEqual(cfg["ai_concurrency"], M.MAX_AI_CONCURRENCY)

    def test_the_reply_limit_comes_from_the_form(self):
        msg, cfg, _ep = M.validate_start(self.req(max_tokens="2000"),
                                         self.model, self.tools, self.ai)
        self.assertEqual((msg, cfg["max_tokens"]), ("", 2000))
        msg, cfg, _ep = M.validate_start(self.req(), self.model,
                                         self.tools, self.ai)
        self.assertEqual(cfg["max_tokens"], 8000)
        for bad in ("", "12", "x"):
            msg, cfg, _ep = M.validate_start(self.req(max_tokens=bad),
                                             self.model, self.tools, self.ai)
            self.assertIn("Reply limit (output tokens)", msg, bad)
            self.assertIsNone(cfg)

    def test_a_blank_output_folder_is_refused_by_name(self):
        msg, cfg, _ep = M.validate_start(self.req(out_dir=""), self.model,
                                         self.tools, self.ai)
        self.assertIn("\u201cOutput folder\u201d field is empty", msg)
        self.assertIsNone(cfg)

    def test_the_page_sends_the_reply_limit(self):
        """SOURCE check, said so: the start body is assembled inside a click
        handler that needs the whole page to run. The field must exist, be
        enabled with the endpoint like the other AI settings, and be sent
        as typed so a blank one is named by the server."""
        page = M.build_page({"branding": {}})
        page = page.decode("utf-8") if isinstance(page, bytes) else page
        self.assertIn('id="aimaxtok"', page)
        self.assertIn("aimaxtok.disabled=!has;", page)
        self.assertIn("max_tokens:aimaxtok.value.trim(),", page)

    def test_it_is_still_a_pure_function(self):
        before = json.dumps(self.ai, sort_keys=True)
        M.validate_start(self.req(), self.model, self.tools, self.ai)
        self.assertEqual(json.dumps(self.ai, sort_keys=True), before)


# ---------------------------------------------------------------------------
# 11. Report shape
# ---------------------------------------------------------------------------
def _row(**kw):
    row = dict((k, "") for k in (
        "file", "format", "ctx", "article", "title", "state", "pages",
        "text_before", "text_after", "ocr", "tagged", "doc_title",
        "language", "images", "alt_missing", "accessibility", "next",
        "output", "status", "time", "admin_url"))
    row.update({"order": 1, "alt_drafted": 0, "in_tok": 975, "out_tok": 1000,
                "think_tok": 400, "cache_tok": 0, "ai_pages": 5,
                "alt_chars": 118, "alt_over": "",
                "flags": "SHORT PAGE p3"})
    row.update(kw)
    return row


class ReportShape(unittest.TestCase):

    def test_headers_widths_and_row_values_agree(self):
        """Nothing in the module ties the three together — _finish_sheet's
        zip truncates in silence — so this is the guard."""
        values = M._row_values(_row())
        self.assertEqual(len(values), len(M.REPORT_HEADERS))
        self.assertEqual(len(M.REPORT_WIDTHS), len(M.REPORT_HEADERS))

    def test_the_admin_url_hyperlink_column_did_not_move(self):
        self.assertEqual(M.REPORT_HEADERS[M.REPORT_LINK_COLS[0] - 1],
                         "Admin Record URL")

    def test_the_new_columns_are_appended_after_it(self):
        for name in ("In Tok", "Out Tok", "Think Tok", "Cached Tok",
                     "AI Pages Sent", "Alt Over Limit", "Flags"):
            self.assertGreater(M.REPORT_HEADERS.index(name),
                               M.REPORT_LINK_COLS[0] - 1)

    def test_the_1_13_columns_follow_the_served_model(self):
        """Appended, so every earlier column keeps its number. The AI Gate
        column, between Rule Failures and Detector Findings, went with the
        gate (1.16.0)."""
        served = M.REPORT_HEADERS.index("Served Model")
        self.assertEqual(M.REPORT_HEADERS[served + 1:served + 6],
                         ["AI Pages Transcribed", "Page Scans",
                          "Checked By", "Rule Failures",
                          "Detector Findings"])

    def test_a_zero_token_count_renders_blank_not_zero(self):
        """An unreported figure must not read as a measured nought."""
        values = M._row_values(_row(in_tok=0, out_tok=0, think_tok=0))
        self.assertEqual(values[M.REPORT_HEADERS.index("In Tok")], "")

    def test_a_real_workbook_round_trips(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl not installed")
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "r.xlsx")
        M.write_report(path, [M._row_values(_row())],
                       [("Run", "now"), ("Total output tokens", "1,000")],
                       "0F2B5B", extra_note=M.AI_REVIEW_NOTE)
        book = openpyxl.load_workbook(path)
        sheet = book["Files"]
        self.assertEqual([c.value for c in sheet[1]], M.REPORT_HEADERS)
        self.assertEqual(sheet.cell(
            row=2, column=M.REPORT_HEADERS.index("Flags") + 1).value,
            "SHORT PAGE p3")
        summary = "\n".join(
            str(r[0].value) for r in book["Summary"].iter_rows())
        self.assertIn("Out Tok includes Think Tok", summary)


# ---------------------------------------------------------------------------
# 12. Client drift — unchanged, and it must stay that way
# ---------------------------------------------------------------------------
class ClientDrift(unittest.TestCase):

    def test_the_client_is_1_6_the_served_model(self):
        self.assertEqual(M.AI_CLIENT_VERSION, "1.6")

    def test_both_modules_judge_a_reply_limit_the_same_way(self):
        for raw in (None, "", " ", "x", "63", 64, "8000", 32000, "32001",
                    "1.5", -1):
            self.assertEqual(M.parse_reply_limit(raw),
                             IMG.parse_reply_limit(raw), repr(raw))
        self.assertEqual(M.AI_CLIENT_VERSION, IMG.AI_CLIENT_VERSION)

    def test_the_usage_normaliser_is_still_shared(self):
        for kind, payload in (
                ("gemini", {"candidatesTokenCount": 5,
                            "thoughtsTokenCount": 9}),
                ("anthropic", {"input_tokens": 5, "output_tokens": 6}),
                ("openai", None)):
            self.assertEqual(M.normalize_usage(kind, payload),
                             IMG.normalize_usage(kind, payload))

    def test_a_named_early_stop_is_still_refused_and_not_retried(self):
        lines = ['data: {"candidates":[{"content":{"parts":[{"text":"x"}]},'
                 '"finishReason":"MAX_TOKENS"}]}']
        slept = []
        with StreamPatch(lines):
            with self.assertRaises(M.AIError):
                M.ai_generate_with_retry(ep("gemini"), "p", b"i",
                                         "image/png", 4, slept.append,
                                         lambda m: None)
        self.assertEqual(slept, [])

    def test_the_refusal_reason_is_readable_back_off_the_error(self):
        try:
            with StreamPatch(['data: {"candidates":[{"content":{"parts":'
                              '[{"text":"x"}]},'
                              '"finishReason":"RECITATION"}]}']):
                M.ai_generate(ep("gemini"), "p", b"i")
        except M.AIError as err:
            self.assertEqual(M.refusal_reason(err), "recitation")
        else:
            self.fail("expected an AIError")

    def test_a_transport_error_has_no_named_reason(self):
        self.assertIsNone(M.refusal_reason(M.AIError("connection reset")))

    def test_pricing_never_came_back(self):
        for mod in (M, IMG):
            self.assertFalse(hasattr(mod, "endpoint_cost"))
            self.assertFalse(hasattr(mod, "CACHE_READ_RATE"))


# ---------------------------------------------------------------------------
# 1.11.0 / client 1.6 — the served model through an OCR run
# ---------------------------------------------------------------------------
class ServedModelInTheRun(unittest.TestCase):
    """process_worker with the REAL process_one, image path, ai_ocr_page and
    client; only the image bytes and the workbook write are stubbed. The
    request names gemini-3.7-flash; the stream says gemini-3.8-flash."""

    def test_the_redirect_reaches_the_row_and_the_summary(self):
        tmp = tempfile.mkdtemp()
        img = os.path.join(tmp, "a.jpg")
        Path(img).write_bytes(b"x")
        entry = {"path": img, "rel": "a.jpg", "format": "image", "ctx": "",
                 "article": "", "title": "", "state": "", "admin_url": ""}
        body = {"candidates": [{"content": {"parts": [
            {"text": "Some text\nUncertain: None."}]},
            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5,
                              "candidatesTokenCount": 3},
            "modelVersion": "gemini-3.8-flash"}
        written = {}

        def capture(path, rows, pairs, rgb, extra_note=(), **kw):
            written["rows"], written["pairs"] = rows, dict(pairs)
        said = []
        real = (M._image_send_bytes, M.write_report, M.log)
        M._image_send_bytes = lambda p: (b"img", "image/png")
        M.write_report = capture
        M.log = lambda m, *a: said.append(str(m))
        try:
            cfg = {"entries": [entry], "out_dir": tmp, "source": "test",
                   "mode": "auto", "save": "copy", "engine": "ai",
                   "ai_alt": False, "ai_retries": 0, "suffix": "_ocr",
                   "max_tokens": 8000}
            with StreamPatch(["data: " + json.dumps(body)]):
                M.process_worker({"branding": {}}, cfg,
                                 ep("gemini", model="gemini-3.7-flash"))
        finally:
            M._image_send_bytes, M.write_report, M.log = real
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIn("rows", written, "\n".join(said[-8:]))
        row = written["rows"][0]
        self.assertEqual(row[M.REPORT_HEADERS.index("Served Model")],
                         "gemini-3.8-flash", "\n".join(said[-8:]))
        note = ("Requested gemini-3.7-flash, but the provider says "
                "gemini-3.8-flash answered.")
        self.assertEqual(written["pairs"]["Model requested"],
                         "gemini-3.7-flash")
        self.assertEqual(written["pairs"]["Model served"], note)
        self.assertIn("Model: " + note, said)

    def test_add_usage_merges_the_model_and_sums_the_counts(self):
        sink = {}
        M.add_usage(sink, {"in": 1, "out": 2, "model": "a"})
        M.add_usage(sink, {"in": 1, "out": 2, "model": "b"})
        M.add_usage(sink, {"in": 1, "out": 2})
        self.assertEqual(sink["usage"], {"in": 3, "out": 6, "think": 0,
                                         "cache_read": 0, "model": "a, b"})

    def test_a_run_with_no_billed_request_says_so(self):
        self.assertEqual(M.run_served_note([{"in_tok": 0, "out_tok": 0}],
                                           {"model": "m"}),
                         "No AI request was billed in this run.")



# ---------------------------------------------------------------------------
# 1.13.0 — what the report says is measured
# ---------------------------------------------------------------------------
try:
    import pikepdf as _pikepdf
except ImportError:
    _pikepdf = None
try:
    import fitz as _real_fitz      # noqa: F401
    _HAVE_FITZ = True
except ImportError:
    _HAVE_FITZ = False
try:
    import docx as _docx           # noqa: F401
    import pptx as _pptx           # noqa: F401
    _HAVE_OFFICE = True
except ImportError:
    _HAVE_OFFICE = False

# Said aloud by unittest as a skip, never passed in silence. CI's second OCR
# step installs these and runs this file again.
needs_pikepdf = unittest.skipUnless(
    _pikepdf is not None, "pikepdf is not installed")
needs_pdf = unittest.skipUnless(
    _pikepdf is not None and _HAVE_FITZ,
    "pikepdf and pymupdf are not installed")
# Part D3's reading order needs a PyMuPDF that reads a page's structure
# with its layout; CI's Python 3.9 gets one that does not. The tests that
# need it say so and skip; StructureTextMissing runs everywhere.
needs_structure = unittest.skipUnless(
    _pikepdf is not None and _HAVE_FITZ and M.structure_text_supported(),
    "this PyMuPDF does not read a page's structure with its layout")
needs_office = unittest.skipUnless(
    _HAVE_OFFICE, "python-docx and python-pptx are not installed")

REAL_VERAPDF_UA1 = '{"report":{"buildInformation":{"releaseDetails":[{"id":"core","version":"1.30.3","buildDate":0},{"id":"validation-model","version":"1.30.3","buildDate":0},{"id":"apps","version":"1.30.3","buildDate":0}]},"jobs":[{"itemDetails":{"name":"tagged_lo.pdf","size":23025},"validationResult":[{"details":{"passedRules":104,"failedRules":2,"passedChecks":444,"failedChecks":2,"tags":["metadata","figure","alt-text","structure"],"ruleSummaries":[{"ruleStatus":"FAILED","specification":"ISO 14289-1:2014","clause":"5","testNumber":1,"status":"failed","failedChecks":1,"tags":["metadata"],"description":"The PDF/UA version and conformance level of a file shall be specified using the PDF/UA Identification extension schema","object":"MainXMPPackage","test":"containsPDFUAIdentification == true","checks":[{"status":"failed","context":"root/document[0]/metadata[0](39 0 obj PDMetadata)/XMPPackage[0]","errorMessage":"The document metadata stream doesn\'t contain PDF/UA Identification Schema","errorArguments":[]}]},{"ruleStatus":"FAILED","specification":"ISO 14289-1:2014","clause":"7.3","testNumber":1,"status":"failed","failedChecks":1,"tags":["figure","alt-text","structure"],"description":"Figure tags shall include an alternative representation or replacement text that represents the contents marked with the Figure tag as noted in ISO 32000-1:2008, 14.7.2, Table 323","object":"SEFigure","test":"(Alt != null && Alt != \'\') || ActualText != null","checks":[{"status":"failed","context":"root/document[0]/StructTreeRoot[0](40 0 obj PDStructTreeRoot)/K[0](4 0 obj SEDocument Document)/K[3](10 0 obj SEP Standard)/K[0](11 0 obj SEFigure Figure)","errorMessage":"Figure structure element neither has an alternate description nor a replacement text","errorArguments":[]}]}]},"jobEndStatus":"normal","profileName":"PDF/UA-1 validation profile","statement":"PDF file is not compliant with Validation Profile requirements.","compliant":false}],"processingTime":{"start":0,"finish":0,"duration":"00:00:00.123","difference":123}}],"batchSummary":{"duration":{"start":0,"finish":0,"duration":"00:00:00.161","difference":161},"totalJobs":1,"outOfMemory":0,"veraExceptions":0,"multiJob":false,"failedEncryptedJobs":0,"failedParsingJobs":0,"validationSummary":{"nonCompliantPdfaCount":1,"compliantPdfaCount":0,"failedJobCount":0,"totalJobCount":1,"successfulJobCount":1},"featuresSummary":{"failedJobCount":0,"totalJobCount":0,"successfulJobCount":0},"repairSummary":{"failedJobCount":0,"totalJobCount":0,"successfulJobCount":0}}}}'

def _png(w=4, h=4):
    """A valid grayscale PNG, built without Pillow."""
    import struct
    import zlib

    def chunk(kind, body):
        return (struct.pack(">I", len(body)) + kind + body
                + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF))
    raw = b"".join(b"\x00" + b"\x80" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _font(pdf):
    P = _pikepdf
    return pdf.make_indirect(P.Dictionary(
        Type=P.Name.Font, Subtype=P.Name.Type1, BaseFont=P.Name.Helvetica))


def _image(pdf, w=8, h=8):
    P = _pikepdf
    img = P.Stream(pdf, b"\x80" * (w * h))
    img.Type = P.Name.XObject
    img.Subtype = P.Name.Image
    img.Width, img.Height = w, h
    img.ColorSpace = P.Name.DeviceGray
    img.BitsPerComponent = 8
    return pdf.make_indirect(img)


TEXT = b"BT /F1 12 Tf 72 720 Td (Findings) Tj ET"
SMALL_FIGURE = b"q 100 0 0 80 72 500 cm /Im0 Do Q"
FULL_PAGE_SCAN = b"q 612 0 0 792 0 0 cm /Scan Do Q"


def _plain_pdf(path, content=TEXT + b"\n" + SMALL_FIGURE, images=("Im0",),
               marked=False):
    """An untagged page: text and the named images, drawn by `content`."""
    P = _pikepdf
    pdf = P.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    xobj = P.Dictionary()
    for name in images:
        xobj[P.Name("/" + name)] = _image(pdf)
    page.Resources = P.Dictionary(Font=P.Dictionary(F1=_font(pdf)),
                                  XObject=xobj)
    page.Contents = pdf.make_stream(content)
    if marked:
        pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.save(path)
    return path


def _tagged_pdf(path, alts=("Bar chart", None), th=False, mark=True,
                second_untagged=False, orphan=False, empty=False):
    """A tagged page shaped like a word processor's export: a heading
    reached through the RoleMap, Figures with and without /Alt, a table
    whose cell is marked by an MCR dictionary, and MCIDs given both as
    integers and in arrays."""
    P = _pikepdf
    pdf = P.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = _font(pdf)
    page.Resources = P.Dictionary(Font=P.Dictionary(F1=font),
                                  XObject=P.Dictionary(Im0=_image(pdf)))
    parts = [b"/Heading1 <</MCID 0>> BDC " + TEXT + b" EMC"]
    mcid = 1
    for _alt in alts:
        parts.append(b"/Figure <</MCID %d>> BDC " % mcid + SMALL_FIGURE
                     + b" EMC")
        mcid += 1
    parts.append(b"/TD <</MCID %d>> BDC BT /F1 10 Tf 72 400 Td (2026) Tj "
                 b"ET EMC" % mcid)
    page.Contents = pdf.make_stream(b"\n".join(parts))
    page.StructParents = 0
    pg = page.obj
    tree = pdf.make_indirect(P.Dictionary(
        Type=P.Name.StructTreeRoot,
        RoleMap=P.Dictionary(Heading1=P.Name.H1)))
    if not empty:
        doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                             S=P.Name.Document, P=tree))
        kids = [pdf.make_indirect(P.Dictionary(
            Type=P.Name.StructElem, S=P.Name("/Heading1"), P=doc, Pg=pg,
            K=0))]
        for i, alt in enumerate(alts, 1):
            fig = P.Dictionary(Type=P.Name.StructElem, S=P.Name.Figure,
                               P=doc, Pg=pg, K=P.Array([i]))
            if alt:
                fig.Alt = P.String(alt)
            kids.append(pdf.make_indirect(fig))
        cell = pdf.make_indirect(P.Dictionary(
            Type=P.Name.StructElem, S=P.Name("/TH" if th else "/TD"),
            K=P.Dictionary(Type=P.Name.MCR, MCID=mcid, Pg=pg)))
        row = pdf.make_indirect(P.Dictionary(
            Type=P.Name.StructElem, S=P.Name.TR, K=P.Array([cell])))
        kids.append(pdf.make_indirect(P.Dictionary(
            Type=P.Name.StructElem, S=P.Name.Table, P=doc,
            K=P.Array([row]))))
        if orphan:
            kids.append(pdf.make_indirect(P.Dictionary(
                Type=P.Name.StructElem, S=P.Name.P, P=doc, Pg=pg, K=99)))
        doc.K = P.Array(kids)
        tree.K = doc
    pdf.Root.StructTreeRoot = tree
    if mark:
        pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    if second_untagged:
        p2 = pdf.add_blank_page(page_size=(612, 792))
        p2.Resources = P.Dictionary(Font=P.Dictionary(F1=font))
        p2.Contents = pdf.make_stream(TEXT)
    pdf.Root.Lang = P.String("en-US")
    pdf.docinfo["/Title"] = "Fixture"
    pdf.save(path)
    return path


def _scan_pdf(path, pages=1, with_text=True):
    """Page scans shaped like ocrmypdf's output: the scan drawn over the
    whole page and, with text, an invisible text layer in a Form XObject
    named OCR-*."""
    P = _pikepdf
    pdf = P.new()
    font = _font(pdf)
    for _ in range(pages):
        page = pdf.add_blank_page(page_size=(612, 792))
        xobj = P.Dictionary(Scan=_image(pdf, 16, 16))
        content = FULL_PAGE_SCAN
        if with_text:
            form = P.Stream(pdf, b"BT 3 Tr /F1 12 Tf 72 720 Td "
                                 b"(Scanned words) Tj ET")
            form.Type = P.Name.XObject
            form.Subtype = P.Name.Form
            form.BBox = P.Array([0, 0, 612, 792])
            form.Resources = P.Dictionary(Font=P.Dictionary(F1=font))
            xobj[P.Name("/OCR-fixture")] = pdf.make_indirect(form)
            content += b"\nq /OCR-fixture Do Q"
        page.Resources = P.Dictionary(XObject=xobj)
        page.Contents = pdf.make_stream(content)
    pdf.save(path)
    return path


def _cfg(mode, out, **kw):
    cfg = {"mode": mode, "save": "copy", "out_dir": out, "suffix": "",
           "tag": True, "deskew": False, "langs": "eng", "jobs": 1,
           "doc_lang": "en-US", "set_title": True, "image_out": "pdf",
           "engine": "local", "ai_alt": False, "ai_retries": 0,
           "ai_concurrency": 1, "max_tokens": 8000, "endpoint": "",
           "confirm": False}
    cfg.update(kw)
    return cfg


class _Quiet(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._log = M.log
        self.said = []
        M.log = lambda m, *a: self.said.append(str(m))

    def tearDown(self):
        M.log = self._log
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def p(self, name):
        return os.path.join(self.tmp, name)

    def one(self, path, mode="evaluate", ep_=None, **kw):
        run = os.path.join(self.tmp, "run")
        os.makedirs(run, exist_ok=True)
        return M.process_one(M._entry(path, os.path.basename(path)), 1,
                             _cfg(mode, run, **kw), ep_, run)


@needs_pikepdf
class StructureWalk(_Quiet):
    """pdf_structure() and tag_verdict(): Tagged was the presence of a
    StructTreeRoot, and every one of these read "Yes"."""

    def walk(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)

    def test_a_tagged_file_counts_figures_tables_and_headings(self):
        s = self.walk(_tagged_pdf(self.p("t.pdf")))
        self.assertEqual((s["figures"], s["figures_alt"]), (2, 1))
        self.assertEqual((s["tables"], s["tables_th"]), (1, 0))
        self.assertEqual(s["headings"], 1)       # through the RoleMap
        self.assertEqual(s["elements"], 7)
        self.assertEqual((s["untagged_pages"], s["orphans"]), (0, 0))
        self.assertEqual(M.tag_verdict(s), ("Yes", []))

    def test_a_header_cell_is_found_inside_its_table(self):
        s = self.walk(_tagged_pdf(self.p("t.pdf"), th=True))
        self.assertEqual((s["tables"], s["tables_th"]), (1, 1))

    def test_an_empty_tree_is_not_tagged(self):
        s = self.walk(_tagged_pdf(self.p("t.pdf"), empty=True))
        self.assertEqual(M.tag_verdict(s)[0], "Empty tree")

    def test_an_untagged_page_makes_it_incomplete(self):
        s = self.walk(_tagged_pdf(self.p("t.pdf"), second_untagged=True))
        self.assertEqual(M.tag_verdict(s)[0], "Incomplete — untagged "
                         "content on 1 of 2 page(s)")

    def test_a_tag_pointing_at_nothing_is_an_orphan(self):
        s = self.walk(_tagged_pdf(self.p("t.pdf"), orphan=True))
        self.assertEqual(s["orphans"], 1)
        self.assertIn("1 tag(s) point at content", M.tag_verdict(s)[0])

    def test_markinfo_missing_is_named(self):
        s = self.walk(_tagged_pdf(self.p("t.pdf"), mark=False))
        self.assertEqual(M.tag_verdict(s)[0],
                         "Incomplete — MarkInfo is not set")

    def test_marked_but_without_a_tree_is_no(self):
        s = self.walk(_plain_pdf(self.p("u.pdf"), marked=True))
        self.assertEqual(M.tag_verdict(s)[0],
                         "No (marked as tagged, but no structure tree)")

    def test_content_in_an_artifact_is_not_untagged(self):
        path = _tagged_pdf(self.p("t.pdf"))
        with _pikepdf.open(path, allow_overwriting_input=True) as pdf:
            page = pdf.pages[0]
            page.Contents = pdf.make_stream(
                page.Contents.read_bytes()
                + b"\n/Artifact BMC " + SMALL_FIGURE + b" EMC")
            pdf.save(path)
        self.assertEqual(self.walk(path)["untagged_pages"], 0)


@needs_pdf
class PdfEvaluation(_Quiet):

    def test_a_tagged_file_missing_alt_does_not_meet_checks(self):
        row = self.one(_tagged_pdf(self.p("t.pdf")))
        self.assertEqual(row["tagged"], "Yes")
        self.assertEqual(row["alt_missing"], 1)
        self.assertEqual(row["accessibility"], M.STATUS_MANUAL)
        self.assertIn("Add alt text for 1 figure(s)", row["next"])
        self.assertIn("1 table(s) have no header cells", row["next"])

    def test_a_page_scan_is_not_counted_as_missing_alt(self):
        row = self.one(_scan_pdf(self.p("s.pdf"), with_text=False))
        self.assertEqual((row["images"], row["scan_pages"]), (1, 1))
        self.assertEqual(row["alt_missing"], 0)
        self.assertIn("Run OCR (1 page(s) without text)", row["next"])

    def test_a_small_image_on_an_untagged_page_still_needs_alt(self):
        row = self.one(_plain_pdf(self.p("u.pdf")))
        self.assertEqual((row["tagged"], row["alt_missing"]), ("No", 1))
        self.assertEqual(row["scan_pages"], 0)

    def test_alt_missing_is_counted_not_read_from_the_steps(self):
        """The regex is gone: a count survives a reworded step."""
        import ast
        src = Path(M.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "process_one":
                body = ast.dump(node)
                self.assertNotIn("Add alt text for", body)
                self.assertNotIn("'search'", body)


@needs_pdf
class Tagger(_Quiet):
    """tag_pdf() on its own: what a screen reader following the tags gets."""

    def structure(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)

    def test_a_scan_with_a_text_layer_is_an_artifact_and_its_text_a_p(self):
        path = _scan_pdf(self.p("s.pdf"))
        res = M.tag_pdf(path, "en-US", "Scan")
        self.assertEqual((res["scans"], res["figures"], res["p"]), (1, 0, 1))
        s = self.structure(path)
        self.assertEqual((s["figures"], s["untagged_pages"]), (0, 0))
        self.assertEqual(M.tag_verdict(s)[0], "Yes")

    def test_a_scan_with_no_text_is_left_alone(self):
        path = _scan_pdf(self.p("s.pdf"), with_text=False)
        res = M.tag_pdf(path, "en-US", "Scan")
        self.assertEqual((res["tagged"], res["figures"]), (False, 0))
        self.assertFalse(self.structure(path)["tree"])

    def test_a_decorative_reply_makes_an_artifact(self):
        path = _plain_pdf(self.p("u.pdf"))
        res = M.tag_pdf(path, "en-US", "T", alt_fn=lambda pno, name: "")
        self.assertEqual((res["decorative"], res["figures"]), (1, 0))
        s = self.structure(path)
        self.assertEqual((s["figures"], s["untagged_pages"]), (0, 0))

    def test_a_drafted_alt_lands_on_its_figure(self):
        path = _plain_pdf(self.p("u.pdf"))
        res = M.tag_pdf(path, "en-US", "T",
                        alt_fn=lambda pno, name: "Bar chart")
        self.assertEqual((res["figures"], res["alts"]), (1, 1))
        self.assertEqual(self.structure(path)["figures_alt"], 1)

    def test_auto_tag_off_sets_metadata_only(self):
        """1.12.0 tagged the file anyway whenever a title or a language was
        being set."""
        path = _plain_pdf(self.p("u.pdf"))
        res = M.tag_pdf(path, "en-US", "A title", tag=False)
        self.assertTrue(res["title_set"])
        self.assertFalse(res["tagged"])
        self.assertFalse(self.structure(path)["tree"])

    def test_an_empty_tree_is_replaced(self):
        path = _tagged_pdf(self.p("t.pdf"), empty=True)
        res = M.tag_pdf(path, "en-US", "T")
        self.assertTrue(res["tagged"])
        self.assertEqual(M.tag_verdict(self.structure(path))[0], "Yes")

    def test_a_tree_with_elements_is_kept(self):
        path = _tagged_pdf(self.p("t.pdf"))
        before = self.structure(path)
        res = M.tag_pdf(path, "en-US", "T")
        self.assertTrue(res["already"])
        self.assertEqual(self.structure(path), before)

    def test_a_draft_is_asked_only_for_images_the_page_draws(self):
        path = _plain_pdf(self.p("u.pdf"), images=("Im0", "Unused"))
        asked = []
        M.tag_pdf(path, "en-US", "T",
                  alt_fn=lambda pno, name: asked.append(name) or "x")
        self.assertEqual(asked, ["/Im0"])


@needs_pdf
class ProcessModes(_Quiet):

    def _tagged_with_a_scan_page(self):
        """A tagged file whose second page is a scan with no text."""
        path = _tagged_pdf(self.p("t.pdf"))
        P = _pikepdf
        with P.open(path, allow_overwriting_input=True) as pdf:
            page = pdf.add_blank_page(page_size=(612, 792))
            page.Resources = P.Dictionary(XObject=P.Dictionary(
                Scan=_image(pdf, 16, 16)))
            page.Contents = pdf.make_stream(FULL_PAGE_SCAN)
            pdf.save(path)
        return path

    def test_a_tagged_pdf_is_never_ocrd(self):
        real = M.run_ocrmypdf

        def refuse(*a, **k):
            raise AssertionError("ocrmypdf was run on a tagged PDF")
        M.run_ocrmypdf = refuse
        try:
            for mode in ("auto", "force"):
                row = self.one(self._tagged_with_a_scan_page(), mode)
                self.assertEqual(row["ocr"], "Skipped (tagged PDF)", mode)
                self.assertIn("1 page(s) without text in a tagged PDF",
                              row["next"], mode)
        finally:
            M.run_ocrmypdf = real

    def test_tagged_is_read_from_the_output(self):
        row = self.one(_plain_pdf(self.p("u.pdf")), "auto")
        self.assertEqual(row["tagged"], "Yes (heuristic)")
        row = self.one(_plain_pdf(self.p("v.pdf")), "auto", tag=False)
        self.assertEqual(row["tagged"], "No")
        self.assertIn("Untagged — rerun with Auto-tag on", row["next"])

    def test_a_stop_part_way_through_a_pdf_keeps_its_row(self):
        path = _scan_pdf(self.p("s.pdf"), pages=2, with_text=False)
        body = {"candidates": [{"content": {"parts": [
            {"text": "Some text\nUncertain: None."}]},
            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5,
                              "candidatesTokenCount": 3}}
        captured = {}
        real = (M.write_report, M._raster_bytes, M.urllib.request.urlopen)

        def answer_then_stop(req, timeout=None):
            M.STOP_EVENT.set()
            return FakeResponse(("data: " + json.dumps(body) + "\n")
                                .encode("utf-8"))
        M.write_report = (lambda path_, rows, pairs, rgb, extra_note=(), **kw:
                          captured.update(rows=rows, pairs=dict(pairs)))
        M._raster_bytes = lambda pg: (b"img", "image/png")
        M.urllib.request.urlopen = answer_then_stop
        try:
            cfg = _cfg("auto", self.tmp, engine="ai",
                       entries=[M._entry(path, "s.pdf")], source="test")
            M.process_worker({"branding": {}}, cfg, ep("gemini"))
        finally:
            M.write_report, M._raster_bytes, M.urllib.request.urlopen = real
            M.STOP_EVENT.clear()
        row = captured["rows"][0]
        col = M.REPORT_HEADERS.index
        self.assertEqual(row[col("Status")], "Stopped part-way")
        self.assertEqual(row[col("AI Pages Sent")], 1)
        self.assertIn("1 of the 1 page(s) sent", row[col("Next Steps")])
        self.assertTrue(row[col("Output File")].endswith("_ai_text.txt"))
        self.assertNotIn("Stopped before any file was processed.",
                         self.said)


@needs_office
class OfficeDecorative(_Quiet):
    """Word and PowerPoint mark a picture decorative with an extension, not
    with its alt text."""

    def _docx(self):
        import docx
        d = docx.Document()
        d.add_picture(io.BytesIO(_png()))
        path = self.p("d.docx")
        d.save(path)
        return path

    def _pr(self, path):
        import docx
        return list(M.iter_docx_images(docx.Document(path)))[0][0]

    def test_a_decorative_picture_is_not_missing_alt(self):
        import docx
        path = self._docx()
        self.assertEqual(M.eval_docx(path)["alt_missing"], 1)
        d = docx.Document(path)
        pr = list(M.iter_docx_images(d))[0][0]
        M.mark_decorative(pr)
        d.save(path)
        self.assertTrue(M.is_decorative(self._pr(path)))
        self.assertEqual(M.eval_docx(path)["alt_missing"], 0)

    def test_a_decorative_reply_is_marked_the_way_word_marks_it(self):
        path = self._docx()
        real = M._draft_alt
        M._draft_alt = lambda ctx, part, log_fn: ""
        try:
            res = M.process_docx(path, path, "", {"ep": object()},
                                 lambda m: None)
        finally:
            M._draft_alt = real
        self.assertEqual((res["decorative"], res["alt_drafted"],
                          res["alt_missing"]), (1, 0, 0))
        pr = self._pr(path)
        self.assertTrue(M.is_decorative(pr))
        self.assertFalse(pr.get("descr"))

    def test_a_pptx_picture_named_after_its_file_needs_alt(self):
        import pptx
        from pptx.util import Inches
        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_picture(io.BytesIO(_png()), Inches(1), Inches(1))
        path = self.p("p.pptx")
        prs.save(path)
        self.assertEqual(M.eval_pptx(path)["alt_missing"], 1)


class _ImageRuns(object):
    """process_worker over image entries with a scripted endpoint: the
    real process_one, image path, client and report rows; only the image
    bytes and the workbook write are stubbed."""

    def run_images(self, replies, **kw):
        tmp = tempfile.mkdtemp()
        entries = []
        for i in range(kw.pop("files", len(replies))):
            img = os.path.join(tmp, "p{}.jpg".format(i))
            Path(img).write_bytes(b"x")
            entries.append(M._entry(img, "p{}.jpg".format(i), kw.pop(
                "meta", None)))
        script = list(replies)
        calls = []

        def fake(req, timeout=None):
            calls.append(1)
            step = script.pop(0)
            if isinstance(step, Exception):
                raise step
            if callable(step):
                return step()
            return FakeResponse(("data: " + json.dumps(step) + "\n")
                                .encode("utf-8"))
        written, said = {}, []
        real = (M._image_send_bytes, M.write_report, M.log,
                M.urllib.request.urlopen)
        M._image_send_bytes = lambda p: (b"img", "image/png")
        M.write_report = (lambda path, rows, pairs, rgb, extra_note=(), **kw:
                          written.update(rows=rows, pairs=dict(pairs)))
        M.log = lambda m, *a: said.append(str(m))
        M.urllib.request.urlopen = fake
        try:
            cfg = {"entries": entries, "out_dir": tmp, "source": "test",
                   "mode": kw.get("mode", "auto"), "save": "copy",
                   "engine": "ai",
                   "ai_alt": kw.get("ai_alt", False),
                   "ai_retries": kw.get("retries", 0),
                   "suffix": "", "max_tokens": 8000}
            M.process_worker({"branding": {}}, cfg, ep("gemini"))
        finally:
            (M._image_send_bytes, M.write_report, M.log,
             M.urllib.request.urlopen) = real
            M.STOP_EVENT.clear()
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)
        return written, said, calls

    OK = {"candidates": [{"content": {"parts": [
        {"text": "Words\nUncertain: None."}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3}}
    CUT = {"candidates": [{"content": {"parts": [{"text": "Wor"}]},
                           "finishReason": "MAX_TOKENS"}],
           "usageMetadata": {"promptTokenCount": 5,
                             "candidatesTokenCount": 8000}}

class AIPagesSentAndTranscribed(_ImageRuns, unittest.TestCase):

    def test_sent_and_transcribed_are_counted_apart(self):
        row, manual, review = {}, [], []
        ctx = {"usage": M.new_usage(),
               "pages": [page(1, 900), page(2, 0, refused="max_tokens"),
                         page(3, 0, refused=M.REQUEST_FAILED)]}
        M.apply_ai_results(row, ctx, manual, review)
        self.assertEqual((row["ai_pages"], row["ai_pages_ok"]), (3, 1))
        joined = " | ".join(manual)
        self.assertIn("1 page(s) were not transcribed — the model stopped "
                      "and named a reason", joined)
        self.assertIn("1 page(s) were not transcribed — the request failed "
                      "and no reply came back", joined)

    def test_a_failed_request_is_not_called_a_model_stop(self):
        text = M._page_placeholder(M.REQUEST_FAILED)
        self.assertNotIn("model stopped", text)
        self.assertIn("the request for this page failed", text)
        self.assertIn("the model stopped for 'max_tokens'",
                      M._page_placeholder("max_tokens"))

    def test_the_note_says_refused_pages_are_in_the_totals(self):
        note = "\n".join(M.AI_REVIEW_NOTE)
        self.assertNotIn("EXCLUDE", note)
        self.assertIn("Token totals include what the provider reported "
                      "for refused pages", note)

    def test_the_summary_counts_through_the_worker(self):
        written, _said, _calls = self.run_images(
            [self.OK, self.CUT, ConnectionResetError("reset by peer")])
        pairs = written["pairs"]
        self.assertEqual(pairs["AI pages sent"], 3)
        self.assertEqual(pairs["AI pages transcribed"], 1)
        self.assertEqual(pairs["Pages not transcribed"],
                         "1 (the model stopped and named a reason) · 1 "
                         "(the request failed with no reply)")
        col = M.REPORT_HEADERS.index("AI Pages Transcribed")
        # A measured nought is shown, not blanked.
        self.assertEqual([r[col] for r in written["rows"]], [1, 0, 0])
        self.assertEqual(pairs["Total output tokens"], "8,003")


class StopPartWay(_ImageRuns, unittest.TestCase):
    """A Stop during a file. Before 1.13.0 the file vanished from the
    report, and a Stop during the only file wrote no report at all."""

    def test_a_stop_during_the_only_file_still_writes_its_row(self):
        def drop_then_stop():
            M.STOP_EVENT.set()          # the backoff wait sees it at once
            raise ConnectionResetError("reset by peer")
        written, said, calls = self.run_images([drop_then_stop], retries=1)
        self.assertEqual(len(calls), 1)
        rows = written["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][M.REPORT_HEADERS.index("Status")],
                         "Stopped part-way")
        self.assertNotIn("Stopped before any file was processed.", said)
        with M.LOCK:
            summary = M.STATE.get("summary", "")
        self.assertIn("0 of 1 file(s) done, 1 stopped part-way", summary)

    def test_a_stop_in_file_two_keeps_file_two(self):
        def drop_then_stop():
            M.STOP_EVENT.set()
            raise ConnectionResetError("reset by peer")
        written, _said, _calls = self.run_images([self.OK, drop_then_stop],
                                                 retries=1)
        statuses = [r[M.REPORT_HEADERS.index("Status")]
                    for r in written["rows"]]
        self.assertEqual(statuses, ["Processed", "Stopped part-way"])


class ImageAltMissing(_ImageRuns, unittest.TestCase):
    """A bare image: Alt Missing is a count. 1.12.0 read it out of a step
    ("Write alt text…") that its pattern did not match, so it said 0."""

    def test_an_image_without_a_draft_is_missing_alt(self):
        entry = M._entry(os.path.join(tempfile.mkdtemp(), "a.png"), "a.png")
        entry["format"] = "image"
        row = {"alt_drafted": 0}
        M.process_image_entry(entry, {"mode": "evaluate"}, None, None, row)
        self.assertEqual(row["alt_missing"], 1)

    def test_a_decorative_reply_is_not_missing_alt(self):
        decorative = {"candidates": [{"content": {"parts": [
            {"text": "DECORATIVE"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5,
                              "candidatesTokenCount": 1}}
        written, _said, calls = self.run_images([self.OK, decorative],
                                                ai_alt=True, files=1)
        self.assertEqual(len(calls), 2)
        row = written["rows"][0]
        self.assertEqual(row[M.REPORT_HEADERS.index("Alt Missing")], 0)
        self.assertIn("The AI judged this image decorative",
                      row[M.REPORT_HEADERS.index("Next Steps")])


class DownloaderNamesAndReports(unittest.TestCase):
    """Reading the downloader's reports in the configuration the suite is
    run in: files on one disk, the reports in another folder. Before 1.0.6,
    a run whose reports were elsewhere read nothing from them."""

    def _run_folder(self, report_beside=False, rows=None):
        import openpyxl
        tmp = tempfile.mkdtemp()
        run = os.path.join(tmp, "files", "DC_FileDownloads_20990101_000000")
        sub = os.path.join(run, "etd")
        os.makedirs(sub)
        names = ["etd_7_primary_public_current_A.pdf",
                 "etd_8_primary_hidden_original_B.pdf",
                 "etd_9_primary_public_current_C.pdf"]
        for name in names:
            Path(os.path.join(sub, name)).write_bytes(b"%PDF-1.4\n")
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Saved Filename", "Article ID", "Title", "Visibility",
                   "Access"])
        for row in rows or [(names[0], "7", "A", "public", "open"),
                            (names[1], "8", "B", "hidden", "open"),
                            (names[2], "9", "C", "public", "restricted")]:
            ws.append(list(row))
        if report_beside:
            wb.save(os.path.join(sub, "DC_FileDownload_Report_etd_x.xlsx"))
            return run, None
        reports = os.path.join(tmp, "reports")
        flat = os.path.join(reports, os.path.basename(run))
        os.makedirs(flat)
        wb.save(os.path.join(flat, "DC_FileDownload_Report_etd_x.xlsx"))
        return run, reports

    def _seen(self, entries):
        """What was read for each file: (record, visibility, access), by
        the article number in its name."""
        return dict((e["name"].split("_")[1],
                     (bool(e.get("record")), e.get("visibility") or "",
                      e.get("access") or "")) for e in entries)

    def setUp(self):
        try:
            import openpyxl     # noqa: F401
        except ImportError:
            self.skipTest("openpyxl not installed")

    def test_the_name_parser(self):
        self.assertEqual(M.downloader_name_meta(
            "/x/etd_1001_primary_hidden_original_Integer-Sol.pdf"),
            {"article": "1001", "visibility": "hidden"})
        self.assertEqual(M.downloader_name_meta(
            "event_331_native_public_current_Talk.mp4"),
            {"article": "331", "visibility": "public"})
        for name in ("thesis.pdf", "etd_12_primary_secret_x.pdf",
                     "DC_OCR_Report_x.xlsx", ""):
            self.assertEqual(M.downloader_name_meta(name), {}, name)

    def test_without_its_reports_only_the_names_are_read(self):
        run, _reports = self._run_folder()
        entries = M.scan_run_folder(run)[0]
        seen = self._seen(entries)
        self.assertEqual(seen["7"], (True, "public", ""))
        self.assertEqual(seen["8"], (True, "hidden", ""))
        self.assertIn("the other 3 are not described by any report",
                      M.reported_note(entries))

    def test_reports_saved_elsewhere_are_found(self):
        run, reports = self._run_folder()
        entries, _run = M.scan_run_folder(run, reports)
        seen = self._seen(entries)
        self.assertEqual(seen["7"], (True, "public", "open"))
        self.assertEqual(seen["8"], (True, "hidden", "open"))
        self.assertEqual(seen["9"], (True, "public", "restricted"))
        self.assertEqual(M.reported_note(entries),
                         "Downloader reports describe all 3 file(s).")
        # The run's own report folder works as well as the folder above it.
        entries, _run = M.scan_run_folder(
            run, os.path.join(reports, os.path.basename(run)))
        self.assertEqual(self._seen(entries)["7"], (True, "public", "open"))

    def test_a_reports_folder_without_reports_is_refused(self):
        run, _reports = self._run_folder()
        empty = tempfile.mkdtemp()
        with self.assertRaises(ValueError) as ctx:
            M.scan_run_folder(run, empty)
        self.assertIn("No downloader report", str(ctx.exception))

    def test_the_describer_finds_reports_elsewhere_too(self):
        run, reports = self._run_folder(rows=[
            ("etd_7_primary_public_current_A.jpg", "7", "A", "public",
             "open")])
        sub = os.path.join(run, "etd")
        Path(os.path.join(sub, "etd_7_primary_public_current_A.jpg")
             ).write_bytes(b"x")
        named = IMG.scan_run_folder(run)[0]
        self.assertEqual(self._seen(named)["7"], (True, "public", ""))
        found = IMG.scan_run_folder(run, reports)[0]
        self.assertEqual(self._seen(found)["7"], (True, "public", "open"))

    def test_a_downloader_named_copy_in_a_plain_folder_is_read_by_name(self):
        tmp = tempfile.mkdtemp()
        for name in ("etd_12_primary_hidden_original_x.pdf", "notes.pdf"):
            Path(os.path.join(tmp, name)).write_bytes(b"%PDF-1.4\n")
        by = dict((e["name"], e) for e in M.scan_folder(tmp, False))
        named = by["etd_12_primary_hidden_original_x.pdf"]
        self.assertEqual((named["record"], named["visibility"],
                          named["article"]), (True, "hidden", "12"))
        self.assertFalse(by["notes.pdf"].get("record"))
        entries, _bad = M.scan_paths(os.path.join(
            tmp, "etd_12_primary_hidden_original_x.pdf"))
        self.assertEqual(entries[0]["visibility"], "hidden")

    def test_both_modules_read_names_and_reports_alike(self):
        img, ocr = Path(IMG.__file__), Path(M.__file__)
        for name in ("_DL_NAME_RE", "downloader_name_meta",
                     "_with_name_meta", "external_reports", "reported_note",
                     "downloader_reports", "DL_REPORT_GLOBS"):
            a, b = _ast_named(ocr, name), _ast_named(img, name)
            self.assertIsNotNone(a, name)
            self.assertEqual(a, b, name)

    def _post_scan(self, mod, body):
        import threading
        import urllib.request as ur
        from http.server import ThreadingHTTPServer
        session = mod.load_session(Path("/nonexistent/session.json"))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), mod.make_handler(
            session, mod.build_page(session)))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = ur.build_opener(ur.ProxyHandler({}))
        real_log = mod.log
        mod.log = lambda *a, **k: None
        try:
            req = ur.Request(
                "http://127.0.0.1:{}/api/scan".format(port),
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json",
                         "Host": "127.0.0.1:{}".format(port)},
                method="POST")
            try:
                with opener.open(req, timeout=10) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except ur.HTTPError as e:
                return json.loads(e.read().decode("utf-8"))
        finally:
            mod.log = real_log
            srv.shutdown()
            srv.server_close()

    def test_both_scan_endpoints_take_the_reports_folder(self):
        run, reports = self._run_folder(rows=[
            ("etd_7_primary_public_current_A.pdf", "7", "A", "public",
             "open"),
            ("etd_7_primary_public_current_A.jpg", "7", "A", "public",
             "open")])
        Path(os.path.join(run, "etd", "etd_7_primary_public_current_A.jpg")
             ).write_bytes(b"x")
        for mod in (M, IMG):
            out = self._post_scan(mod, {"mode": "run", "folder": run,
                                        "reports": reports})
            self.assertTrue(out.get("ok"), (mod.__name__, out))
            with mod.LOCK:
                model = list(mod.MODEL or [])
            hit = [e for e in model if e["name"].startswith("etd_7_")]
            self.assertTrue(hit and hit[0]["reported"], mod.__name__)
            out = self._post_scan(mod, {"mode": "run", "folder": run,
                                        "reports": "/no/such/folder"})
            self.assertIn("Reports folder", out.get("error", ""),
                          mod.__name__)

    def test_both_pages_send_and_keep_the_reports_folder(self):
        """SOURCE check, said so: the scan body is built in doScan()."""
        for mod in (M, IMG):
            page = mod.build_page({"branding": {}}).decode("utf-8")
            self.assertIn('id="rptdir"', page, mod.__name__)
            self.assertIn("reports:$('rptdir').value", page, mod.__name__)
            self.assertIn("$('rptrow').hidden=m!=='run';", page,
                          mod.__name__)
            self.assertIn("rptdir", mod.FORM_FIELDS, mod.__name__)


class TitlesAndLooseImages(_Quiet):

    def test_placeholder_titles(self):
        for title in ("Untitled", "Microsoft Word - thesis.docx",
                      "Document1", "final draft.pdf", "Presentation 2"):
            self.assertTrue(M.title_is_placeholder(title), title)
        self.assertTrue(M.title_is_placeholder("thesis", "/x/thesis.pdf"))
        for title in ("", "Monster Quest: Background, Myth and Context",
                      "Documenting the Delta"):
            self.assertFalse(M.title_is_placeholder(title), title)
        self.assertEqual(M.title_word("Untitled"), "Placeholder")
        self.assertEqual(M.title_word(""), "Missing")

    @needs_pdf
    def test_a_placeholder_title_is_named_and_replaced(self):
        path = _tagged_pdf(self.p("t.pdf"), alts=("x",))
        with _pikepdf.open(path, allow_overwriting_input=True) as pdf:
            pdf.docinfo["/Title"] = "Microsoft Word - thesis.docx"
            pdf.save(path)
        row = self.one(path)
        self.assertEqual(row["doc_title"], "Placeholder")
        self.assertIn("Replace the placeholder document title", row["next"])
        res = M.tag_pdf(path, "en-US", "Monster Quest")
        self.assertTrue(res["title_set"])

    @needs_pdf
    def test_images_outside_the_tags_count_as_missing_alt(self):
        """A word-processor thesis behind a tagged cover page: the tree has
        the cover's tags only, and the thesis's images are outside it."""
        path = _tagged_pdf(self.p("t.pdf"), alts=("Logo",))
        P = _pikepdf
        with P.open(path, allow_overwriting_input=True) as pdf:
            page = pdf.add_blank_page(page_size=(612, 792))
            page.Resources = P.Dictionary(
                Font=P.Dictionary(F1=_font(pdf)),
                XObject=P.Dictionary(Im0=_image(pdf)))
            page.Contents = pdf.make_stream(TEXT + b"\n" + SMALL_FIGURE)
            pdf.save(path)
        row = self.one(path)
        self.assertTrue(row["tagged"].startswith("Incomplete"))
        self.assertEqual(row["alt_missing"], 1)
        self.assertIn("1 image(s) outside the tags need tagging and alt "
                      "text", row["next"])

    @needs_office
    def test_a_placeholder_word_title_is_named(self):
        import docx
        d = docx.Document()
        d.core_properties.title = "Document1"
        path = self.p("w.docx")
        d.save(path)
        row = self.one(path)
        self.assertEqual(row["doc_title"], "Placeholder")
        self.assertIn("Replace the placeholder document title", row["next"])



@needs_pdf
class TitleSetByTheRun(_Quiet):
    """Live run, ocrmypdf 17.10: a scan titled "scanned" was given the title
    "scanned" from its file name, and the same row then said Doc Title
    "Set" and "Replace the placeholder document title"."""

    def test_a_title_from_the_file_name_is_said_to_be_one(self):
        path = _plain_pdf(self.p("scanned.pdf"))
        row = self.one(path, "auto")
        self.assertEqual(row["doc_title"], "Set (from the file name)")
        self.assertNotIn("Replace the placeholder", row["next"])
        self.assertIn("set from the file's name", row["next"])

    def test_a_record_title_is_said_to_be_one(self):
        path = _plain_pdf(self.p("x.pdf"))
        run = os.path.join(self.tmp, "run")
        os.makedirs(run, exist_ok=True)
        entry = M._entry(path, "x.pdf", {"title": "Monster Quest"})
        row = M.process_one(entry, 1, _cfg("auto", run), None, run)
        self.assertEqual(row["doc_title"], "Set (record title)")
        self.assertNotIn("file's name", row["next"])



class NamesTheDownloaderBuilds(unittest.TestCase):
    """The name parser against names the downloader itself builds. It was
    first tested with hand-written primary and native names only; the
    downloader's supplemental files are supp<N>, which it did not parse, so
    a hidden supplemental file in a plain folder went out as "visibility
    not known"."""

    KINDS = ("primary", "native", "coverletter", "supp1", "supp12")
    VERSIONS = ("current", "current-unstamped", "original", "rev4")

    def test_every_name_the_downloader_builds_parses_back(self):
        try:
            import dc_file_downloader as DL
        except Exception as e:      # said, not passed
            self.skipTest("the downloader could not be imported, so its "
                          "names were not checked: {}".format(e))
        n = 0
        for ctx in ("ctx", "two_part"):
            for kind in self.KINDS:
                for vis in ("public", "hidden"):
                    for version in self.VERSIONS:
                        name = DL.build_filename(ctx, 4021, kind, vis,
                                                 version, "A Title, Long.pdf")
                        for mod in (M, IMG):
                            self.assertEqual(
                                mod.downloader_name_meta(name),
                                {"article": "4021", "visibility": vis},
                                (mod.__name__, name))
                        n += 1
        self.assertEqual(n, 2 * 5 * 2 * 4)

    def test_a_hidden_supplemental_file_in_a_plain_folder_is_read(self):
        tmp = tempfile.mkdtemp()
        try:
            for name in ("ctx_5_supp1_hidden_current_x.jpg",
                         "ctx_5_supp12_hidden_rev2_y.jpg"):
                Path(os.path.join(tmp, name)).write_bytes(b"x")
            ocr = M.scan_folder(tmp, False)
            img = IMG.scan_folder(tmp, False)[0]
            self.assertEqual(len(ocr), 2)
            self.assertEqual(len(img), 2)
            for entry in ocr + img:
                self.assertEqual((entry["record"], entry["visibility"],
                                  entry["article"]), (True, "hidden", "5"),
                                 entry["name"])
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


class RerunSessionReports(unittest.TestCase):
    """A structure's re-run sessions write DC_FileDownload_Retry_<ctx>_<stamp>
    reports. Both AI modules looked only for DC_FileDownload_Report_*, so a
    Reports folder holding a re-run's report was refused, and beside the
    files the report was not read: every file read "access not recorded"."""

    NAMES = ("ctx_1_primary_public_current_A.jpg",
             "ctx_2_primary_public_current_B.jpg")

    def setUp(self):
        try:
            import openpyxl     # noqa: F401
        except ImportError:
            self.skipTest("openpyxl not installed")
        self.tmp = tempfile.mkdtemp()
        self.run = os.path.join(self.tmp, "files",
                                "DC_FileDownloads_20990101_000000")
        self.sub = os.path.join(self.run, "ctx")
        os.makedirs(self.sub)
        for name in self.NAMES:
            Path(os.path.join(self.sub, name)).write_bytes(b"x")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _report(self, folder, name, b_access):
        import openpyxl
        os.makedirs(folder, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Saved Filename", "Article ID", "Title", "Visibility",
                   "Access"])
        ws.append([self.NAMES[0], "1", "A", "public", "open"])
        ws.append([self.NAMES[1], "2", "B", "public", b_access])
        wb.save(os.path.join(folder, name))

    def _seen(self, mod, reports=""):
        entries = mod.scan_run_folder(self.run, reports)[0]
        return dict((e["name"][:5], e.get("access") or "") for e in entries)

    def test_a_rerun_report_saved_elsewhere_is_read(self):
        reports = os.path.join(self.tmp, "reports")
        self._report(os.path.join(reports, os.path.basename(self.run)),
                     "DC_FileDownload_Retry_ctx_20990101_000000.xlsx",
                     "restricted")
        for mod in (M, IMG):
            self.assertEqual(self._seen(mod, reports),
                             {"ctx_1": "open", "ctx_2": "restricted"},
                             mod.__name__)

    def test_a_rerun_report_beside_the_files_is_read(self):
        self._report(self.sub,
                     "DC_FileDownload_Retry_ctx_20990101_000000.xlsx",
                     "restricted")
        for mod in (M, IMG):
            self.assertEqual(self._seen(mod)["ctx_2"], "restricted",
                             mod.__name__)

    def test_the_latest_session_s_row_wins(self):
        self._report(self.sub,
                     "DC_FileDownload_Report_ctx_20990101_000000.xlsx",
                     "restricted")
        self._report(self.sub,
                     "DC_FileDownload_Retry_ctx_20990102_000000.xlsx", "open")
        for mod in (M, IMG):
            self.assertEqual(self._seen(mod)["ctx_2"], "open")
        # By the stamp, not by the kind of report.
        self._report(self.sub,
                     "DC_FileDownload_Report_ctx_20990103_000000.xlsx",
                     "restricted")
        for mod in (M, IMG):
            self.assertEqual(self._seen(mod)["ctx_2"], "restricted")

    def test_a_folder_with_no_report_names_both_kinds(self):
        empty = os.path.join(self.tmp, "nothing")
        os.makedirs(empty)
        with self.assertRaises(ValueError) as cm:
            M.scan_run_folder(self.run, empty)
        self.assertIn("DC_FileDownload_Report_*.xlsx or "
                      "DC_FileDownload_Retry_*.xlsx", str(cm.exception))


@needs_pdf
class NoTextLayerSaysWhy(_Quiet):
    """A processed PDF whose pages still have no text layer was told
    "inspect the source scans" — for a file the gate held back, and for one
    whose transcription the AI engine wrote to a sidecar, too."""

    def _textless(self, name):
        # A page scan with no text, as a real scan arrives: the tagger
        # leaves it alone, so the file stays untagged. (A small figure on a
        # textless page is tagged, and takes the tagged file's advice.)
        return _scan_pdf(self.p(name), with_text=False)

    def test_an_ai_sidecar_pdf_says_where_its_text_went(self):
        real = M.ai_ocr_pdf_sidecar

        def fake(ep_, pdf, sidecar, *a, **k):
            Path(sidecar).write_text("Findings", encoding="utf-8")
        M.ai_ocr_pdf_sidecar = fake
        try:
            run = os.path.join(self.tmp, "run")
            os.makedirs(run)
            entry = M._entry(self._textless("t.pdf"), "t.pdf")
            row = M.process_one(entry, 1, _cfg("auto", run, engine="ai"),
                                ep("gemini"), run)
        finally:
            M.ai_ocr_pdf_sidecar = real
        self.assertEqual(row["ocr"], "AI text sidecar")
        self.assertIn("1 page(s) still have no text layer — the AI engine "
                      "writes its transcription to a text sidecar, not into "
                      "the PDF", row["next"])
        self.assertNotIn("inspect the source scans", row["next"])

    def test_the_scan_advice_stays_where_the_run_cannot_say_why(self):
        info = M.eval_pdf(self._textless("t.pdf"))
        manual, review = [], []
        M._pdf_steps(info, manual, review, processed=True)
        self.assertIn("1 page(s) still have no text layer — inspect the "
                      "source scans", manual)
        manual, review = [], []
        M._pdf_steps(info, manual, review, processed=True,
                     textless_why="the reason")
        self.assertIn("1 page(s) still have no text layer — the reason",
                      manual)
        self.assertFalse([s for s in manual if "inspect" in s])
        self.assertEqual(M._textless_why("OCR (new text layer)"), "")



RULE = b"72 700 m 540 700 l S"
BOX = b"72 600 100 20 re f"
CLIP = b"0 0 612 792 re W n"


def _vector_pdf(path, content, shading=False, forms=()):
    """An untagged page of text and vector drawings: `content` is drawn
    after the text; `forms` names Form XObjects to add ("Rule" draws a line,
    "Pic" draws an image); `shading` adds /Sh0 for an `sh`."""
    P = _pikepdf
    pdf = P.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    xobj = P.Dictionary()
    for name in forms:
        if name == "Rule":
            form = P.Stream(pdf, RULE)
        else:
            # An image with a border: a figure, not a drawing.
            form = P.Stream(pdf, b"q 10 0 0 10 0 0 cm /Im0 Do Q\n" + RULE)
            form.Resources = P.Dictionary(XObject=P.Dictionary(
                Im0=_image(pdf)))
        form.Type = P.Name.XObject
        form.Subtype = P.Name.Form
        form.BBox = P.Array([0, 0, 612, 792])
        xobj[P.Name("/" + name)] = pdf.make_indirect(form)
    res = P.Dictionary(Font=P.Dictionary(F1=_font(pdf)), XObject=xobj)
    if shading:
        res.Shading = P.Dictionary(Sh0=pdf.make_indirect(P.Dictionary(
            ShadingType=2, ColorSpace=P.Name.DeviceRGB,
            Coords=P.Array([0, 0, 100, 0]),
            Function=P.Dictionary(FunctionType=2, Domain=P.Array([0, 1]),
                                  C0=P.Array([0, 0, 0]),
                                  C1=P.Array([1, 1, 1]), N=1))))
    page.Resources = res
    page.Contents = pdf.make_stream(TEXT + b"\n" + content)
    pdf.save(path)
    return path


def _append_to_page(path, extra, shading=False):
    """Draw `extra` after a page's own content, outside its marked content
    unless `extra` says otherwise."""
    P = _pikepdf
    with P.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        page.Contents = pdf.make_stream(
            page.Contents.read_bytes() + b"\n" + extra)
        if shading:
            page.Resources.Shading = P.Dictionary(Sh0=pdf.make_indirect(
                P.Dictionary(ShadingType=2, ColorSpace=P.Name.DeviceRGB,
                             Coords=P.Array([0, 0, 100, 0]),
                             Function=P.Dictionary(
                                 FunctionType=2, Domain=P.Array([0, 1]),
                                 C0=P.Array([0, 0, 0]),
                                 C1=P.Array([1, 1, 1]), N=1))))
        pdf.save(path)
    return path


def _unwrapped(path, ops=("S", "f", "sh", "n")):
    """{operator: times drawn outside every marked-content sequence}."""
    P = _pikepdf
    found = {}
    with P.open(path) as pdf:
        for page in pdf.pages:
            depth = 0
            for inst in P.parse_content_stream(page):
                if isinstance(inst, P.ContentStreamInlineImage):
                    continue
                op = str(inst.operator)
                if op in ("BMC", "BDC"):
                    depth += 1
                elif op == "EMC":
                    depth = max(depth - 1, 0)
                elif op in ops and not depth:
                    found[op] = found.get(op, 0) + 1
    return found


@needs_pdf
class VectorDrawings(_Quiet):
    """Lines, rules and fills outside the tags. The walk did not count them,
    so a file veraPDF failed under 7.1-3 hundreds of times read "Yes"; the
    tagger tagged text and images and left them outside the tags."""

    def structure(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)

    def test_the_walk_names_drawings_outside_the_tags(self):
        path = _tagged_pdf(self.p("t.pdf"))
        self.assertEqual(M.tag_verdict(self.structure(path))[0], "Yes")
        _append_to_page(path, RULE)
        s = self.structure(path)
        self.assertEqual((s["vector_pages"], s["untagged_pages"]), (1, 0))
        self.assertEqual(M.tag_verdict(s)[0], "Incomplete — vector drawings "
                         "outside the tags on 1 of 1 page(s)")

    def test_a_shading_is_a_drawing(self):
        path = _append_to_page(_tagged_pdf(self.p("t.pdf")),
                               b"q /Sh0 sh Q", shading=True)
        s = self.structure(path)
        self.assertEqual((s["vector_pages"], s["untagged_pages"]), (1, 0))

    def test_drawings_marked_as_artifacts_are_not_counted(self):
        path = _append_to_page(_tagged_pdf(self.p("t.pdf")),
                               b"/Artifact BMC " + RULE + b" EMC")
        s = self.structure(path)
        self.assertEqual(s["vector_pages"], 0)
        self.assertEqual(M.tag_verdict(s)[0], "Yes")

    def test_the_tagger_marks_painted_paths_and_leaves_a_clip(self):
        path = _vector_pdf(self.p("v.pdf"),
                           CLIP + b"\n" + RULE + b"\n" + BOX
                           + b"\nq /Sh0 sh Q", shading=True)
        res = M.tag_pdf(path, "en-US", "T")
        self.assertEqual(res["vectors"], 3)
        s = self.structure(path)
        self.assertEqual((s["vector_pages"], s["untagged_pages"]), (0, 0))
        self.assertEqual(M.tag_verdict(s)[0], "Yes")
        # A clipping path paints nothing; it stays where the stream had it.
        self.assertEqual(_unwrapped(path), {"n": 1})

    def test_a_form_that_only_draws_is_an_artifact(self):
        path = _vector_pdf(self.p("v.pdf"), b"q /Rule Do Q", forms=("Rule",))
        res = M.tag_pdf(path, "en-US", "T")
        self.assertEqual(res["vectors"], 1)
        self.assertEqual(M.tag_verdict(self.structure(path))[0], "Yes")

    def test_a_form_that_draws_an_image_is_not_called_a_drawing(self):
        """It may be a figure, so it is left untagged — and the walk says
        so."""
        path = _vector_pdf(self.p("v.pdf"), b"q /Pic Do Q", forms=("Pic",))
        res = M.tag_pdf(path, "en-US", "T")
        self.assertEqual(res["vectors"], 0)
        self.assertEqual(M.tag_verdict(self.structure(path))[0],
                         "Incomplete — untagged content on 1 of 1 page(s)")

    def test_the_stream_s_own_artifacts_are_left_alone(self):
        path = _vector_pdf(self.p("v.pdf"), b"/Artifact BMC " + RULE
                           + b" EMC\n" + BOX)
        res = M.tag_pdf(path, "en-US", "T")
        self.assertEqual(res["vectors"], 1)
        with _pikepdf.open(path) as pdf:
            ops = [str(i.operator) for i in
                   _pikepdf.parse_content_stream(pdf.pages[0])
                   if not isinstance(i, _pikepdf.ContentStreamInlineImage)]
        # One /Artifact of its own, one the tagger added: never nested.
        text = " ".join(ops)
        self.assertEqual(text.count("BMC"), 2)
        self.assertNotIn("BMC BMC", text)

    def test_a_processed_row_says_how_many_paths_it_marked(self):
        path = _vector_pdf(self.p("v.pdf"), RULE + b"\n" + BOX)
        row = self.one(path, "auto")
        self.assertEqual(row["tagged"], "Yes (heuristic)")
        self.assertIn(M.VECTOR_STEP.format(2), row["next"])
        self.assertEqual(_unwrapped(row["output"], ops=("S", "f")), {})



def _replace_content(path, old, new):
    """Rewrite page 1's content stream at one anchor, asserted present."""
    P = _pikepdf
    with P.open(path, allow_overwriting_input=True) as pdf:
        page = pdf.pages[0]
        data = page.Contents.read_bytes()
        assert data.count(old) == 1, old
        page.Contents = pdf.make_stream(data.replace(old, new))
        pdf.save(path)
    return path


HEADING_IN_BT = (b"BT /F1 12 Tf 72 720 Td /Heading1 <</MCID 0>> BDC "
                 b"(Findings) Tj EMC ET")


@needs_pdf
class TextJudgedWhereShown(_Quiet):
    """A tag may open inside a text object. The walk judged text by where
    its text object began, so a file veraPDF passed under 7.1-3 read
    "untagged content on every page", and text shown after its tag closed,
    inside the same text object, was never seen."""

    def walk(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)

    def heading(self, new):
        return _replace_content(
            _tagged_pdf(self.p("t.pdf")),
            b"/Heading1 <</MCID 0>> BDC " + TEXT + b" EMC", new)

    def test_a_tag_opened_inside_a_text_object_is_tagged(self):
        s = self.walk(self.heading(HEADING_IN_BT))
        self.assertEqual(s["untagged_pages"], 0)
        self.assertEqual(M.tag_verdict(s)[0], "Yes")

    def test_text_shown_outside_every_tag_is_untagged_by_each_operator(self):
        for show in (b"(stray) Tj", b"[(stray)] TJ", b"(stray) '",
                     b"0 0 (stray) \""):
            with self.subTest(show=show):
                s = self.walk(self.heading(HEADING_IN_BT.replace(
                    b"EMC ET", b"EMC " + show + b" ET")))
                self.assertEqual(s["untagged_pages"], 1)

    def test_a_text_object_begun_inside_a_tag_can_show_text_after_it(self):
        s = self.walk(self.heading(
            b"/Heading1 <</MCID 0>> BDC BT /F1 12 Tf 72 720 Td (Findings) "
            b"Tj EMC (stray) Tj ET"))
        self.assertEqual(s["untagged_pages"], 1)


class PlaceholderAltWords(unittest.TestCase):
    """What counts as no alt text at all."""

    def test_labels_file_names_and_bare_numbers_count_as_none(self):
        for alt in ("image 18", "Image18", "image001", "Figure 3",
                    "Figure 3.2", "Fig. 4-1", "(Figure 1)", "Figure 12a",
                    "Picture 3", "Pic #4", "graphic", "Untitled",
                    "alt text", "img0041.png", "---", "12", "", "  "):
            with self.subTest(alt=alt):
                self.assertTrue(M.alt_is_missing(alt))

    def test_words_about_the_picture_are_alt_text(self):
        for alt in ("Figure 3: enrollment by year", "Image of a dog",
                    "Photograph of the library", "Chart of enrollment",
                    "Bar chart"):
            with self.subTest(alt=alt):
                self.assertFalse(M.alt_is_missing(alt))

    def test_the_step_quotes_the_placeholder(self):
        self.assertEqual(
            M.alt_step(18, 18, "image 18", "figure"),
            "Add alt text for 18 figure(s) — each carries only "
            "placeholder alt text, such as “image 18”, which "
            "counts as none")
        self.assertEqual(
            M.alt_step(5, 2, "Picture 3", "image"),
            "Add alt text for 5 image(s) — 2 of them carry only "
            "placeholder alt text, such as “Picture 3”, which "
            "counts as none")
        self.assertEqual(M.alt_step(1, 0, "", "image"),
                         "Add alt text for 1 image(s)")


@needs_pdf
class PlaceholderAltPdf(_Quiet):
    """An auto-tagger fills every Figure's /Alt with a label. veraPDF's
    7.3-1 asks only that alt text be there, so it passes; a screen reader
    reads "image 18"."""

    def walk(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)

    def test_placeholder_alt_is_missing_and_named(self):
        path = _tagged_pdf(self.p("t.pdf"),
                           alts=("image 1", None, "Bar chart"))
        s = self.walk(path)
        self.assertEqual((s["figures"], s["figures_alt"],
                          s["figures_placeholder"], s["placeholder_example"]),
                         (3, 1, 1, "image 1"))
        row = self.one(path)
        self.assertEqual(row["alt_missing"], 2)
        self.assertIn(M.alt_step(2, 1, "image 1", "figure"), row["next"])
        self.assertIn("1 of them carry", row["next"])

    def test_every_figure_a_placeholder_says_each(self):
        row = self.one(_tagged_pdf(self.p("t.pdf"), alts=("image 18",)))
        self.assertIn("Add alt text for 1 figure(s) — each carries only "
                      "placeholder alt text, such as “image 18”",
                      row["next"])

    def test_an_empty_actualtext_is_not_alt_text(self):
        path = _tagged_pdf(self.p("t.pdf"), alts=(None,))
        with _pikepdf.open(path, allow_overwriting_input=True) as pdf:
            n = 0
            for obj in pdf.objects:
                if (isinstance(obj, _pikepdf.Dictionary)
                        and obj.get("/S") == _pikepdf.Name.Figure):
                    obj.ActualText = _pikepdf.String("")
                    n += 1
            self.assertEqual(n, 1)
            pdf.save(path)
        self.assertEqual(self.walk(path)["figures_alt"], 0)


@needs_office
class PlaceholderAltOffice(_Quiet):
    """Word and PowerPoint: a label or a file name in a picture's alt text
    is counted missing, named in the step, and replaced by a draft — and a
    draft that replaced one says so."""

    def _docx(self, descr):
        import docx
        d = docx.Document()
        d.add_picture(io.BytesIO(_png()))
        list(M.iter_docx_images(d))[0][0].set("descr", descr)
        path = self.p("d.docx")
        d.save(path)
        return path

    def _pptx(self):
        """python-pptx gives a picture its file name as alt text, as
        PowerPoint can."""
        import pptx
        from pptx.util import Inches
        prs = pptx.Presentation()
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_picture(io.BytesIO(_png()), Inches(1), Inches(1))
        path = self.p("p.pptx")
        prs.save(path)
        return path

    def drafted(self, fn, path, text):
        real = M._draft_alt
        M._draft_alt = lambda ctx, part, log_fn: text
        try:
            return fn(path, self.p("out" + os.path.splitext(path)[1]), "",
                      {"ep": object()}, lambda m: None)
        finally:
            M._draft_alt = real

    def test_a_word_label_counts_missing_and_is_named(self):
        path = self._docx("Picture 3")
        info = M.eval_docx(path)
        self.assertEqual((info["alt_missing"], info["alt_placeholder"],
                          info["placeholder_example"]), (1, 1, "Picture 3"))
        row = self.one(path)
        self.assertEqual(row["alt_missing"], 1)
        self.assertIn(M.alt_step(1, 1, "Picture 3", "image"), row["next"])

    def test_real_word_alt_is_left_alone(self):
        info = M.eval_docx(self._docx("Figure 3: enrollment by year"))
        self.assertEqual((info["alt_missing"], info["alt_placeholder"]),
                         (0, 0))

    def test_a_word_draft_that_replaced_a_label_is_said(self):
        path = self._docx("Picture 3")
        res = self.drafted(M.process_docx, path, "Enrollment by year.")
        self.assertEqual((res["alt_drafted"], res["replaced"],
                          res["alt_missing"], res["alt_placeholder"]),
                         (1, 1, 0, 0))
        undrafted = M.process_docx(path, self.p("o2.docx"), "", None,
                                   lambda m: None)
        self.assertEqual((undrafted["alt_missing"],
                          undrafted["alt_placeholder"],
                          undrafted["placeholder_example"]),
                         (1, 1, "Picture 3"))

    def test_the_row_says_a_draft_replaced_a_label(self):
        path = self._docx("Picture 3")
        real = M._draft_alt
        M._draft_alt = lambda ctx, part, log_fn: "Enrollment by year."
        try:
            row = self.one(path, "auto", ep("gemini"), ai_alt=True)
        finally:
            M._draft_alt = real
        self.assertIn("Review 1 AI-drafted alt text(s) for accuracy — "
                      "1 replaced placeholder alt text", row["next"])

    def test_a_slide_picture_left_with_its_file_name(self):
        path = self._pptx()
        info = M.eval_pptx(path)
        self.assertEqual((info["alt_missing"], info["alt_placeholder"],
                          info["placeholder_example"]), (1, 1, "image.png"))
        res = M.process_pptx(path, self.p("o.pptx"), "", None,
                             lambda m: None)
        self.assertEqual((res["alt_missing"], res["alt_placeholder"],
                          res["replaced"]), (1, 1, 0))
        res = self.drafted(M.process_pptx, path, "Enrollment by year.")
        self.assertEqual((res["alt_drafted"], res["replaced"],
                          res["alt_placeholder"]), (1, 1, 0))


def _with_form(path, form_content, nested=False, pages=1):
    """Draw a Form XObject /Fm0 outside the page's marked content on each
    of `pages` pages (the same object on each). With `nested`, /Fm0 only
    draws /Fm1, and /Fm1 draws `form_content`."""
    P = _pikepdf
    with P.open(path, allow_overwriting_input=True) as pdf:
        first = pdf.pages[0]
        font = first.Resources.Font.F1

        def form(content, xobjects=None):
            f = P.Stream(pdf, content)
            f.Type = P.Name.XObject
            f.Subtype = P.Name.Form
            f.BBox = P.Array([0, 0, 612, 792])
            f.Resources = P.Dictionary(Font=P.Dictionary(F1=font))
            if xobjects:
                f.Resources.XObject = P.Dictionary(xobjects)
            return pdf.make_indirect(f)

        fm = form(form_content)
        if nested:
            fm = form(b"q /Fm1 Do Q", {"/Fm1": fm})
        while len(pdf.pages) < pages:
            pdf.add_blank_page(page_size=(612, 792))
        for page in list(pdf.pages)[:pages]:
            if "/Resources" not in page.obj:
                page.Resources = P.Dictionary()
            if "/XObject" not in page.Resources:
                page.Resources.XObject = P.Dictionary()
            page.Resources.XObject.Fm0 = fm
            old = page.Contents.read_bytes() if "/Contents" in page.obj \
                else b""
            page.Contents = pdf.make_stream(old + b"\nq /Fm0 Do Q")
        pdf.save(path)
    return path


MARKED_IN_FORM = (b"/P <</MCID 9>> BDC BT /F1 10 Tf 72 300 Td (Note) Tj ET "
                  b"EMC /Artifact BMC 72 290 m 300 290 l S EMC")


@needs_pdf
class FormsMarkedInside(_Quiet):
    """An auto-tagger may mark content inside a Form XObject and draw the
    form outside the page's own marked content. veraPDF reads inside the
    form and finds nothing untagged; the walk called the page untagged."""

    def walk(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)

    def test_a_form_whose_content_is_all_marked_is_not_untagged(self):
        for inside in (MARKED_IN_FORM,
                       b"/Artifact BMC BT /F1 10 Tf 72 300 Td (Page 4) Tj ET "
                       b"EMC"):
            with self.subTest(inside=inside):
                s = self.walk(_with_form(_tagged_pdf(self.p("t.pdf")),
                                         inside))
                self.assertEqual(s["untagged_pages"], 0)
                self.assertEqual(M.tag_verdict(s)[0], "Yes")

    def test_anything_outside_the_form_s_own_marks_is_untagged(self):
        for stray in (b"BT /F1 10 Tf 72 250 Td (stray) Tj ET",
                      b"72 240 m 300 240 l S",
                      b"q 10 0 0 10 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID "
                      b"\x80 EI Q"):
            with self.subTest(stray=stray):
                s = self.walk(_with_form(_tagged_pdf(self.p("t.pdf")),
                                         MARKED_IN_FORM + b"\n" + stray))
                self.assertEqual(s["untagged_pages"], 1)

    def test_a_form_drawn_by_a_form_is_followed(self):
        s = self.walk(_with_form(_tagged_pdf(self.p("t.pdf")),
                                 MARKED_IN_FORM, nested=True))
        self.assertEqual(s["untagged_pages"], 0)
        s = self.walk(_with_form(_tagged_pdf(self.p("u.pdf")),
                                 b"BT /F1 10 Tf 72 250 Td (stray) Tj ET",
                                 nested=True))
        self.assertEqual(s["untagged_pages"], 1)

    def test_a_form_is_read_once_per_file(self):
        path = _with_form(_tagged_pdf(self.p("t.pdf")), MARKED_IN_FORM,
                          pages=3)
        real, calls = M._form_marked_walk, []

        def counted(*a):
            calls.append(1)
            return real(*a)
        M._form_marked_walk = counted
        try:
            s = self.walk(path)
        finally:
            M._form_marked_walk = real
        self.assertEqual((s["pages"], s["untagged_pages"]), (3, 0))
        self.assertEqual(len(calls), 1)


def _figures_pdf(path, figs, kids_tree=False, role=None):
    """A tagged page shaped like an auto-tagger's output: each Figure marks
    one drawing at `rect` (x, y, w, h). figs = [(rect, alt, kind)]: kind
    "image" draws its own image XObject (sized by the rect, so two figures
    of one size render alike), "shared" draws one image object every
    "shared" Figure draws, "inline" an inline image, "stm" puts its
    content in a form and points at it by an MCR with /Stm. The ParentTree
    maps each MCID to its Figure — flat (/Nums), or through /Kids. `role`
    names a custom type mapped to Figure in the RoleMap, used for every
    Figure."""
    P = _pikepdf
    pdf = P.new()
    page = pdf.add_blank_page(page_size=(612, 792))
    font = _font(pdf)
    xobj = P.Dictionary()
    parts = [b"/P <</MCID 0>> BDC " + TEXT + b" EMC"]
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name.Document, P=tree))
    pg = page.obj
    kids = [pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                           S=P.Name.P, P=doc, Pg=pg, K=0))]
    slots = [kids[0]]
    for i, (rect, alt, kind) in enumerate(figs, 1):
        x, y, w, h = rect
        cm = ("q {} 0 0 {} {} {} cm ".format(w, h, x, y)).encode()
        fig = P.Dictionary(Type=P.Name.StructElem,
                           S=P.Name("/" + (role or "Figure")), P=doc, Pg=pg)
        if alt is not None:
            fig.Alt = P.String(alt)
        if kind == "stm":
            form = P.Stream(pdf, b"/Figure <</MCID 0>> BDC " + cm
                            + b"/Im0 Do Q EMC")
            form.Type, form.Subtype = P.Name.XObject, P.Name.Form
            form.BBox = P.Array([0, 0, 612, 792])
            form.Resources = P.Dictionary(XObject=P.Dictionary(
                Im0=_image(pdf)))
            name = "/Fm{}".format(i)
            xobj[P.Name(name)] = pdf.make_indirect(form)
            parts.append(name.encode() + b" Do")
            fig.K = P.Dictionary(Type=P.Name.MCR, MCID=0,
                                 Stm=xobj[P.Name(name)])
            kids.append(pdf.make_indirect(fig))
            slots.append(None)
            continue
        if kind == "inline":
            draw = cm + b"BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI Q"
        elif kind == "shared":
            if "/ImS" not in xobj:
                xobj[P.Name("/ImS")] = _image(pdf)
            draw = cm + b"/ImS Do Q"
        else:
            name = "/Im{}".format(i)
            xobj[P.Name(name)] = _image(pdf, max(int(w) // 4, 1),
                                        max(int(h) // 4, 1))
            draw = cm + name.encode() + b" Do Q"
        parts.append(b"/Figure <</MCID %d>> BDC " % i + draw + b" EMC")
        fig.K = i
        ref = pdf.make_indirect(fig)
        kids.append(ref)
        slots.append(ref)
    page.Resources = P.Dictionary(Font=P.Dictionary(F1=font), XObject=xobj)
    page.Contents = pdf.make_stream(b"\n".join(parts))
    page.StructParents = 0
    doc.K = P.Array(kids)
    tree.K = doc
    arr = pdf.make_indirect(P.Array([s if s is not None else None
                                     for s in slots]))
    if kids_tree:
        leaf = pdf.make_indirect(P.Dictionary(Nums=P.Array([0, arr]),
                                              Limits=P.Array([0, 0])))
        tree.ParentTree = pdf.make_indirect(P.Dictionary(
            Kids=P.Array([leaf])))
    else:
        tree.ParentTree = pdf.make_indirect(P.Dictionary(
            Nums=P.Array([0, arr])))
    tree.ParentTreeNextKey = 1
    if role:
        tree.RoleMap = P.Dictionary({"/" + role: P.Name.Figure})
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.Root.Lang = P.String("en-US")
    pdf.docinfo["/Title"] = "Fixture"
    pdf.save(path)
    return path


class _Drafts(object):
    """ai_alt_text replaced by a script of replies (text, "" for
    decorative, or an exception); every request is recorded."""

    def drafting(self, replies):
        self.asked = []
        script = list(replies)
        real = M.ai_alt_text

        def fake(ep_, blob, mime, retries=0, sink=None):
            self.asked.append((len(blob), mime))
            step = script.pop(0) if script else "A drafted description."
            if isinstance(step, Exception):
                raise step
            return step
        M.ai_alt_text = fake
        self.addCleanup(setattr, M, "ai_alt_text", real)

    def ctx(self, budget=25):
        return {"ep": object(), "budget": [budget], "alt_limit": budget,
                "retries": 0, "alt_chars": [], "usage": M.new_usage()}

    def walk(self, path):
        with _pikepdf.open(path) as pdf:
            return M.pdf_structure(pdf)


@needs_pdf
class FigureRegions(_Quiet):
    """Where a Figure's content is drawn, from the content it marks."""

    def regions(self, content, xobjects=None, pdf=None):
        """The page is made in `pdf` when one is given: an XObject made in
        one Pdf cannot go on a page of another (newer pikepdf raises
        ForeignObjectError; older ones allowed it)."""
        P = _pikepdf
        pdf = pdf if pdf is not None else P.new()
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(XObject=P.Dictionary(xobjects or {}))
        page.Contents = pdf.make_stream(content)
        return M._mcid_regions(page, {0})[0]

    def test_an_image_follows_the_transformation(self):
        P = _pikepdf
        pdf = P.new()
        r = self.regions(b"q 2 0 0 2 10 10 cm /F <</MCID 0>> BDC q 50 0 0 "
                         b"40 0 0 cm /Im0 Do Q EMC Q",
                         {"/Im0": _image(pdf)}, pdf=pdf)
        self.assertEqual([round(v) for v in r["box"]], [10, 10, 110, 90])
        self.assertEqual(r["kinds"], {"image"})

    def test_a_form_is_its_bbox_through_its_matrix(self):
        P = _pikepdf
        pdf = P.new()
        form = P.Stream(pdf, b"0 0 10 10 re f")
        form.Type, form.Subtype = P.Name.XObject, P.Name.Form
        form.BBox = P.Array([0, 0, 10, 10])
        form.Matrix = P.Array([1, 0, 0, 1, 5, 5])
        r = self.regions(b"q 3 0 0 3 0 0 cm /F <</MCID 0>> BDC /Fm0 Do EMC Q",
                         {"/Fm0": pdf.make_indirect(form)}, pdf=pdf)
        self.assertEqual([round(v) for v in r["box"]], [15, 15, 45, 45])

    def test_a_painted_path_and_an_inline_image(self):
        r = self.regions(b"/F <</MCID 0>> BDC 72 700 m 172 700 l S q 10 0 0 "
                         b"10 300 300 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 "
                         b"EI Q EMC")
        self.assertEqual([round(v) for v in r["box"]], [72, 300, 310, 700])
        self.assertEqual(r["kinds"], {"vector", "inline"})

    def test_text_alone_is_not_located(self):
        r = self.regions(b"/F <</MCID 0>> BDC BT /F1 12 Tf 72 720 Td (x) Tj "
                         b"ET EMC")
        self.assertIsNone(r["box"])
        self.assertEqual(r["kinds"], {"text"})


@needs_pdf
class TreeAlt(_Drafts, _Quiet):
    """set_alt into an existing tree: drafts land on Figures with no alt
    text or placeholder alt text, never on real alt text; what is not
    drafted is counted and named; nothing is saved unless the tags are no
    worse."""

    SIZES = ((72, 500, 100, 80), (300, 500, 120, 60), (72, 300, 140, 90),
             (300, 300, 80, 100))

    def test_targets_are_the_figures_a_reader_gets_nothing_from(self):
        path = _figures_pdf(self.p("t.pdf"), [
            (self.SIZES[0], "image 1", "image"),
            (self.SIZES[1], None, "image"),
            (self.SIZES[2], "Bar chart of enrollment", "image")],
            role="Diagram")
        with _pikepdf.open(path) as pdf:
            got = M._figure_targets(pdf)
        self.assertEqual([(t["page"], t["mcids"], t["held"]) for t in got],
                         [(0, [1], "image 1"), (0, [2], "")])

    def test_drafts_land_and_real_alt_is_kept(self):
        path = _figures_pdf(self.p("t.pdf"), [
            (self.SIZES[0], "image 1", "image"),
            (self.SIZES[1], None, "image"),
            (self.SIZES[2], "Bar chart of enrollment", "image")])
        self.drafting(["Enrollment by year, 2019 to 2024.",
                       "A campus map with the library marked."])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual((res["wanted"], res["drafted"], res["replaced"]),
                         (2, 2, 1))
        self.assertEqual(len(self.asked), 2)
        s = self.walk(path)
        self.assertEqual((s["figures"], s["figures_alt"],
                          s["figures_placeholder"]), (3, 3, 0))
        with _pikepdf.open(path) as pdf:
            alts = sorted(str(o.Alt) for o in pdf.objects
                          if isinstance(o, _pikepdf.Dictionary)
                          and o.get("/S") == _pikepdf.Name.Figure)
        self.assertIn("Bar chart of enrollment", alts)
        manual, review = [], []
        M.tree_alt_steps(res, manual, review)
        self.assertEqual(review, [M.drafted_step(2, 1)])
        self.assertEqual(manual, [])

    def test_a_draft_that_is_itself_a_placeholder_is_not_written(self):
        path = _figures_pdf(self.p("t.pdf"),
                            [(self.SIZES[0], None, "image")])
        before = Path(path).read_bytes()
        self.drafting(["Image"])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual((res["drafted"], res["rejected"],
                          res["rejected_example"]), (0, 1, "Image"))
        self.assertEqual(Path(path).read_bytes(), before)
        manual, review = [], []
        M.tree_alt_steps(res, manual, review)
        self.assertIn("1 AI draft(s) were themselves placeholder text, such "
                      "as “Image”, and were not written", manual)

    def test_the_same_picture_is_asked_about_once(self):
        """One image object drawn by two Figures, at two sizes."""
        path = _figures_pdf(self.p("t.pdf"), [
            ((72, 500, 100, 80), None, "shared"),
            ((300, 300, 50, 40), None, "shared")])
        self.drafting(["A seal of the university."])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual((res["drafted"], res["shared"]), (2, 1))

    def test_the_per_file_limit_is_counted_and_said(self):
        path = _figures_pdf(self.p("t.pdf"),
                            [(r, None, "image") for r in self.SIZES[:3]])
        self.drafting([])
        ctx = self.ctx(budget=2)
        res = M.draft_tree_alt(path, ctx, self.said.append)
        self.assertEqual((len(self.asked), res["drafted"],
                          res["over_budget"], ctx["over_budget"]),
                         (2, 2, 1, 1))
        row, manual, review = {}, [], []
        M.apply_ai_results(row, ctx, manual, review)
        self.assertIn("1 alt-text draft(s) not requested — this run "
                      "drafts at most 2 per file (Alt-text drafts per "
                      "file); process the output again to draft the rest",
                      manual)
        # The output, processed again, asks only about what is left.
        self.drafting([])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual((res["wanted"], len(self.asked)), (1, 1))

    def test_a_page_drawn_in_slices_is_not_sent(self):
        strips = [((72, 600 - 22 * i, 468, 20), "image %d" % i, "image")
                  for i in range(4)]
        path = _figures_pdf(self.p("t.pdf"), strips)
        self.drafting([])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual((res["strips"], res["strip_pages"],
                          len(self.asked)), (4, 1, 0))
        manual, review = [], []
        M.tree_alt_steps(res, manual, review)
        self.assertTrue(any(m.startswith("4 figure(s) on 1 page(s) are "
                                         "page-wide strips") for m in manual))
        # Two are not slices: they are asked about like any figure.
        path = _figures_pdf(self.p("u.pdf"), [
            ((72, 600, 468, 20), None, "image"),
            ((72, 560, 468, 24), None, "image")])
        self.drafting([])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual((res["strips"], len(self.asked)), (0, 2))

    def _artifact_checks(self, path, before_figs):
        s = self.walk(path)
        self.assertEqual(s["figures"], before_figs - 1)
        self.assertEqual((s["untagged_pages"], s["orphans"]), (0, 0))
        self.assertEqual(M.tag_verdict(s)[0], "Yes")
        with _pikepdf.open(path) as pdf:
            ops = [str(i.operator) for i in
                   _pikepdf.parse_content_stream(pdf.pages[0])
                   if not isinstance(i, _pikepdf.ContentStreamInlineImage)]
            tree = pdf.Root.StructTreeRoot
            entry = M._parent_tree_entry(tree, 0)
            self.assertIsNone(entry[1])
        self.assertEqual(ops.count("BMC"), 1)

    def test_a_line_becomes_an_artifact_without_asking(self):
        for kind in ("image", "inline"):
            with self.subTest(kind=kind):
                path = _figures_pdf(self.p(kind + ".pdf"), [
                    ((300, 420, 49, 0.6), "image 1", kind),
                    (self.SIZES[0], None, "image")])
                self.drafting(["A seal of the university."])
                res = M.draft_tree_alt(path, self.ctx(), self.said.append)
                self.assertEqual((res["lines"], res["artifacts"],
                                  res["drafted"], len(self.asked)),
                                 (1, 1, 1, 1))
                self._artifact_checks(path, 2)

    def test_a_decorative_reply_becomes_an_artifact(self):
        for kids_tree in (False, True):
            with self.subTest(kids_tree=kids_tree):
                path = _figures_pdf(self.p("d%d.pdf" % kids_tree), [
                    (self.SIZES[0], None, "image"),
                    (self.SIZES[1], None, "image")], kids_tree=kids_tree)
                self.drafting(["", "A campus map."])
                res = M.draft_tree_alt(path, self.ctx(), self.said.append)
                self.assertEqual((res["decorative"], res["artifacts"],
                                  res["drafted"]), (1, 1, 1))
                self._artifact_checks(path, 2)
                manual, review = [], []
                M.tree_alt_steps(res, manual, review)
                self.assertIn("1 figure(s) were made artifacts (decoration) "
                              "— 1 the AI judged decorative, 0 that are "
                              "only lines; confirm each", review)

    def test_nothing_is_saved_when_the_check_after_writing_finds_worse(self):
        path = _figures_pdf(self.p("t.pdf"),
                            [(self.SIZES[0], None, "image")])
        before = Path(path).read_bytes()
        self.drafting(["A campus map."])
        real = M._tree_no_worse
        M._tree_no_worse = lambda *a: "untagged pages 0 → 1"
        try:
            res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        finally:
            M._tree_no_worse = real
        self.assertEqual((res["drafted"], res["rolled_back"]),
                         (0, "untagged pages 0 → 1"))
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertFalse(os.path.exists(path + ".alt.tmp"))
        manual, review = [], []
        M.tree_alt_steps(res, manual, review)
        self.assertEqual(manual, ["Alt text drafted into the tags was not "
                                  "saved — the check after writing "
                                  "found untagged pages 0 → 1"])

    def test_the_check_after_writing_is_real(self):
        """The real _tree_no_worse, on a real walk: a Figure made an
        artifact on purpose is not "worse"; one more is."""
        before = {"elements": 5, "figures_alt": 1, "untagged_pages": 0}
        self.assertEqual(M._tree_no_worse(before, {"elements": 4,
                         "figures_alt": 1, "untagged_pages": 0}, 0, 1), "")
        self.assertIn("elements 5 → 3", M._tree_no_worse(before, {
            "elements": 3, "figures_alt": 1, "untagged_pages": 0}, 0, 1))
        self.assertIn("untagged pages 0 → 1", M._tree_no_worse(before, {
            "elements": 5, "figures_alt": 2, "untagged_pages": 1}, 1))

    def test_content_marked_inside_a_form_is_not_located(self):
        path = _figures_pdf(self.p("t.pdf"),
                            [(self.SIZES[0], "image 1", "stm")])
        self.drafting([])
        res = M.draft_tree_alt(path, self.ctx(), self.said.append)
        self.assertEqual((res["wanted"], res["unlocated"], len(self.asked)),
                         (1, 1, 0))

    def test_a_stop_between_requests_leaves_the_file_as_it_was(self):
        path = _figures_pdf(self.p("t.pdf"),
                            [(r, None, "image") for r in self.SIZES[:2]])
        before = Path(path).read_bytes()
        self.drafting([])
        checks = []

        def check():
            checks.append(1)
            if len(checks) == 2:
                raise M.StopRequested()
        with self.assertRaises(M.StopRequested):
            M.draft_tree_alt(path, self.ctx(), self.said.append, check)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertFalse(os.path.exists(path + ".alt.tmp"))

    def test_a_failed_request_leaves_the_other_figures(self):
        path = _figures_pdf(self.p("t.pdf"),
                            [(r, None, "image") for r in self.SIZES[:2]])
        self.drafting([M.AIError("connection reset"), "A campus map."])
        ctx = self.ctx()
        res = M.draft_tree_alt(path, ctx, self.said.append)
        self.assertEqual((res["failed"], res["drafted"], ctx["alt_failed"]),
                         (1, 1, 1))
        self.assertEqual(self.walk(path)["figures_alt"], 1)


@needs_pdf
class TreeAltProcess(_Drafts, _Quiet):
    """The process mode drafts into an existing tree, whatever the file's
    visibility; Evaluate sends nothing."""

    def fixture(self):
        return _figures_pdf(self.p("t.pdf"), [
            ((72, 500, 100, 80), "image 1", "image"),
            ((300, 500, 120, 60), None, "image")])

    def test_process_drafts_into_the_existing_tree(self):
        self.drafting(["Enrollment by year.", "A campus map."])
        row = self.one(self.fixture(), "auto", ep("gemini"), ai_alt=True)
        self.assertEqual(len(self.asked), 2)
        self.assertEqual((row["tagged"], row["alt_drafted"],
                          row["alt_missing"]), ("Yes", 2, 0))
        self.assertIn(M.drafted_step(2, 1), row["next"])
        self.assertTrue(any("Alt text into the existing tags: 2 of 2"
                            in m for m in self.said))

    def test_a_hidden_file_is_drafted_like_any_other(self):
        """1.16.0: a file the downloader marks hidden and restricted is
        sent; before, the gate held its alt text back."""
        self.drafting(["Enrollment by year.", "A campus map."])
        path = self.fixture()
        run = os.path.join(self.tmp, "run")
        os.makedirs(run, exist_ok=True)
        entry = M._entry(path, "t.pdf", {"record": True,
                                         "visibility": "hidden",
                                         "access": "restricted"})
        row = M.process_one(entry, 1, _cfg("auto", run, ai_alt=True),
                            ep("gemini"), run)
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(row["alt_drafted"], 2)
        self.assertNotIn("gate_held", row)

    def test_evaluate_sends_nothing(self):
        self.drafting([])
        row = self.one(self.fixture(), "evaluate", ep("gemini"), ai_alt=True)
        self.assertEqual(self.asked, [])
        self.assertEqual(row["alt_missing"], 2)

    def test_the_run_s_limit_reaches_the_tree(self):
        self.drafting([])
        row = self.one(self.fixture(), "auto", ep("gemini"), ai_alt=True,
                       alt_limit=1)
        self.assertEqual((len(self.asked), row["alt_drafted"],
                          row["alt_missing"]), (1, 1, 1))
        self.assertIn("this run drafts at most 1 per file", row["next"])


class AltLimitField(unittest.TestCase):
    """Alt-text drafts per file: one function validates it, the start
    endpoint calls it, the page sends and keeps it. ValidateStart's
    fixture, without running its tests a second time."""

    setUp = ValidateStart.setUp
    req = ValidateStart.req

    def test_the_field_is_parsed_and_named(self):
        self.assertEqual(M.parse_alt_limit(None), (25, ""))
        self.assertEqual(M.parse_alt_limit(" 40 "), (40, ""))
        for bad in ("", "0", "501", "x"):
            limit, err = M.parse_alt_limit(bad)
            self.assertIsNone(limit, bad)
            self.assertIn("Alt-text drafts per file", err)

    def test_the_start_endpoint_uses_it(self):
        msg, cfg, _ep = M.validate_start(self.req(alt_limit="40"),
                                         self.model, self.tools, self.ai)
        self.assertEqual((msg, cfg["alt_limit"]), ("", 40))
        msg, cfg, _ep = M.validate_start(self.req(alt_limit="0"),
                                         self.model, self.tools, self.ai)
        self.assertIn("Alt-text drafts per file", msg)
        self.assertIsNone(cfg)
        self.assertEqual(M.new_ai_ctx({"alt_limit": 40}, ep("gemini"))
                         ["budget"], [40])

    def test_the_page_sends_and_keeps_it(self):
        """SOURCE check, said so (the start body is built in a click
        handler)."""
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="aialtmax"', "alt_limit:aialtmax.value.trim()",
                      "aialtmax.disabled=!has;"):
            self.assertIn(token, page)
        self.assertIn("aialtmax", M.FORM_FIELDS)


@needs_pdf
class LimitInEveryPath(_Drafts, _Quiet):
    """The per-file limit is counted wherever a draft is not asked for
    because of it — Auto-tag's drafts and Word's as well as the tree's."""

    def test_auto_tag_counts_what_the_limit_held_back(self):
        path = _plain_pdf(self.p("u.pdf"))
        ctx = self.ctx(budget=0)
        alt_fn, _n = M._pdf_alt_fn(path, ctx, self.said.append)
        self.assertIsNone(alt_fn(0, "/Im0"))
        self.assertEqual(ctx["over_budget"], 1)

    @needs_office
    def test_word_counts_what_the_limit_held_back(self):
        import docx
        d = docx.Document()
        d.add_picture(io.BytesIO(_png()))
        path = self.p("d.docx")
        d.save(path)
        ctx = self.ctx(budget=0)
        res = M.process_docx(path, self.p("o.docx"), "", ctx, lambda m: None)
        self.assertEqual((res["alt_missing"], ctx["over_budget"]), (1, 1))


def _ast_named(path, name):
    import ast
    tree = ast.parse(Path(path).read_text(encoding="utf-8"))
    for node in tree.body:
        if getattr(node, "name", None) == name:
            return ast.dump(node)
        if isinstance(node, ast.Assign) and any(
                getattr(t, "id", None) == name for t in node.targets):
            return ast.dump(node)
    return None


class VeraPDF(unittest.TestCase):
    """The adapter, against a real veraPDF 1.30.3 PDF/UA-1 report captured
    on a word-processor fixture (its path reduced to the file name and its
    timestamps zeroed; the parser reads neither)."""

    def test_the_real_report_is_read(self):
        r = M.parse_verapdf_json(REAL_VERAPDF_UA1)
        self.assertEqual((r["version"], r["compliant"], r["failed_rules"]),
                         ("1.30.3", False, 2))
        self.assertEqual([x[0] for x in r["rules"]], ["5-1", "7.3-1"])

    def test_a_real_rule_failure_is_manual_work(self):
        row, manual, review = {}, [], []
        M.apply_verapdf(row, M.parse_verapdf_json(REAL_VERAPDF_UA1),
                        manual, review)
        self.assertEqual(row["checked_by"],
                         "veraPDF 1.30.3 PDF/UA-1 + structure walk")
        self.assertEqual(row["rule_failures"], "5-1 ×1; 7.3-1 ×1")
        self.assertEqual(len(manual), 1)
        self.assertIn("1 rule(s) failed", manual[0])

    def test_only_the_identifier_missing_is_review_not_manual(self):
        """Derived from the real report by removing its 7.3-1 summary, so
        the shape is veraPDF's own."""
        data = json.loads(REAL_VERAPDF_UA1)
        det = data["report"]["jobs"][0]["validationResult"][0]["details"]
        det["ruleSummaries"] = [r for r in det["ruleSummaries"]
                                if r["clause"] == "5"]
        det["failedRules"] = 1
        row, manual, review = {}, [], []
        M.apply_verapdf(row, M.parse_verapdf_json(json.dumps(data)),
                        manual, review)
        self.assertEqual(manual, [])
        self.assertIn("only the PDF/UA identifier is missing", review[0])

    def _run(self, code, out=b"", err=b"", launcher="/x/verapdf",
             path="/tmp/a.pdf"):
        seen = []
        real = M.subprocess.run

        def fake(args, **kw):
            seen.append(args)
            return types.SimpleNamespace(returncode=code, stdout=out,
                                         stderr=err)
        M.subprocess.run = fake
        try:
            return M.verapdf_check(path, launcher), seen
        finally:
            M.subprocess.run = real

    def test_verapdf_is_run_as_documented(self):
        result, seen = self._run(1, REAL_VERAPDF_UA1.encode("utf-8"))
        self.assertEqual(seen, [["/x/verapdf", "-f", "ua1", "--format",
                                 "json", "/tmp/a.pdf"]])
        self.assertEqual(result["error"], "")

    def test_an_unexpected_exit_is_reported_as_itself(self):
        result, _seen = self._run(7, err=b"warning\nboom")
        self.assertEqual(result, {"error": "exit 7: boom"})
        result, _seen = self._run(1, b"not json")
        self.assertEqual(result["error"],
                         "its report could not be read (JSONDecodeError)")

    def test_a_batch_launcher_never_gets_a_dangerous_path(self):
        result, seen = self._run(0, launcher="C:/v/verapdf.bat",
                                 path="C:/a&b.pdf")
        self.assertEqual(seen, [])
        self.assertIn("not run", result["error"])

    def test_the_launcher_is_found_from_the_environment(self):
        tmp = tempfile.mkdtemp()
        exe = os.path.join(tmp, "verapdf")
        Path(exe).write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(exe, 0o755)
        old = os.environ.get("DC_VERAPDF")
        os.environ["DC_VERAPDF"] = exe
        try:
            self.assertEqual(M.find_verapdf(), exe)
        finally:
            if old is None:
                os.environ.pop("DC_VERAPDF", None)
            else:
                os.environ["DC_VERAPDF"] = old

    def test_the_summary_lists_each_failed_rule(self):
        r = M.parse_verapdf_json(REAL_VERAPDF_UA1)
        pairs = dict(M._verapdf_summary([
            {"format": "PDF", "checked_by": "x", "verapdf": r}]))
        self.assertIn("1 of 1 PDF(s) checked", pairs["veraPDF (PDF/UA-1)"])
        self.assertTrue(pairs["  PDF/UA-1 rule 7.3-1"].startswith(
            "1 file(s) — Figure tags shall include"))

    @needs_pdf
    def test_the_row_names_what_checked_it(self):
        tmp = tempfile.mkdtemp()
        path = _tagged_pdf(os.path.join(tmp, "t.pdf"))
        real = (M.verapdf_check, M.log)
        M.verapdf_check = lambda p, launcher, flavour="ua1": \
            M.parse_verapdf_json(REAL_VERAPDF_UA1)
        M.log = lambda *a: None
        try:
            row = M.process_one(M._entry(path, "t.pdf"), 1,
                                _cfg("evaluate", tmp, verapdf="/x/verapdf"),
                                None, tmp)
        finally:
            M.verapdf_check, M.log = real
        self.assertEqual(row["checked_by"],
                         "veraPDF 1.30.3 PDF/UA-1 + structure walk")
        self.assertEqual(row["rule_failures"], "5-1 ×1; 7.3-1 ×1")


class PageControls(unittest.TestCase):

    def test_the_page_sends_and_keeps_the_new_settings(self):
        """SOURCE check, said so (the start body is built in a click
        handler): veraPDF's box exists, is sent, and is remembered; the
        override went with the gate (1.16.0)."""
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="vpdf"', "verapdf:$('vpdf').checked"):
            self.assertIn(token, page)
        for token in ("aioverride", "ai_override", "gatehint", "AI Gate"):
            self.assertNotIn(token, page)
        self.assertIn("vpdf", M.FORM_FIELDS)
        self.assertNotIn("aioverride", M.FORM_FIELDS)

# ---------------------------------------------------------------------------
# The detectors (headings and tables): structure only, nothing changed.
# ---------------------------------------------------------------------------
def _detect_pdf(path, pages, rolemap=None):
    """A tagged file built item by item, one list per page, every element a
    child of Document in the order given (so two Table items in a row are
    adjacent siblings): (role, size) is text shown at that size; ("Scaled",
    role, size, k) the same through a cm of k; ("Tm", role, size, k) the
    same through a text matrix of k; ("Table", ["HD", "DD"]) a table, one
    string per row, H a TH cell and D a TD; ("Img", role[, alt]) an image
    drawn in that element."""
    P = _pikepdf
    pdf = P.new()
    font = _font(pdf)
    img = _image(pdf)
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    if rolemap:
        tree.RoleMap = P.Dictionary({"/" + k: P.Name("/" + v)
                                     for k, v in rolemap.items()})
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name.Document, P=tree))
    kids = []

    def elem(role, pg, k, parent=doc):
        return pdf.make_indirect(P.Dictionary(
            Type=P.Name.StructElem, S=P.Name("/" + role), P=parent, Pg=pg,
            K=k))

    for items in pages:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(Font=P.Dictionary(F1=font),
                                      XObject=P.Dictionary(Im0=img))
        pg = page.obj
        parts, mcid, y = [], 0, 760

        def shown(size, mc, before=b"", after=b"", tm=None):
            y_ = 760 - 12 * (mc + 1)
            place = (b"%d 0 0 %d 72 %d Tm" % (tm, tm, y_) if tm else
                     b"72 %d Td" % y_)
            return (b"/Span <</MCID %d>> BDC " % mc + before +
                    b"BT /F1 %d Tf " % size + place + b" (x) Tj ET" + after
                    + b" EMC")
        for it in items:
            kind = it[0]
            if kind == "Table":
                rows = []
                for spec in it[1]:
                    cells = []
                    for c in spec:
                        parts.append(shown(10, mcid))
                        cells.append(elem("TH" if c == "H" else "TD", pg,
                                          mcid))
                        mcid += 1
                    rows.append(pdf.make_indirect(P.Dictionary(
                        Type=P.Name.StructElem, S=P.Name.TR,
                        K=P.Array(cells))))
                kids.append(pdf.make_indirect(P.Dictionary(
                    Type=P.Name.StructElem, S=P.Name.Table, P=doc,
                    K=P.Array(rows))))
            elif kind == "Img":
                parts.append(b"/Span <</MCID %d>> BDC q 50 0 0 50 72 300 cm "
                             b"/Im0 Do Q EMC" % mcid)
                el = elem(it[1], pg, mcid)
                if len(it) > 2:
                    el.Alt = P.String(it[2])
                kids.append(el)
                mcid += 1
            elif kind == "Scaled":
                k = it[3]
                parts.append(shown(it[2], mcid, b"q %d 0 0 %d 0 0 cm " % (k, k),
                                   b" Q"))
                kids.append(elem(it[1], pg, mcid))
                mcid += 1
            elif kind == "Tm":
                parts.append(shown(it[2], mcid, tm=it[3]))
                kids.append(elem(it[1], pg, mcid))
                mcid += 1
            else:
                parts.append(shown(it[1], mcid))
                kids.append(elem(it[0], pg, mcid))
                mcid += 1
        page.Contents = pdf.make_stream(b"\n".join(parts) or b" ")
    doc.K = P.Array(kids)
    tree.K = doc
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.Root.Lang = P.String("en-US")
    pdf.docinfo["/Title"] = "Fixture"
    pdf.save(path)
    return path


BODY = [("P", 12), ("P", 12)]


@needs_pikepdf
class Detectors(_Quiet):

    def found(self, pages, **kw):
        path = _detect_pdf(self.p("d{}.pdf".format(len(os.listdir(
            self.tmp)))), pages, **kw)
        with _pikepdf.open(path) as pdf:
            return M.structure_findings(pdf)

    def ids(self, found):
        return [f["detector"] for f in found]

    def test_no_headings_in_more_than_one_page(self):
        self.assertEqual(self.ids(self.found([BODY, BODY])),
                         ["no-headings"])
        self.assertEqual(self.ids(self.found([BODY])), [])

    def test_heuristic_tags_are_not_said_to_have_no_headings(self):
        path = _detect_pdf(self.p("h.pdf"), [BODY, BODY])
        with _pikepdf.open(path) as pdf:
            self.assertEqual(M.structure_findings(pdf, heuristic=True), [])

    def test_few_headings_is_more_than_twenty_pages_a_heading(self):
        many = [[("H1", 12)] + BODY] + [BODY] * 20      # 21 pages, 1 heading
        self.assertIn("few-headings", self.ids(self.found(many)))
        self.assertNotIn("few-headings", self.ids(self.found(many[:20])))

    def test_first_heading_below_h1_names_its_page_and_element(self):
        found = self.found([BODY, [("H2", 14)] + BODY])
        hit = [f for f in found if f["detector"] == "first-heading-not-h1"]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["page"], 2)
        self.assertEqual(hit[0]["element"], "#3 H2")   # Document is #0

    def test_a_skipped_level_and_one_that_is_not(self):
        self.assertIn("skipped-level", self.ids(self.found(
            [[("H1", 14)] + BODY + [("H3", 12)] + BODY])))
        for heads in (("H1", "H2", "H3"), ("H1", "H2", "H3", "H1")):
            page = []
            for h in heads:
                page += [(h, 14)] + BODY
            self.assertNotIn("skipped-level", self.ids(self.found([page])))

    def test_too_many_headings(self):
        flood = [[("H1", 12)] * 20 + [("P", 12)] * 10]
        self.assertIn("too-many-headings", self.ids(self.found(flood)))
        fine = [[("H1", 12)] * 20 + [("P", 12)] * 100]
        self.assertNotIn("too-many-headings", self.ids(self.found(fine)))

    def test_a_heading_on_a_page_of_its_own(self):
        found = self.found([[("H1", 14)] + BODY, [("H1", 14)],
                            [("H2", 14)] + BODY])
        hit = [f for f in found if f["detector"] == "heading-on-own-page"]
        self.assertEqual([f["page"] for f in hit], [2])
        self.assertIn("check the level and the parent heading",
                      hit[0]["observed"])

    def test_the_largest_text_on_the_first_page(self):
        self.assertIn("largest-text-not-heading", self.ids(self.found(
            [[("P", 20)] + BODY + BODY])))
        self.assertNotIn("largest-text-not-heading", self.ids(self.found(
            [[("H1", 20)] + BODY + BODY])))
        # a title set at body size is not seen by size — said in the code
        self.assertNotIn("largest-text-not-heading", self.ids(self.found(
            [[("P", 12)] + BODY + BODY])))

    def test_text_size_follows_the_cm_and_the_text_matrix(self):
        for kind in ("Scaled", "Tm"):
            found = self.found([[(kind, "P", 10, 2)] + BODY + BODY])
            hit = [f for f in found
                   if f["detector"] == "largest-text-not-heading"]
            self.assertEqual(len(hit), 1, kind)
            self.assertIn("(20 pt;", hit[0]["observed"], kind)

    def test_the_rolemap_is_resolved(self):
        found = self.found([[("Heading3", 14)] + BODY],
                           rolemap={"Heading3": "H3"})
        self.assertEqual(self.ids(found), ["first-heading-not-h1"])
        self.assertEqual(found[0]["element"], "#1 Heading3 (H3)")

    def test_tables_one_by_one(self):
        sep = ("P", 12)
        found = self.found([[("H1", 14), ("Table", ["DD", "DD"]), sep,
                             ("Table", ["HH"]), sep,
                             ("Table", ["HH", "DD"])]])
        self.assertEqual(sorted(self.ids(found)), sorted([
            "table-no-header-cells", "table-header-cells-only",
            "one-row-table"]))

    def test_adjacent_tables_are_one_split_table(self):
        found = self.found([[("H1", 14), ("Table", ["HH"]),
                             ("Table", ["DD"]), ("Table", ["DD", "DD"]),
                             ("P", 12)]])
        self.assertEqual(self.ids(found), ["split-table"])
        self.assertIn("3 adjacent tagged tables, page 1: 4 row(s) (2 of "
                      "one row), 2 TH, 6 TD", found[0]["observed"])

    def test_one_row_tables_on_one_page(self):
        sep = ("P", 12)
        page = [("H1", 14)]
        for _ in range(3):
            page += [("Table", ["HD"]), sep]
        found = self.found([page])
        self.assertEqual(self.ids(found).count("one-row-table"), 3)
        self.assertEqual(self.ids(found).count("one-row-tables-on-page"), 1)
        page = [("H1", 14), ("Table", ["HD"]), sep, ("Table", ["HD"]), sep]
        self.assertNotIn("one-row-tables-on-page",
                         self.ids(self.found([page])))

    def test_an_image_drawn_in_text(self):
        base = [("H1", 14)] + BODY
        hit = self.found([base + [("Img", "P")]])
        self.assertEqual(self.ids(hit), ["image-in-text"])
        self.assertEqual(hit[0]["page"], 1)
        for clean in (("Img", "Figure"), ("Img", "P", "A chart of sales")):
            self.assertEqual(self.ids(self.found([base + [clean]])), [])

    def test_findings_are_in_detector_order(self):
        found = self.found([[("Img", "P"), ("H3", 12), ("Table", ["DD"]),
                             ("P", 12), ("Table", ["DD"]), ("P", 12)]]
                           + [BODY])
        order = [d for d, _w in M.DETECTORS]
        got = [order.index(d) for d in self.ids(found)]
        self.assertEqual(got, sorted(got))

    def test_every_detector_the_code_names_is_described(self):
        """Count the group: every string passed to add() in
        structure_findings() is a DETECTORS id, and every id is passed."""
        import ast
        with open(M.__file__, encoding="utf-8") as fh:
            src = fh.read()
        fn = next(n for n in ast.walk(ast.parse(src))
                  if isinstance(n, ast.FunctionDef)
                  and n.name == "structure_findings")
        named = {c.args[0].value for c in ast.walk(fn)
                 if isinstance(c, ast.Call) and getattr(c.func, "id", "")
                 == "add" and c.args and isinstance(c.args[0], ast.Constant)}
        self.assertEqual(named, {d for d, _w in M.DETECTORS})

    def test_findings_word(self):
        found = [{"detector": "split-table"}, {"detector": "no-headings"},
                 {"detector": "split-table"}]
        self.assertEqual(M.findings_word(found),
                         "no-headings ×1; split-table ×2")


@needs_pdf
class DetectorsInTheRun(_Quiet):

    def test_evaluate_reports_the_findings(self):
        row = self.one(_detect_pdf(self.p("e.pdf"), [BODY, BODY]))
        self.assertEqual(row["detectors"], "no-headings ×1")
        self.assertEqual(len(row["findings"]), 1)
        self.assertIn("1 detector finding(s) on the structure "
                      "(no-headings ×1) — see the Detectors sheet",
                      row["next"])

    def test_process_reads_them_from_the_output(self):
        """The pair: the processing path, not only Evaluate."""
        row = self.one(_detect_pdf(self.p("q.pdf"), [BODY, BODY]), "auto")
        self.assertEqual(row["status"], "Processed")
        self.assertEqual(row["detectors"], "no-headings ×1")
        real = M.structure_findings
        M.structure_findings = lambda pdf, heuristic=False: []
        try:
            row = self.one(_detect_pdf(self.p("r.pdf"), [BODY, BODY]),
                           "auto")
        finally:
            M.structure_findings = real
        self.assertEqual(row["detectors"], "")

    def test_an_untagged_pdf_is_not_read(self):
        row = self.one(_plain_pdf(self.p("u.pdf")))
        self.assertIsNone(row["findings"])
        self.assertNotIn("detector", row["next"])

    def test_heuristic_tags_add_no_no_headings_finding(self):
        row = self.one(_plain_pdf(self.p("v.pdf")), "auto")
        self.assertEqual(row["tagged"], "Yes (heuristic)")
        self.assertNotIn("no-headings", row["detectors"])

    def test_a_detector_that_fails_costs_the_findings_not_the_row(self):
        real = M.structure_findings

        def broken(pdf, heuristic=False):
            raise ValueError("planted")
        M.structure_findings = broken
        try:
            row = self.one(_detect_pdf(self.p("b.pdf"), [BODY, BODY]))
        finally:
            M.structure_findings = real
        self.assertEqual(row["status"], "Evaluated")
        self.assertIn("could not read the structure tree (ValueError: "
                      "planted)", row["next"])
        self.assertEqual(row["findings"], [])

    def _workbook(self, paths):
        import openpyxl
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        cfg = _cfg("evaluate", out, source="test",
                   entries=[M._entry(p, os.path.basename(p)) for p in paths])
        M.process_worker({"branding": {}}, cfg, None)
        found = [f for f in os.listdir(out) if f.startswith("DC_OCR_Report")
                 and f.endswith(".xlsx")]
        self.assertEqual(len(found), 1, found)
        return openpyxl.load_workbook(os.path.join(out, found[0]))

    def test_the_workbook_has_a_detectors_sheet(self):
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            self.skipTest("openpyxl not installed")
        book = self._workbook([
            _detect_pdf(self.p("a.pdf"), [BODY, BODY]),
            _detect_pdf(self.p("b.pdf"), [[("H1", 14), ("Table", ["DD"]),
                                           ("Table", ["DD"])]])])
        sheet = book["Detectors"]
        self.assertEqual([c.value for c in sheet[1]], M.DETECTOR_HEADERS)
        rows = [[c.value for c in r] for r in sheet.iter_rows(min_row=2)]
        self.assertEqual([r[4] for r in rows],
                         ["no-headings", "split-table"])
        self.assertEqual(rows[1][2], 1)
        self.assertEqual(rows[1][3], "#2 Table")
        files = book["Files"]
        col = M.REPORT_HEADERS.index("Detector Findings") + 1
        self.assertEqual(files.cell(row=2, column=col).value,
                         "no-headings ×1")
        summary = {r[0].value: r[1].value for r in book["Summary"].iter_rows()}
        self.assertIn("2 finding(s) in 2 of 2 tagged PDF(s) read",
                      summary["Detectors (structure)"])
        self.assertIn("1 in 1 file(s)", summary["  split-table"])
        self.assertEqual(summary["  Page and Element"], M.DETECTOR_NOTE)

    def test_no_finding_is_said_and_no_tagged_pdf_means_no_sheet(self):
        try:
            import openpyxl  # noqa: F401
        except ImportError:
            self.skipTest("openpyxl not installed")
        book = self._workbook([_detect_pdf(self.p("c.pdf"),
                                           [[("H1", 14)] + BODY])])
        rows = [[c.value for c in r]
                for r in book["Detectors"].iter_rows(min_row=2)]
        self.assertEqual(rows[0][4], "(none)")
        summary = {r[0].value: r[1].value for r in book["Summary"].iter_rows()}
        self.assertEqual(summary["  Detector findings"], "none")
        import shutil
        shutil.rmtree(os.path.join(self.tmp, "out"))
        book = self._workbook([_plain_pdf(self.p("p.pdf"))])
        self.assertNotIn("Detectors", book.sheetnames)

class ToolReport(unittest.TestCase):
    """1.14.0: the Local tools chips gain Java and say what was observed
    when a program is found but cannot be used (DC-TOOLS)."""

    def _with(self, infos, verapdf=""):
        real = (M.tool_check, M.find_verapdf)

        def fake(name, *a, **kw):
            base = {"name": name, "present": False, "path": "",
                    "on_path": False, "version": "", "major": None,
                    "error": ""}
            base.update(infos.get(name, {}))
            return base
        M.tool_check = fake
        M.find_verapdf = lambda: verapdf
        try:
            return M.tool_report()
        finally:
            M.tool_check, M.find_verapdf = real

    def test_a_java_too_old_is_named_and_not_counted(self):
        tools, notes = self._with({
            "java": {"present": True, "path": "/j/java",
                     "version": "1.8.0_381", "major": 8},
            "tesseract": {"present": True, "path": "/x/tesseract",
                          "version": "5.3.4", "major": 5},
            "ghostscript": {"present": True, "path": "/usr/bin/gs",
                            "on_path": True, "version": "10.02.1",
                            "major": 10}}, verapdf="/v/verapdf")
        self.assertEqual(tools["java"], "")
        self.assertIn("older than 11", notes["java"])
        self.assertTrue(notes["tesseract"].startswith("found at /x/tesseract"))
        self.assertNotIn("ghostscript", notes)
        self.assertEqual(notes["verapdf"], "found, but no Java 11 or later "
                                           "was found on this computer")

    def test_a_usable_java_is_its_version(self):
        tools, notes = self._with({
            "java": {"present": True, "path": "/j/java", "on_path": True,
                     "version": "21.0.2", "major": 21}}, verapdf="/v/verapdf")
        self.assertEqual(tools["java"], "21.0.2")
        self.assertEqual(tools["verapdf"], "/v/verapdf")
        self.assertNotIn("java", notes)
        self.assertNotIn("verapdf", notes)

    def test_no_java_and_no_verapdf_are_absences_not_notes(self):
        tools, notes = self._with({})
        self.assertEqual(tools["java"], "")
        self.assertEqual(notes, {})

    def test_tool_status_is_the_report_s_tools(self):
        real = M.tool_report
        M.tool_report = lambda: ({"java": "21"}, {"java": "x"})
        try:
            self.assertEqual(M.tool_status(), {"java": "21"})
        finally:
            M.tool_report = real

    def test_find_verapdf_is_the_shared_search(self):
        real = M.tool_find
        M.tool_find = lambda name, *a, **kw: (
            ("/y/" + name, False) if name == "verapdf" else ("", False))
        try:
            self.assertEqual(M.find_verapdf(), "/y/verapdf")
        finally:
            M.tool_find = real

    def test_re_check_tools_sends_and_keeps_the_notes(self):
        """The page's Re-check tools, through the module's own handler:
        the reply carries the notes, and so does the state the page polls."""
        import threading
        import urllib.request as ur
        from http.server import ThreadingHTTPServer
        session = M.load_session(Path("/nonexistent/session.json"))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), M.make_handler(
            session, M.build_page(session)))
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        opener = ur.build_opener(ur.ProxyHandler({}))
        real = M.tool_report
        M.tool_report = lambda: ({"java": ""}, {"java": "Java 1.8 is old"})
        host = {"Content-Type": "application/json",
                "Host": "127.0.0.1:{}".format(port)}
        try:
            req = ur.Request("http://127.0.0.1:{}/api/tools/check".format(
                port), data=b"{}", headers=host, method="POST")
            with opener.open(req, timeout=10) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            req = ur.Request("http://127.0.0.1:{}/api/state".format(port),
                             headers=host)
            with opener.open(req, timeout=10) as resp:
                state = json.loads(resp.read().decode("utf-8"))
        finally:
            M.tool_report = real
            srv.shutdown()
            srv.server_close()
        self.assertEqual(out.get("tool_notes"), {"java": "Java 1.8 is old"})
        self.assertEqual(state.get("tool_notes"), {"java": "Java 1.8 is old"})

    def test_the_manifest_names_its_programs(self):
        import ast as _ast
        src = Path(M.__file__).read_text(encoding="utf-8")
        tree = _ast.parse(src)
        man = next(_ast.literal_eval(n.value) for n in tree.body
                   if isinstance(n, _ast.Assign)
                   and getattr(n.targets[0], "id", "") == "MANIFEST")
        self.assertEqual(man["tools"],
                         ["tesseract", "ghostscript", "java", "verapdf"])
        self.assertTrue(set(man["tools"]) <= set(M.TOOL_NAMES))


# Every rule id in veraPDF's PDF/UA-1 profile: each must be placed in a
# named category (none "Other"), so a rule veraPDF reports is never left
# unexplained on a row.
UA1_RULE_IDS = (
    "5-1 5-2 5-3 5-4 5-5 6.1-1 6.2-1 7.1-1 7.1-2 7.1-3 7.1-4 7.1-5 7.1-6 "
    "7.1-7 7.1-8 7.1-9 7.1-10 7.1-11 7.1-12 7.2-2 7.2-3 7.2-4 7.2-5 7.2-6 "
    "7.2-7 7.2-8 7.2-9 7.2-10 7.2-11 7.2-12 7.2-13 7.2-14 7.2-15 7.2-16 "
    "7.2-17 7.2-18 7.2-19 7.2-20 7.2-21 7.2-22 7.2-23 7.2-24 7.2-25 7.2-26 "
    "7.2-27 7.2-28 7.2-29 7.2-30 7.2-31 7.2-32 7.2-33 7.2-34 7.2-36 7.2-37 "
    "7.2-38 7.2-39 7.2-40 7.2-41 7.2-42 7.2-43 7.3-1 7.4.2-1 7.4.4-1 "
    "7.4.4-2 7.4.4-3 7.5-1 7.5-2 7.7-1 7.9-1 7.9-2 7.10-1 7.10-2 7.11-1 "
    "7.15-1 7.16-1 7.18.1-1 7.18.1-2 7.18.1-3 7.18.2-1 7.18.3-1 7.18.4-1 "
    "7.18.4-2 7.18.5-1 7.18.5-2 7.18.6.2-1 7.18.6.2-2 7.18.8-1 7.20-1 "
    "7.20-2 7.21.3.1-1 7.21.3.2-1 7.21.3.3-1 7.21.3.3-2 7.21.3.3-3 "
    "7.21.4.1-1 7.21.4.1-2 7.21.4.2-1 7.21.4.2-2 7.21.5-1 7.21.6-1 "
    "7.21.6-2 7.21.6-3 7.21.6-4 7.21.7-1 7.21.7-2 7.21.8-1").split()


def _vr(rules, flavour="ua1", error=""):
    """A parsed veraPDF result as verapdf_check returns it."""
    if error:
        return {"error": error}
    return {"version": "1.30.3", "profile": "", "compliant": not rules,
            "failed_rules": len(rules), "error": "", "flavour": flavour,
            "rules": [(r, n, "text of " + r) for r, n in rules]}


def _info(**kw):
    info = {"pages": 4, "text_pages": 4, "scan_pages": 0, "verdict": "Yes",
            "encrypted": False, "pdf_version": "1.7"}
    info.update(kw)
    return info


class Triage(unittest.TestCase):
    """1.15.0: rule categories, the kind of PDF, and the class."""

    def test_every_ua1_rule_has_a_named_category(self):
        self.assertEqual(len(UA1_RULE_IDS), len(set(UA1_RULE_IDS)))
        for rule in UA1_RULE_IDS:
            category, tier = M.rule_category(rule, "ua1")
            self.assertNotEqual(category, "Other", rule)
            self.assertIn(tier, ("declaration", "quick", "figures", "deep"),
                          rule)

    def test_ua1_placements_that_decide_a_class(self):
        want = {"5-1": ("PDF/UA identifier", "declaration"),
                "5-2": ("PDF/UA identifier", "quick"),
                "7.1-3": ("Content outside the tags", "deep"),
                "7.1-8": ("Document metadata", "quick"),
                "7.1-9": ("Document metadata", "quick"),
                "7.1-10": ("Document metadata", "quick"),
                "7.1-11": ("Tag structure", "deep"),
                "7.1-5": ("Tag structure", "deep"),
                "7.2-33": ("Language", "quick"),
                "7.2-34": ("Language", "quick"),
                "7.2-22": ("Language", "quick"),
                "7.2-15": ("Tables", "deep"),
                "7.2-17": ("Lists", "deep"),
                "7.2-26": ("Table of contents", "deep"),
                "7.3-1": ("Figures and alt text", "figures"),
                "7.4.2-1": ("Headings", "deep"),
                "7.5-1": ("Tables", "deep"),
                "7.16-1": ("Security settings", "quick"),
                "7.18.1-3": ("Forms", "deep"),
                "7.18.5-2": ("Links", "deep"),
                "7.18.3-1": ("Annotations", "deep"),
                "7.21.7-1": ("Fonts", "deep"),
                "7.21.4.1-1": ("Fonts", "deep"),
                "6.2-1": ("Tagged PDF", "deep")}
        for rule, placed in want.items():
            self.assertEqual(M.rule_category(rule, "ua1"), placed, rule)

    def test_ua2_rules_as_verapdf_reports_them(self):
        """Ids as veraPDF 1.30.3 wrote them in real PDF/UA-2 reports."""
        want = {"5-1": ("PDF/UA identifier", "declaration"),
                "6.1-1": ("PDF version: PDF/UA-2 needs PDF 2.0", "deep"),
                "6.2-1": ("Tagged PDF", "deep"),
                "8.2.1-1": ("Tag structure", "deep"),
                "8.2.2-1": ("Content outside the tags", "deep"),
                "8.2.5.2-1": ("Tag structure", "deep"),
                "8.2.5.28.2-1": ("Figures and alt text", "figures"),
                "8.4.4-1": ("Language", "quick"),
                "8.4.5.5.1-1": ("Fonts", "deep"),
                "8.8-1": ("Links", "deep"),
                "8.11.1-2": ("Document metadata", "quick"),
                "8.11.2-1": ("Document metadata", "quick"),
                "Table 5. StructTreeRoot-Document-1": ("Tag structure",
                                                       "deep")}
        for rule, placed in want.items():
            self.assertEqual(M.rule_category(rule, "ua2"), placed, rule)

    def test_a_rule_it_cannot_place_is_never_a_quick_fix(self):
        for flavour in ("ua1", "ua2"):
            self.assertEqual(M.rule_category("99.9-1", flavour),
                             ("Other", "deep"))
        self.assertEqual(M.rule_category("7.2-35", "ua1"), ("Other", "deep"))
        cls, why = M.classify_pdf({"verapdf": _vr([("99.9-1", 1)])},
                                  _info())
        self.assertEqual(cls, M.CLASS_DEEP)
        self.assertIn("Other", why)

    def test_pass_is_said_as_automated_checks_never_accessible(self):
        cls, why = M.classify_pdf({"verapdf": _vr([("5-1", 1)]),
                                   "alt_missing": 0}, _info())
        self.assertEqual(cls, M.CLASS_PASS)
        self.assertTrue(why.startswith("Passes automated checks"))
        self.assertNotIn("accessible", why.lower().replace(
            "accessibility", ""))

    def test_metadata_language_and_a_few_figures_are_a_quick_fix(self):
        row = {"verapdf": _vr([("5-1", 1), ("7.1-10", 1), ("7.2-34", 2),
                               ("7.3-1", 3)]), "alt_missing": 3}
        cls, why = M.classify_pdf(row, _info(), quick_figures=5)
        self.assertEqual(cls, M.CLASS_QUICK)
        for word in ("Document metadata", "Language",
                     "alt text missing on 3 figure(s)"):
            self.assertIn(word, why)
        self.assertNotIn("PDF/UA identifier", why)

    def test_the_figure_limit_is_the_form_s(self):
        row = {"verapdf": _vr([("7.3-1", 6)]), "alt_missing": 6}
        self.assertEqual(M.classify_pdf(row, _info(), 5)[0], M.CLASS_DEEP)
        self.assertEqual(M.classify_pdf(row, _info(), 6)[0], M.CLASS_QUICK)
        one = {"verapdf": _vr([("7.3-1", 1)]), "alt_missing": 1}
        self.assertEqual(M.classify_pdf(one, _info(), 0)[0], M.CLASS_DEEP)
        self.assertIn("more than 0", M.classify_pdf(one, _info(), 0)[1])

    def test_the_walk_s_count_is_used_when_it_is_higher(self):
        """Placeholder alt ("image 18") passes veraPDF and counts as none."""
        row = {"verapdf": _vr([]), "alt_missing": 7}
        cls, why = M.classify_pdf(row, _info(), 5)
        self.assertEqual(cls, M.CLASS_DEEP)
        self.assertIn("7 figure(s)", why)

    def test_fonts_name_the_source_file(self):
        cls, why = M.classify_pdf({"verapdf": _vr([("7.21.7-1", 4)])},
                                  _info())
        self.assertEqual(cls, M.CLASS_DEEP)
        self.assertIn(M.FONTS_STEP, why)

    def test_what_the_walk_and_detectors_see_is_deep(self):
        base = {"verapdf": _vr([]), "alt_missing": 0}
        cases = (
            (_info(verdict="Incomplete — untagged content on 2 of 4 page(s)"),
             {}, "tagged: Incomplete"),
            (_info(verdict="No"), {}, "tagged: No"),
            (_info(text_pages=1), {}, "3 of 4 page(s) without text"),
            (_info(), {"findings": [{"detector": "skipped-level"}],
                       "detectors": "skipped-level ×1"},
             "detector findings: skipped-level"),
            (_info(), {"tagged": "Yes (heuristic)"}, "heuristic tags only"),
        )
        for info, extra, said in cases:
            row = dict(base, **extra)
            cls, why = M.classify_pdf(row, info)
            self.assertEqual(cls, M.CLASS_DEEP, said)
            self.assertIn(said, why)

    def test_no_verapdf_is_not_classified_and_says_why(self):
        cls, why = M.classify_pdf(
            {"checked_by": "structure walk (veraPDF not installed)"}, _info())
        self.assertEqual((cls, why), (M.CLASS_NONE,
                                      "veraPDF did not run (veraPDF not "
                                      "installed)"))
        cls, why = M.classify_pdf({"verapdf": _vr([], error="exit 2: no")},
                                  _info())
        self.assertEqual((cls, why), (M.CLASS_NONE,
                                      "veraPDF did not run (exit 2: no)"))
        cls, why = M.classify_pdf({}, _info(encrypted=True))
        self.assertEqual(cls, M.CLASS_NONE)
        self.assertIn("encrypted", why)

    def test_ua2_on_a_pdf_1x_file_names_the_version(self):
        row = {"verapdf": _vr([("5-1", 1), ("6.1-1", 1)], flavour="ua2")}
        cls, why = M.classify_pdf(row, _info())
        self.assertEqual(cls, M.CLASS_DEEP)
        self.assertIn("PDF/UA-2 needs PDF 2.0", why)
        self.assertIn("PDF/UA-2 6.1-1", why)

    def test_rule_categories_group_and_leave_out_the_declaration(self):
        word = M.rule_categories_word(_vr([("5-1", 1), ("7.21.7-1", 3),
                                           ("7.21.4.1-1", 1),
                                           ("7.1-10", 1)]))
        self.assertEqual(word, "Document metadata: 7.1-10 ×1; "
                               "Fonts: 7.21.7-1 ×3, 7.21.4.1-1 ×1")
        self.assertEqual(M.rule_categories_word(None), "")
        self.assertEqual(M.rule_categories_word({"error": "x"}), "")

    def test_the_kind_of_pdf(self):
        cases = (
            (_info(), "Born-digital"),
            (_info(text_pages=3), "Born-digital, 1 of 4 page(s) without text"),
            (_info(text_pages=0), "No text on any page"),
            (_info(scan_pages=4, text_pages=0), "Scanned, no text layer"),
            (_info(scan_pages=4), "Scanned, text layer on 4 of 4 page(s)"),
            (_info(scan_pages=1, text_pages=3),
             "Mixed: 1 of 4 page(s) scanned, 1 without text"),
            (_info(encrypted=True), "Encrypted"),
            (_info(pages=0, text_pages=0), "No pages"),
        )
        for info, word in cases:
            self.assertEqual(M.pdf_kind(info), word)

    def test_the_two_fields_parse_and_name_themselves(self):
        self.assertEqual(M.parse_verapdf_profile(None), ("ua1", ""))
        self.assertEqual(M.parse_verapdf_profile("UA2"), ("ua2", ""))
        self.assertEqual(M.parse_verapdf_profile("ua3")[0], None)
        self.assertEqual(M.parse_quick_figures(None),
                         (M.DEFAULT_QUICK_FIGURES, ""))
        self.assertEqual(M.DEFAULT_QUICK_FIGURES, 5)
        self.assertEqual(M.parse_quick_figures(" 0 "), (0, ""))
        for bad in ("", "-1", "501", "x"):
            n, err = M.parse_quick_figures(bad)
            self.assertIsNone(n, bad)
            self.assertIn("Figures without alt text a QUICK_FIX may have",
                          err)

    def test_validate_start_carries_both_fields(self):
        tmp = tempfile.mkdtemp()
        model = _model(tmp)
        tools = {"ocrmypdf": True, "tesseract": True, "ghostscript": True,
                 "pikepdf": True, "pymupdf": True, "python-docx": True,
                 "python-pptx": True, "verapdf": "/x/verapdf"}
        req = {"paths": [model[0]["path"]], "mode": "evaluate",
               "save": "copy", "out_dir": tmp}
        msg, cfg, _ep = M.validate_start(req, model, tools, {})
        self.assertEqual(msg, "")
        self.assertEqual((cfg["verapdf_profile"], cfg["quick_figures"]),
                         ("ua1", 5))
        msg, cfg, _ep = M.validate_start(dict(req, verapdf_profile="ua2",
                                              quick_figures="7"),
                                         model, tools, {})
        self.assertEqual((cfg["verapdf_profile"], cfg["quick_figures"]),
                         ("ua2", 7))
        msg, cfg, _ep = M.validate_start(dict(req, quick_figures=""),
                                         model, tools, {})
        self.assertIsNone(cfg)
        self.assertIn("QUICK_FIX", msg)
        msg, cfg, _ep = M.validate_start(dict(req, verapdf_profile="x"),
                                         model, tools, {})
        self.assertIsNone(cfg)
        self.assertIn("veraPDF profile", msg)

    def test_verapdf_is_asked_for_the_flavour_and_says_it(self):
        seen = []
        real = M.subprocess.run

        def fake(args, **kw):
            seen.append(args)
            return types.SimpleNamespace(
                returncode=1, stdout=REAL_VERAPDF_UA1.encode("utf-8"),
                stderr=b"")
        M.subprocess.run = fake
        try:
            result = M.verapdf_check("/tmp/a.pdf", "/x/verapdf", "ua2")
        finally:
            M.subprocess.run = real
        self.assertEqual(seen[0][:3], ["/x/verapdf", "-f", "ua2"])
        self.assertEqual(result["flavour"], "ua2")
        row = {}
        M.apply_verapdf(row, result, [], [])
        self.assertEqual(row["checked_by"],
                         "veraPDF 1.30.3 PDF/UA-2 + structure walk")

    def test_the_summary_counts_classes_and_kinds(self):
        rows = [{"format": "PDF", "triage_class": M.CLASS_PASS,
                 "pdf_kind": "Born-digital"},
                {"format": "PDF", "triage_class": M.CLASS_DEEP,
                 "pdf_kind": "Mixed: 1 of 4 page(s) scanned, 1 without text"},
                {"format": "DOCX"}]
        pairs = dict(M._class_summary(rows, {"quick_figures": 3}))
        self.assertEqual(pairs["Triage classes"],
                         "PASS 1 · QUICK_FIX 0 · DEEP_REMEDIATION 1 · "
                         "Not classified 0")
        self.assertIn("up to 3 figure(s)", pairs["  QUICK_FIX allows"])
        self.assertEqual(pairs["PDF kinds (as received)"],
                         "Born-digital 1 · Mixed 1")
        self.assertEqual(M._class_summary([{"format": "DOCX"}], {}), [])

    def test_the_1_15_columns_follow_the_detector_findings(self):
        at = M.REPORT_HEADERS.index("Detector Findings")
        self.assertEqual(M.REPORT_HEADERS[at + 1:],
                         ["PDF Version", "PDF Kind", "Rule Categories",
                          "Triage Class", "Class Reason"])
        values = M._row_values(_row(pdf_version="1.7", pdf_kind="Born-digital",
                                    rule_categories="Fonts: 7.21.7-1 ×1",
                                    triage_class=M.CLASS_DEEP,
                                    class_reason="x"))
        self.assertEqual(values[at + 1:], ["1.7", "Born-digital",
                                           "Fonts: 7.21.7-1 ×1",
                                           M.CLASS_DEEP, "x"])

    def test_the_page_sends_and_keeps_both_fields(self):
        """SOURCE check, said so (the start body is built in a click
        handler, as PageControls says of the others)."""
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="vpdfprof"', 'id="quickfigs"',
                      '<option value="ua1" selected>PDF/UA-1</option>',
                      'value="5"',
                      "verapdf_profile:$('vpdfprof').value",
                      "quick_figures:$('quickfigs').value.trim()"):
            self.assertIn(token, page)
        self.assertIn("vpdfprof", M.FORM_FIELDS)
        self.assertIn("quickfigs", M.FORM_FIELDS)


class TriageRows(_Quiet):
    """The class reaches the row in every way process_pdf_entry ends:
    Evaluate, a processing mode, and an encrypted file."""

    def p(self, name):
        """Sources in their own folder, so a copy never lands on itself."""
        os.makedirs(os.path.join(self.tmp, "in"), exist_ok=True)
        return os.path.join(self.tmp, "in", name)

    def _run(self, path, mode, flavour="ua1"):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        real = M.verapdf_check
        M.verapdf_check = lambda p, launcher, flavour="ua1": dict(
            M.parse_verapdf_json(REAL_VERAPDF_UA1), flavour=flavour)
        try:
            return M.process_one(
                M._entry(path, os.path.basename(path)), 1,
                _cfg(mode, out, verapdf="/x/verapdf",
                     verapdf_profile=flavour, quick_figures=5), None, out)
        finally:
            M.verapdf_check = real

    @needs_pdf
    def test_evaluate_classes_the_file(self):
        row = self._run(_tagged_pdf(self.p("t.pdf")), "evaluate")
        self.assertTrue(row["pdf_version"].startswith("1."))
        self.assertEqual(row["pdf_kind"], "Born-digital")
        self.assertIn(row["triage_class"], (M.CLASS_QUICK, M.CLASS_DEEP))
        self.assertTrue(row["class_reason"])
        self.assertEqual(row["rule_categories"],
                         "Figures and alt text: 7.3-1 ×1")
        values = M._row_values(dict(_row(), **row))
        self.assertEqual(values[M.REPORT_HEADERS.index("Triage Class")],
                         row["triage_class"])

    @needs_pdf
    def test_a_processing_mode_classes_the_output(self):
        row = self._run(_tagged_pdf(self.p("t.pdf")), "auto")
        self.assertEqual(row["status"], "Processed")
        self.assertIn(row["triage_class"], (M.CLASS_QUICK, M.CLASS_DEEP))
        self.assertEqual(row["pdf_kind"], "Born-digital")
        self.assertTrue(row["pdf_version"].startswith("1."))

    @needs_pdf
    def test_the_worker_carries_the_profile_to_the_row_and_the_summary(self):
        """The whole run: process_worker with ua2 asked, its report
        captured. The profile reaches veraPDF, the row and the Summary,
        and the Summary counts the classes."""
        src = _tagged_pdf(self.p("t.pdf"))
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        asked, written = [], {}

        def fake(path, launcher, flavour="ua1"):
            asked.append(flavour)
            return dict(M.parse_verapdf_json(REAL_VERAPDF_UA1),
                        flavour=flavour)

        def capture(path, rows, pairs, rgb, extra_note=(), **kw):
            written["rows"], written["pairs"] = rows, dict(pairs)
        real = (M.verapdf_check, M.write_report)
        M.verapdf_check, M.write_report = fake, capture
        try:
            cfg = _cfg("evaluate", out, verapdf="/x/verapdf",
                       verapdf_profile="ua2", quick_figures=5,
                       entries=[M._entry(src, "t.pdf")], source="test")
            M.process_worker({"branding": {}}, cfg, None)
        finally:
            M.verapdf_check, M.write_report = real
        self.assertEqual(asked, ["ua2"])
        row = written["rows"][0]
        self.assertEqual(row[M.REPORT_HEADERS.index("Checked By")],
                         "veraPDF 1.30.3 PDF/UA-2 + structure walk")
        self.assertIn(row[M.REPORT_HEADERS.index("Triage Class")],
                      (M.CLASS_QUICK, M.CLASS_DEEP))
        pairs = written["pairs"]
        self.assertIn("veraPDF (PDF/UA-2)", pairs)
        self.assertIn("Triage classes", pairs)
        self.assertIn("up to 5 figure(s)", pairs["  QUICK_FIX allows"])

    @needs_pdf
    def test_the_kind_is_the_file_as_received(self):
        """In a processing mode the class is the output's, the kind the
        source's: a scan made searchable is still a scan as received. The
        first measurement is made to read as a scan with no text; the tags
        keep it from OCR, so the output measures as it is."""
        src = _tagged_pdf(self.p("t.pdf"))
        real = M.eval_pdf
        calls = []

        def measured(path):
            info = real(path)
            calls.append(path)
            if len(calls) == 1:
                info = dict(info, scan_pages=info["pages"], text_pages=0)
            return info
        M.eval_pdf = measured
        try:
            row = self._run(src, "auto")
        finally:
            M.eval_pdf = real
        self.assertEqual(len(calls), 2)
        self.assertEqual(row["pdf_kind"], "Scanned, no text layer")
        self.assertNotIn("without text", row["class_reason"])

    @needs_pdf
    def test_an_encrypted_file_is_named_and_not_classified(self):
        import pikepdf
        src = _tagged_pdf(self.p("plain.pdf"))
        enc = self.p("locked.pdf")
        with pikepdf.open(src) as pdf:
            pdf.save(enc, encryption=pikepdf.Encryption(owner="o", user="u"))
        row = self._run(enc, "evaluate")
        self.assertEqual(row["status"], "Skipped (encrypted)")
        self.assertEqual((row["pdf_kind"], row["triage_class"]),
                         ("Encrypted", M.CLASS_NONE))
        self.assertIn("encrypted", row["class_reason"])


class NoAIGate(_ImageRuns, unittest.TestCase):
    """1.16.0 (with the describer's 1.13.0): the AI gate is gone. Files
    staff submit are vetted and approved by a person first, so a file
    the downloader marks hidden or restricted is sent like any other. The
    downloader's reports are still read, for each file's record."""

    HIDDEN = {"record": True, "visibility": "hidden", "access": "restricted"}

    def test_a_hidden_restricted_file_is_sent_like_any_other(self):
        written, said, calls = self.run_images([self.OK],
                                               meta=dict(self.HIDDEN))
        self.assertEqual(len(calls), 1)
        row = written["rows"][0]
        self.assertEqual(row[M.REPORT_HEADERS.index("OCR Action")],
                         "AI text sidecar")
        self.assertEqual(row[M.REPORT_HEADERS.index("Status")], "Processed")
        self.assertEqual([s for s in said if "gate" in s.lower()], [])

    def test_neither_report_nor_summary_speaks_of_a_gate(self):
        written, _said, _calls = self.run_images([self.OK],
                                                 meta=dict(self.HIDDEN))
        self.assertNotIn("AI Gate", M.REPORT_HEADERS)
        self.assertEqual([k for k in written["pairs"]
                          if "gate" in k.lower() or "held back" in k.lower()
                          or "could not send" in k.lower()], [])
        self.assertIn("Concurrent AI requests", written["pairs"])

    def test_evaluate_still_sends_nothing(self):
        written, _said, calls = self.run_images(
            [], files=1, meta=dict(self.HIDDEN), mode="evaluate")
        self.assertEqual(calls, [])
        self.assertEqual(written["rows"][0][M.REPORT_HEADERS.index(
            "Status")], "Evaluated")

    def test_the_gate_is_gone_from_both_modules(self):
        for mod in (M, IMG):
            for name in ("ai_gate", "AI_GATE_PUBLIC", "AI_GATE_UNKNOWN",
                         "_AI_GATE_OPEN"):
                self.assertFalse(hasattr(mod, name), (mod.__name__, name))
            src = Path(mod.__file__).read_text(encoding="utf-8")
            for token in ("ai_override", "aioverride", "gate_barred",
                          "gate_held"):
                self.assertNotIn(token, src, (mod.__name__, token))
        for name in ("gate_reason", "gate_alt_step", "ai_can_reach",
                     "gate_held", "_gate_alt_fn", "GATE_ALT_STEP",
                     "tree_alt_wanted"):
            self.assertFalse(hasattr(M, name), name)

    def test_an_old_saved_form_with_the_override_still_loads(self):
        """A form saved before 1.16.0 holds the override's box: read from
        the file, it is dropped; sent by a page, it is refused."""
        old = {"fields": {"aioverride": True, "vpdf": True}, "parents": []}
        self.assertEqual(M.validate_form_state(old, known_only=True),
                         {"fields": {"vpdf": True}, "parents": []})
        with self.assertRaises(ValueError):
            M.validate_form_state(old)
        for mod in (M, IMG):
            self.assertNotIn("aioverride", mod.FORM_FIELDS, mod.__name__)

    def test_validate_start_has_no_override(self):
        tmp = tempfile.mkdtemp()
        model = _model(tmp)
        tools = {"ocrmypdf": True, "tesseract": True, "ghostscript": True,
                 "pikepdf": True, "pymupdf": True}
        ai = {"endpoints": [ep("gemini", name="G")], "default": "G"}
        req = {"paths": [model[0]["path"]], "mode": "auto", "save": "copy",
               "out_dir": tmp, "engine": "ai", "endpoint": "G",
               "ai_override": True}
        msg, cfg, _ep = M.validate_start(req, model, tools, ai)
        self.assertEqual(msg, "")
        self.assertNotIn("ai_override", cfg)

    def test_the_report_note_names_files_no_report_describes(self):
        entries = [{"reported": True}, {"reported": False},
                   {"reported": False}]
        self.assertEqual(M.reported_note(entries),
                         "Downloader reports describe 1 of 3 file(s); the "
                         "other 2 are not described by any report.")
        self.assertEqual(M.reported_note(entries[:1]),
                         "Downloader reports describe all 1 file(s).")


@needs_pdf
class NoAIGatePdf(_Quiet):
    """A hidden, restricted PDF whose pages need transcribing is sent."""

    def test_a_hidden_scan_is_transcribed(self):
        seen = []
        real = M.ai_ocr_pdf_sidecar

        def fake(ep_, pdf, sidecar, *a, **k):
            seen.append(pdf)
            Path(sidecar).write_text("Findings", encoding="utf-8")
        M.ai_ocr_pdf_sidecar = fake
        try:
            run = os.path.join(self.tmp, "run")
            os.makedirs(run)
            entry = M._entry(_scan_pdf(self.p("t.pdf"), with_text=False),
                             "t.pdf", {"record": True, "visibility": "hidden",
                                       "access": "restricted"})
            row = M.process_one(entry, 1, _cfg("auto", run, engine="ai"),
                                ep("gemini"), run)
        finally:
            M.ai_ocr_pdf_sidecar = real
        self.assertEqual(len(seen), 1)
        self.assertEqual(row["ocr"], "AI text sidecar")
        self.assertNotIn("Not sent", row["next"])


class ReportRecords(unittest.TestCase):
    """The downloader's report still reaches both modules' entries: each
    file's record, read from the report beside it."""

    def test_the_downloader_report_reaches_both_modules_entries(self):
        try:
            import openpyxl
        except ImportError:
            self.skipTest("openpyxl not installed")
        tmp = tempfile.mkdtemp()
        sub = os.path.join(tmp, "DC_FileDownloads_x", "ctx")
        os.makedirs(sub)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Saved Filename", "Article ID", "Title", "Visibility",
                   "Access"])
        ws.append(["a.pdf", "1", "A", "hidden", "restricted"])
        wb.save(os.path.join(sub, "DC_FileDownload_Report_ctx.xlsx"))
        for name in ("a.pdf", "b.pdf"):
            Path(os.path.join(sub, name)).write_bytes(b"%PDF-1.4\n")
        entries, _run = M.scan_run_folder(tmp)
        by = dict((e["name"], e) for e in entries)
        self.assertEqual((by["a.pdf"]["record"], by["a.pdf"]["article"],
                          by["a.pdf"]["title"]), (True, "1", "A"))
        self.assertTrue(by["a.pdf"]["reported"])
        self.assertFalse(by["b.pdf"]["reported"])
        Path(os.path.join(sub, "a.jpg")).write_bytes(b"x")
        ws.append(["a.jpg", "2", "B", "hidden", "open"])
        wb.save(os.path.join(sub, "DC_FileDownload_Report_ctx.xlsx"))
        img = IMG.scan_run_folder(tmp)[0][0]
        self.assertEqual((img["article"], img["title"]), ("2", "B"))


def _contrast(fg, bg):
    """WCAG contrast ratio of two #rrggbb colours."""
    def lum(hex_):
        out = []
        for i in (1, 3, 5):
            c = int(hex_[i:i + 2], 16) / 255.0
            out.append(c / 12.92 if c <= 0.03928
                       else ((c + 0.055) / 1.055) ** 2.4)
        return 0.2126 * out[0] + 0.7152 * out[1] + 0.0722 * out[2]
    a, b = sorted((lum(fg), lum(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def _outline(html_text):
    """(lang, titles, landmarks, heading levels in order) of a page."""
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__()
            self.lang, self.titles, self.main, self.levels = None, 0, 0, []

        def handle_starttag(self, tag, attrs):
            if tag == "html":
                self.lang = dict(attrs).get("lang")
            elif tag == "title":
                self.titles += 1
            elif tag == "main":
                self.main += 1
            elif re.match(r"^h[1-6]$", tag):
                self.levels.append(int(tag[1]))
    p = P()
    p.feed(html_text)
    return p.lang, p.titles, p.main, p.levels


def _vr_c(rules, flavour="ua1"):
    return {"version": "1.30.3", "profile": "", "compliant": not rules,
            "failed_rules": len(rules), "error": "", "flavour": flavour,
            "rules": [(r, n, "text of " + r) for r, n in rules]}


class Handoff(unittest.TestCase):
    """1.17.0: the CSV and the checklists."""

    def row(self, **kw):
        base = _row(file="sub/<A & B> thesis.pdf", format="PDF", order=7,
                    title="A Study", admin_url="https://dc.example/x?a=1",
                    triage_class=M.CLASS_DEEP, class_reason="Fonts",
                    pdf_kind="Born-digital", pdf_version="1.7",
                    checked_by="veraPDF 1.30.3 PDF/UA-1 + structure walk",
                    tagged="Yes", alt_missing=0, findings=[],
                    verapdf=_vr_c([("5-1", 1), ("7.1-10", 1),
                                   ("7.21.7-1", 3), ("7.3-1", 2),
                                   ("99.9-1", 1)]))
        base.update(kw)
        return base

    def test_a_csv_cell_never_opens_as_a_formula(self):
        for raw, cell in (("=1+1", "'=1+1"), ("-x", "'-x"), ("+1", "'+1"),
                          ("@SUM(A1)", "'@SUM(A1)"), ("a=b", "a=b"),
                          ("", ""), (5, 5), (0, 0)):
            self.assertEqual(M.csv_cell(raw), cell, raw)

    def test_the_csv_is_the_files_sheet(self):
        import csv
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "r.csv")
        M.write_csv(path, [self.row(), self.row(order=8, title="=HYPERLINK()")])
        self.assertTrue(Path(path).read_bytes().startswith(b"\xef\xbb\xbf"))
        with open(path, encoding="utf-8-sig", newline="") as fh:
            got = list(csv.reader(fh))
        self.assertEqual(got[0], M.REPORT_HEADERS)
        self.assertEqual(len(got), 3)
        title = M.REPORT_HEADERS.index("Record Title")
        self.assertEqual(got[2][title], "'=HYPERLINK()")
        self.assertEqual(got[1][M.REPORT_HEADERS.index("Triage Class")],
                         M.CLASS_DEEP)

    def test_categories_come_larger_work_first_with_their_steps(self):
        _t, _f, sections = M.checklist_sections(self.row(), "20261204_1200")
        found = dict((h, (intro, items)) for h, intro, items in sections)
        intro, items = found["What veraPDF found"]
        self.assertEqual([i[0] for i in items], [
            "Fonts (needs remediation)", "Other (needs remediation)",
            "Figures and alt text (counted against the QUICK_FIX limit)",
            "Document metadata (a quick fix)"])
        steps = dict((i[0].split(" (")[0], i[2]) for i in items)
        self.assertIn("Acrobat cannot repair this", steps["Fonts"][0])
        self.assertEqual(steps["Other"], [M.NO_ACROBAT_STEP])
        self.assertIn("Show to Document Title",
                      " ".join(steps["Document metadata"]))
        self.assertIn("PDF/UA-1 7.21.7-1 ×3: text of 7.21.7-1", items[0][1])
        self.assertIn("rule 5-1", intro)
        self.assertNotIn("PDF/UA identifier (", " ".join(i[0] for i in items))

    def test_which_categories_have_no_acrobat_step(self):
        """Every category a rule can be placed in, read from the tables:
        those without a documented Acrobat step are exactly these, and the
        checklist says so for them."""
        names = set(c for _p, c, _t in M._UA1_RULES + M._UA2_RULES)
        names |= set(c for c, _t in M._UA1_EXACT.values())
        names |= set(c for _n, c, _t in M._UA1_72)
        names.add("Other")
        self.assertEqual(sorted(n for n in names if n not in M.ACROBAT_STEPS),
                         ["Embedded files", "Optional content", "Other",
                          "Text", "XObjects"])

    def test_every_detector_has_its_acrobat_steps(self):
        """Counted from DETECTORS, not from a list here."""
        self.assertEqual(sorted(M.DETECTOR_STEPS), sorted(k for k, _w in
                                                         M.DETECTORS))
        for category in M.DETECTOR_STEPS.values():
            self.assertIn(category, M.ACROBAT_STEPS)

    def test_a_file_veraPDF_did_not_check_says_why(self):
        _t, _f, sections = M.checklist_sections(
            self.row(verapdf={"error": "exit 2: no"},
                     triage_class=M.CLASS_NONE), "r")
        intro = dict((h, i) for h, i, _x in sections)["What veraPDF found"]
        self.assertIn("veraPDF did not check this file (exit 2: no)", intro)

    def test_the_walk_and_the_detectors_are_listed(self):
        row = self.row(tagged="Incomplete — untagged content on 2 of 4 page(s)",
                       alt_missing=3, findings=[
                           {"detector": "skipped-level", "page": 2,
                            "element": "#4 H3", "observed": "H1 then H3"},
                           {"detector": "table-no-header-cells", "page": None,
                            "element": "#9 Table", "observed": "no TH"}])
        _t, _f, sections = M.checklist_sections(row, "r")
        items = dict((h, x) for h, _i, x in sections)[
            "What the structure walk and the detectors found"]
        labels = [i[0] for i in items]
        self.assertEqual(labels, ["Tags", "Figures without alt text",
                                  "Detector: skipped-level (page 2)",
                                  "Detector: table-no-header-cells"])
        self.assertEqual(items[0][1], "The structure walk reads: Incomplete "
                         "— untagged content on 2 of 4 page(s).")
        self.assertEqual(items[0][2], M.ACROBAT_STEPS["Tagged PDF"])
        self.assertEqual(items[2][2], M.ACROBAT_STEPS["Headings"])
        self.assertEqual(items[3][2], M.ACROBAT_STEPS["Tables"])
        self.assertEqual(items[3][1], "#9 Table: no TH (a table with data "
                         "cells and no header cells)")
        self.assertIn("3 figure(s)", items[1][1])
        # veraPDF listed Figures and alt text already: its steps once.
        self.assertEqual(items[1][2], ["The steps are under Figures and alt "
                                       "text above."])

    def test_a_page_without_text_gets_the_ocr_step_first(self):
        for kind, wanted in (("Scanned, no text layer", True),
                             ("Scanned, text layer on 2 of 3 page(s)", True),
                             ("Scanned, text layer on 3 of 3 page(s)", False),
                             ("No text on any page", True),
                             ("Mixed: 2 of 5 page(s) scanned, 1 without text",
                              True),
                             ("Mixed: 2 of 5 page(s) scanned, 0 without text",
                              False),
                             ("Born-digital, 1 of 4 page(s) without text",
                              False),
                             ("Born-digital", False), ("Encrypted", False)):
            self.assertEqual(M.needs_text(kind), wanted, kind)
            _t, _f, sections = M.checklist_sections(
                self.row(pdf_kind=kind), "r")
            first = (dict((h, x) for h, _i, x in sections)[
                "What the structure walk and the detectors found"] or
                [("",)])[0]
            self.assertEqual(first[0] == "Text first", wanted, kind)
            if wanted:
                self.assertIn("Scan & OCR", first[2][0])

    def test_every_checklist_ends_with_the_review_by_a_person(self):
        _t, _f, sections = M.checklist_sections(self.row(), "r")
        review = dict((h, x) for h, _i, x in sections)[
            "Review by a person (WCAG 2.1 AA)"]
        self.assertEqual([i[0] for i in review], [
            "Color contrast (WCAG 1.4.3 and 1.4.11)",
            "Alt-text quality (WCAG 1.1.1)", "Link text (WCAG 2.4.4)"])

    def test_the_html_checklist_is_itself_accessible(self):
        page = M.checklist_html(*M.checklist_sections(self.row(), "r"))
        lang, titles, mains, levels = _outline(page)
        self.assertEqual((lang, titles, mains), ("en", 1, 1))
        self.assertEqual(levels[0], 1)
        self.assertEqual(levels.count(1), 1)
        for a, b in zip(levels, levels[1:]):
            self.assertLessEqual(b, a + 1, levels)
        self.assertIn("&lt;A &amp; B&gt;", page)
        self.assertNotIn("<A & B>", page)
        for fg in re.findall(r"color:(#[0-9a-f]{6})", M.CHECKLIST_CSS):
            self.assertGreaterEqual(_contrast(fg, "#ffffff"), 4.5, fg)
        self.assertGreaterEqual(_contrast("#767676", "#ffffff"), 3.0)

    def test_the_markdown_has_the_same_outline(self):
        parts = M.checklist_sections(self.row(), "r")
        page = M.checklist_html(*parts)
        md = M.checklist_markdown(*parts)
        md_levels = [len(m) for m in re.findall(r"^(#+) ", md, re.M)]
        self.assertEqual(md_levels, _outline(page)[3])
        self.assertNotIn("\n\n\n", md)

    def test_names_are_safe_short_and_distinct(self):
        a = M.checklist_name({"file": "x/Ünïcode thesis: (draft) #2.pdf",
                              "order": 3})
        self.assertRegex(a, r"^[0-9]{3}-[A-Za-z0-9._-]+$")
        self.assertLessEqual(len(a), 44)
        self.assertNotEqual(M.checklist_name({"file": "a/t.pdf", "order": 1}),
                            M.checklist_name({"file": "b/t.pdf", "order": 2}))
        self.assertEqual(M.checklist_name({"file": "", "order": None}),
                         "000-file")

    def test_the_index_links_every_pdf(self):
        rows = [self.row(), self.row(order=8, file="b.pdf")]
        page = M.checklist_index(rows, "r")
        for r in rows:
            self.assertIn('href="{}.html"'.format(M.checklist_name(r)), page)
        self.assertIn('<th scope="col">Class</th>', page)
        self.assertEqual(_outline(page)[:3], ("en", 1, 1))

    def test_a_failed_handoff_is_a_warning_not_a_lost_report(self):
        tmp = tempfile.mkdtemp()
        real = (M.write_checklists, M.log)
        said = []

        def boom(*a, **k):
            raise RuntimeError("disk full")
        M.write_checklists = boom
        M.log = lambda m, *a: said.append(str(m))
        try:
            with M.LOCK:
                before = M.STATE["warnings"]
            pairs = dict(M.write_handoff(tmp, "DC_OCR_Report_x",
                                         [self.row()], "x"))
            with M.LOCK:
                after = M.STATE["warnings"]
        finally:
            M.write_checklists, M.log = real
        self.assertEqual(pairs["Checklists"], "not written (RuntimeError)")
        self.assertTrue(pairs["CSV"].startswith("DC_OCR_Report_x.csv"))
        self.assertTrue(os.path.isfile(os.path.join(tmp,
                                                    "DC_OCR_Report_x.csv")))
        self.assertEqual(after, before + 1)
        self.assertTrue(any("checklists were not written" in s for s in said))

    def test_checklists_are_for_pdfs_only(self):
        tmp = tempfile.mkdtemp()
        real = M.log
        M.log = lambda m, *a: None
        try:
            image = self.row(file="a.jpg", format="Image", order=9)
            pairs = dict(M.write_handoff(tmp, "DC_OCR_Report_y",
                                         [self.row(), image], "y"))
            only = dict(M.write_handoff(tmp, "DC_OCR_Report_z", [image], "z"))
        finally:
            M.log = real
        self.assertEqual(sorted(os.listdir(os.path.join(
            tmp, "DC_OCR_Checklists_y"))),
            ["007-A-B-thesis.html", "007-A-B-thesis.md", "index.html"])
        self.assertIn("1 PDF(s)", pairs["Checklists"])
        self.assertNotIn("Checklists", only)
        self.assertFalse(os.path.exists(os.path.join(tmp,
                                                     "DC_OCR_Checklists_z")))
        self.assertTrue(os.path.isfile(os.path.join(tmp,
                                                    "DC_OCR_Report_z.csv")))


class HandoffNeverShips(unittest.TestCase):
    """A run written inside the tree: the build skips the CSV and the
    checklist folder as it skips the workbook. The build's own _skip()."""

    def test_the_build_skips_the_handoff(self):
        import importlib.util
        here = os.path.dirname(os.path.abspath(__file__))
        script = os.path.join(os.path.dirname(here), "docs",
                              "make_distribution.py")
        if not os.path.exists(script):
            self.skipTest("no docs/make_distribution.py in this copy")
        spec = importlib.util.spec_from_file_location("_mkdist_c", script)
        mk = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mk)
        tmp = Path(tempfile.mkdtemp())
        folder = tmp / "DC_OCR_Checklists_20261204_120000"
        folder.mkdir()
        for name in ("DC_OCR_Report_20261204_120000.xlsx",
                     "DC_OCR_Report_20261204_120000.csv",
                     "DC_OCR_Report_20261204_120000_PARTIAL.csv"):
            (tmp / name).write_bytes(b"x")
            self.assertTrue(mk._skip(tmp / name), name)
        self.assertTrue(mk._skip(folder))
        (tmp / "notes.csv").write_bytes(b"x")
        self.assertFalse(mk._skip(tmp / "notes.csv"))


@needs_pdf
class HandoffWorker(_Quiet):
    """The whole run: the worker writes the CSV and the checklists beside
    the report, and its Summary says so."""

    def _run(self, mode="evaluate", files=1, stop=False, **patches):
        src_dir = os.path.join(self.tmp, "in")
        os.makedirs(src_dir)
        srcs = [_tagged_pdf(os.path.join(src_dir, "t{}.pdf".format(i)
                                         if i else "t.pdf"))
                for i in range(files)]
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        captured = {}
        real_write = M.write_report

        def write(path, rows, pairs, rgb, **kw):
            captured["pairs"] = dict(pairs)
            return real_write(path, rows, pairs, rgb, **kw)
        saved = dict((k, getattr(M, k)) for k in
                     ["verapdf_check", "write_report"] + list(patches))
        def check(p, launcher, flavour="ua1"):
            if stop:                    # Stop pressed during the first file
                M.STOP_EVENT.set()
            return dict(M.parse_verapdf_json(REAL_VERAPDF_UA1),
                        flavour=flavour)
        M.verapdf_check = check
        M.write_report = write
        for k, v in patches.items():
            setattr(M, k, v)
        try:
            cfg = _cfg(mode, out, verapdf="/x/verapdf",
                       verapdf_profile="ua1", quick_figures=5,
                       entries=[M._entry(s, os.path.basename(s))
                                for s in srcs], source="test")
            M.process_worker({"branding": {}}, cfg, None)
        finally:
            for k, v in saved.items():
                setattr(M, k, v)
            M.STOP_EVENT.clear()
        return out, captured.get("pairs", {})

    def test_a_stopped_run_names_them_partial(self):
        out, pairs = self._run(files=2, stop=True)
        names = sorted(os.listdir(out))
        reports = [n for n in names if n.endswith(".xlsx")]
        self.assertEqual(len(reports), 1)
        stem = reports[0][:-5]
        self.assertTrue(stem.endswith("_PARTIAL"), stem)
        folder = stem.replace("DC_OCR_Report_", "DC_OCR_Checklists_")
        self.assertIn(stem + ".csv", names)
        self.assertIn(folder, names)
        self.assertEqual(sorted(os.listdir(os.path.join(out, folder))),
                         ["001-t.html", "001-t.md", "index.html"])
        self.assertIn("1 of 2 queued", pairs["Files in run"])

    def test_a_processing_run_puts_them_in_its_run_folder(self):
        out, pairs = self._run(mode="auto")
        runs = [n for n in os.listdir(out) if n.startswith("DC_OCR_Output_")]
        self.assertEqual(len(runs), 1)
        names = os.listdir(os.path.join(out, runs[0]))
        stem = runs[0].replace("DC_OCR_Output_", "DC_OCR_Report_")
        for name in (stem + ".xlsx", stem + ".csv",
                     stem.replace("DC_OCR_Report_", "DC_OCR_Checklists_")):
            self.assertIn(name, names)
        self.assertEqual(pairs["CSV"], stem + ".csv (the Files sheet)")

    def test_the_report_has_its_csv_and_checklists(self):
        out, pairs = self._run()
        names = sorted(os.listdir(out))
        reports = [n for n in names if n.endswith(".xlsx")]
        self.assertEqual(len(reports), 1)
        stem = reports[0][:-5]
        self.assertIn(stem + ".csv", names)
        folder = stem.replace("DC_OCR_Report_", "DC_OCR_Checklists_")
        self.assertIn(folder, names)
        made = sorted(os.listdir(os.path.join(out, folder)))
        self.assertEqual(made, ["001-t.html", "001-t.md", "index.html"])
        self.assertTrue(pairs["Checklists"].startswith(folder + "/ — 1 PDF"))
        self.assertEqual(pairs["CSV"], stem + ".csv (the Files sheet)")
        page = Path(os.path.join(out, folder, "001-t.html")).read_text(
            encoding="utf-8")
        self.assertIn("All tools &gt; Prepare for accessibility", page)

    def test_a_failed_checklist_still_writes_the_report(self):
        def boom(*a, **k):
            raise OSError("no room")
        out, pairs = self._run(write_checklists=boom)
        names = os.listdir(out)
        self.assertEqual(len([n for n in names if n.endswith(".xlsx")]), 1)
        self.assertEqual(pairs["Checklists"], "not written (OSError)")
        self.assertGreaterEqual(pairs["Warnings"], 1)


class TierSettings(unittest.TestCase):
    """1.18.0: the tier-2 endpoint, suggest-only, titles and the
    escalation cap, validated in validate_start() as every option is."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.model = _model(self.tmp)
        self.tools = {"ocrmypdf": True, "tesseract": True,
                      "ghostscript": True, "pikepdf": True,
                      "pymupdf": True, "python-docx": True,
                      "python-pptx": True}
        self.ai = {"endpoints": [ep("gemini", name="G"),
                                 ep("claude", name="C"),
                                 ep("claude", name="Bare", api_key="")],
                   "default": "G"}

    def start(self, **kw):
        req = {"paths": [self.model[0]["path"]], "mode": "auto",
               "save": "copy", "out_dir": self.tmp, "engine": "local",
               "ai_alt": True, "endpoint": "G"}
        req.update(kw)
        return M.validate_start(req, self.model, self.tools, self.ai)

    def test_the_cap_is_parsed_like_every_number(self):
        self.assertEqual(M.parse_escalations(None), (50, ""))
        self.assertEqual(M.parse_escalations("0"), (0, ""))
        self.assertEqual(M.parse_escalations(" 1000 "), (1000, ""))
        for bad in ("", "x", "-1", "1001", "2.5"):
            cap, err = M.parse_escalations(bad)
            self.assertIsNone(cap, bad)
            self.assertIn("Escalations per run", err)

    def test_defaults_suggest_only_titles_and_no_tier_2(self):
        msg, cfg, got = self.start()
        self.assertEqual(msg, "")
        self.assertEqual(got["name"], "G")
        self.assertEqual((cfg["suggest"], cfg["ai_title"], cfg["ep2"],
                          cfg["escalations"]), (True, True, None, 50))

    def test_a_tier_2_endpoint_is_carried(self):
        msg, cfg, _ep = self.start(endpoint2="C", escalations="7",
                                   ai_suggest=False, ai_title=False)
        self.assertEqual(msg, "")
        self.assertEqual(cfg["ep2"]["name"], "C")
        self.assertEqual((cfg["escalations"], cfg["suggest"],
                          cfg["ai_title"]), (7, False, False))

    def test_tier_2_refusals_name_what_is_wrong(self):
        for kw, said in (
                ({"endpoint": "", "ai_alt": False, "endpoint2": "C"},
                 "Choose a tier-1 endpoint before a tier-2 endpoint"),
                ({"endpoint2": "G"}, "is the tier-1 endpoint"),
                ({"endpoint2": "Nope"}, "'Nope' not found"),
                ({"endpoint2": "Bare"}, "'Bare' has no API key"),
                ({"escalations": "-3"}, "Escalations per run")):
            msg, cfg, _ep = self.start(**kw)
            self.assertIn(said, msg, kw)
            self.assertIsNone(cfg)


class AskAI(unittest.TestCase):
    """ask_ai: tier 1, then tier 2 once, under the run's cap, when tier 1
    failed or answered with placeholder text."""

    def ctx(self, left=5, ep2=True):
        return {"ep": ep("gemini", name="G", model="g-1"),
                "ep2": ep("claude", name="C", model="c-1") if ep2 else None,
                "esc_left": [left], "usage": M.new_usage(),
                "max_tokens": 100}

    def call(self, script):
        self.asked = []

        def fake(ep_, sink):
            self.asked.append(ep_["name"])
            step = script[ep_["name"]].pop(0)
            M.add_usage(sink, {"in": 10, "out": 5, "model": ep_["model"]})
            if isinstance(step, Exception):
                raise step
            return step
        return fake

    def test_a_good_tier_1_answer_is_kept(self):
        ctx = self.ctx()
        text, info = M.ask_ai(ctx, "alt", self.call({"G": ["A map."]}))
        self.assertEqual((text, self.asked), ("A map.", ["G"]))
        self.assertEqual(info, {"endpoint": "G", "served": "g-1",
                                "escalated": False, "why": ""})
        self.assertEqual((ctx["usage"]["in"], ctx["esc_left"]), (10, [5]))

    def test_a_placeholder_goes_to_tier_2_once(self):
        ctx = self.ctx()
        text, info = M.ask_ai(ctx, "alt", self.call(
            {"G": ["image 4"], "C": ["A campus map."]}))
        self.assertEqual((text, self.asked), ("A campus map.", ["G", "C"]))
        self.assertEqual(info, {"endpoint": "C", "served": "c-1",
                                "escalated": True,
                                "why": "the draft was placeholder text"})
        self.assertEqual((ctx["esc_sent"], ctx["esc_used"], ctx["esc_left"]),
                         (1, 1, [4]))
        # Each endpoint's tokens counted apart.
        self.assertEqual(ctx["usage"]["in"], 10)
        self.assertEqual(ctx["esc"]["usage"]["in"], 10)
        self.assertEqual(ctx["esc"]["usage"]["model"], "c-1")

    def test_a_failed_tier_1_request_goes_to_tier_2(self):
        ctx = self.ctx()
        text, info = M.ask_ai(ctx, "alt", self.call(
            {"G": [M.AIError("HTTP 500 — server")], "C": ["A chart."]}))
        self.assertEqual(text, "A chart.")
        self.assertTrue(info["escalated"])
        self.assertIn("the tier-1 request failed (HTTP 500)", info["why"])

    def test_answers_that_are_not_failures_stay(self):
        for job in ("alt", "title"):
            ctx = self.ctx()
            text, info = M.ask_ai(ctx, job, self.call({"G": [""]}))
            self.assertEqual((text, self.asked), ("", ["G"]), job)
            self.assertNotIn("esc_sent", ctx)

    def test_the_cap_and_a_missing_tier_2_are_counted(self):
        ctx = self.ctx(left=0)
        text, _info = M.ask_ai(ctx, "alt", self.call({"G": ["Picture 3"]}))
        self.assertEqual((text, self.asked, ctx["esc_capped"]),
                         ("Picture 3", ["G"], 1))
        ctx = self.ctx(ep2=False)
        with self.assertRaises(M.AIError):
            M.ask_ai(ctx, "alt", self.call({"G": [M.AIError("down")]}))
        self.assertEqual(ctx["esc_none"], 1)

    def test_a_tier_2_that_does_no_better_leaves_tier_1(self):
        ctx = self.ctx()
        text, info = M.ask_ai(ctx, "alt", self.call(
            {"G": ["image 2"], "C": ["figure 2"]}))
        self.assertEqual((text, info["endpoint"], ctx["esc_failed"]),
                         ("image 2", "G", 1))
        ctx = self.ctx()
        with self.assertRaises(M.AIError):
            M.ask_ai(ctx, "alt", self.call(
                {"G": [M.AIError("one")], "C": [M.AIError("two")]}))
        self.assertEqual(ctx["esc_failed"], 1)

    def test_the_cap_is_shared_by_the_run(self):
        left = [1]
        a, b = self.ctx(), self.ctx()
        a["esc_left"] = b["esc_left"] = left
        M.ask_ai(a, "alt", self.call({"G": ["image 1"], "C": ["A map."]}))
        M.ask_ai(b, "alt", self.call({"G": ["image 1"], "C": ["A map."]}))
        self.assertEqual((left, a.get("esc_sent"), b.get("esc_capped")),
                         ([0], 1, 1))


class TitleText(unittest.TestCase):
    def test_none_printed_is_an_answer_and_lines_are_joined(self):
        real = M.ai_generate_with_retry
        replies = iter([("NONE.", {}, 0), ("  A Study\n of Things ", {}, 0)])
        M.ai_generate_with_retry = lambda *a, **k: next(replies)
        try:
            self.assertEqual(M.ai_title_text(ep("gemini"), b"x",
                                             "image/png"), "")
            self.assertEqual(M.ai_title_text(ep("gemini"), b"x",
                                             "image/png"),
                             "A Study of Things")
        finally:
            M.ai_generate_with_retry = real


@needs_pdf
class SuggestOnly(_Drafts, _Quiet):
    """With Suggest only on, the AI's text is recorded and the file is not
    changed by it; with it off, it is written and recorded as written."""

    def fixture(self):
        return _figures_pdf(self.p("t.pdf"), [
            ((72, 500, 100, 80), "image 1", "image"),
            ((300, 500, 120, 60), None, "image")])

    def test_the_tree_is_left_alone_and_the_drafts_recorded(self):
        path = self.fixture()
        before = Path(path).read_bytes()
        self.drafting(["Enrollment by year.", ""])
        ctx = dict(self.ctx(), suggest=True)
        res = M.draft_tree_alt(path, ctx, self.said.append)
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertEqual((res["drafted"], res["artifacts"], res["suggested"]),
                         (0, 0, 2))
        got = [(s["kind"], s["page"], s["text"], s["written"])
               for s in ctx["suggestions"]]
        self.assertEqual(got, [("alt", 1, "Enrollment by year.", ""),
                               ("decorative", 1, "", "")])
        self.assertEqual(ctx["suggestions"][0]["element"],
                         "figure 1 of 2 needing alt text on the page")

    def test_with_suggest_only_off_the_drafts_are_written(self):
        path = self.fixture()
        self.drafting(["Enrollment by year.", "A campus map."])
        ctx = self.ctx()
        res = M.draft_tree_alt(path, ctx, self.said.append)
        self.assertEqual(res["drafted"], 2)
        self.assertEqual([s["written"] for s in ctx["suggestions"]],
                         ["file", "file"])

    def test_a_placeholder_draft_is_no_suggestion(self):
        path = self.fixture()
        self.drafting(["image 9", "A campus map."])
        ctx = dict(self.ctx(), suggest=True)
        res = M.draft_tree_alt(path, ctx, self.said.append)
        self.assertEqual((res["rejected"], res["suggested"]), (1, 1))
        self.assertEqual([s["text"] for s in ctx["suggestions"]],
                         ["A campus map."])

    def test_new_tags_keep_no_ai_text(self):
        path = _plain_pdf(self.p("u.pdf"))
        self.drafting(["A small square."])
        ctx = dict(self.ctx(), suggest=True)
        alt_fn, drafted = M._pdf_alt_fn(path, ctx, self.said.append)
        self.assertIsNone(alt_fn(0, "/Im0"))
        self.assertEqual(drafted(), 0)
        self.assertEqual([(s["kind"], s["page"], s["element"], s["written"])
                          for s in ctx["suggestions"]],
                         [("alt", 1, "image Im0", "")])

    def test_new_tags_get_the_draft_when_suggest_only_is_off(self):
        path = _plain_pdf(self.p("u.pdf"))
        self.drafting(["A small square."])
        ctx = self.ctx()
        alt_fn, drafted = M._pdf_alt_fn(path, ctx, self.said.append)
        self.assertEqual(alt_fn(0, "/Im0"), "A small square.")
        self.assertEqual(ctx["suggestions"][0]["written"], "file")

    def test_a_long_image_name_is_cut(self):
        self.assertEqual(M.short_name("/Im0"), "Im0")
        self.assertEqual(M.short_name("/FormXob.5f16fad97f6c55ff5a55af4d"),
                         "FormXob.5f16fad97f6c...")

    @needs_office
    def test_word_keeps_no_ai_text(self):
        import docx
        d = docx.Document()
        d.add_picture(io.BytesIO(_png()))
        path = self.p("d.docx")
        d.save(path)
        self.drafting(["A small square."])
        ctx = dict(self.ctx(), suggest=True)
        res = M.process_docx(path, self.p("o.docx"), "", ctx, lambda m: None)
        self.assertEqual((res["alt_drafted"], res["alt_missing"]), (0, 1))
        self.assertEqual(ctx["suggestions"][0]["text"], "A small square.")
        self.assertEqual(ctx["suggestions"][0]["written"], "")

    def test_the_process_mode_says_where_the_suggestions_are(self):
        self.drafting(["Enrollment by year.", "A campus map."])
        row = self.one(self.fixture(), "auto", ep("gemini"), ai_alt=True,
                       suggest=True)
        self.assertEqual(row["alt_drafted"], 0)
        self.assertEqual(row["alt_missing"], 2)
        self.assertEqual(len(row["suggestions"]), 2)
        self.assertIn("2 AI suggestion(s) are in the Suggestions sheet",
                      row["next"])
        self.assertTrue(any("2 suggested only" in m for m in self.said))


def _untitled(path):
    with _pikepdf.open(path, allow_overwriting_input=True) as pdf:
        if "/Title" in pdf.docinfo:
            del pdf.docinfo["/Title"]
        pdf.save(path)
    return path


@needs_pdf
class TitleJob(_Quiet):
    """A PDF's title: the record's; else the AI's from page 1, suggested
    or written; else the file name's."""

    def p(self, name):
        os.makedirs(os.path.join(self.tmp, "in"), exist_ok=True)
        return os.path.join(self.tmp, "in", name)

    def run_title(self, path, meta=None, **kw):
        self.asked = []
        real = M.ai_title_text

        def fake(ep_, blob, mime, retries=0, sink=None):
            self.asked.append(mime)
            return "Enrollment at a Small College, 2019-2024"
        M.ai_title_text = fake
        try:
            out = os.path.join(self.tmp, "out")
            os.makedirs(out, exist_ok=True)
            cfg = _cfg("auto", out, ai_title=True, **kw)
            return M.process_one(M._entry(path, os.path.basename(path), meta),
                                 1, cfg, ep("gemini", name="G"), out)
        finally:
            M.ai_title_text = real

    def test_suggested_only_the_file_keeps_the_file_name_title(self):
        row = self.run_title(_untitled(_tagged_pdf(self.p("t.pdf"))),
                             suggest=True)
        self.assertEqual(len(self.asked), 1)
        self.assertEqual(row["doc_title"], "Set (from the file name)")
        self.assertIn(M.TITLE_FROM_NAME, row["next"])
        s = row["suggestions"][0]
        self.assertEqual((s["kind"], s["page"], s["written"], s["endpoint"]),
                         ("title", 1, "", "G"))

    def test_written_when_suggest_only_is_off(self):
        row = self.run_title(_untitled(_tagged_pdf(self.p("t.pdf"))))
        self.assertEqual(row["doc_title"], "Set (AI draft)")
        self.assertIn(M.TITLE_FROM_AI, row["next"])
        with _pikepdf.open(row["output"]) as pdf:
            self.assertEqual(str(pdf.docinfo["/Title"]),
                             "Enrollment at a Small College, 2019-2024")

    def test_no_request_where_a_title_is_known(self):
        src = _untitled(_tagged_pdf(self.p("t.pdf")))
        row = self.run_title(src, {"record": True, "title": "From the record"})
        self.assertEqual((self.asked, row["doc_title"]),
                         ([], "Set (record title)"))
        # The fixture's own title, "Fixture", is a real one.
        self.run_title(_tagged_pdf(self.p("titled.pdf")))
        self.assertEqual(self.asked, [])

    def test_no_title_printed_is_said(self):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        real = M.ai_title_text
        M.ai_title_text = lambda *a, **k: ""
        try:
            row = M.process_one(
                M._entry(_untitled(_tagged_pdf(self.p("t.pdf"))), "t.pdf"),
                1, _cfg("auto", out, ai_title=True, suggest=True),
                ep("gemini"), out)
        finally:
            M.ai_title_text = real
        self.assertEqual(row["titles"], {"asked": 1, "none": 1, "failed": 0,
                                         "unrendered": 0})
        self.assertIn("The AI found no title printed on page 1", row["next"])
        self.assertEqual(row["suggestions"], [])
        self.assertTrue(any("no title printed on page 1" in m
                            for m in self.said))

    def test_the_summary_counts_the_titles(self):
        rows = [{"titles": {"asked": 1, "none": 1}, "suggestions": []},
                {"titles": {"asked": 1}, "suggestions": [
                    {"kind": "title", "written": ""}]},
                {"titles": {"asked": 1, "failed": 1}, "suggestions": []}]
        pairs = dict(M._tier_summary(rows, {"ai_title": True, "mode": "auto"},
                                     ep("gemini", name="G")))
        self.assertEqual(pairs["Titles asked of the AI"],
                         "3 file(s): 1 suggested, 1 with no title printed on "
                         "page 1, 1 failed")
        pairs = dict(M._tier_summary(rows, {"mode": "auto"}, ep("gemini")))
        self.assertEqual(pairs["Titles asked of the AI"],
                         "none — the title box was off")

    def test_the_title_box_off_sends_nothing(self):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        real = M.ai_title_text
        asked = []
        M.ai_title_text = lambda *a, **k: asked.append(1) or "X"
        try:
            M.process_one(M._entry(_untitled(_tagged_pdf(self.p("t.pdf"))),
                                   "t.pdf"), 1,
                          _cfg("auto", out, ai_title=False),
                          ep("gemini"), out)
        finally:
            M.ai_title_text = real
        self.assertEqual(asked, [])


@needs_pdf
class TierRun(_Drafts, _Quiet):
    """The whole run: the Summary's tier lines, the Suggestions sheet and
    the checklist's section, with a tier-2 endpoint that answers what
    tier 1 drafted as a placeholder."""

    def _run(self, mode="auto", **kw):
        src_dir = os.path.join(self.tmp, "in")
        os.makedirs(src_dir)
        src = _figures_pdf(os.path.join(src_dir, "t.pdf"), [
            ((72, 500, 100, 80), "image 1", "image"),
            ((300, 500, 120, 60), None, "image")])
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        self.asked = []
        written = {}
        real = (M.ai_alt_text, M.write_report)

        def fake(ep_, blob, mime, retries=0, sink=None):
            self.asked.append(ep_["name"])
            M.add_usage(sink, {"in": 7, "out": 3, "model": ep_["model"]})
            if ep_["name"] == "G" and len(self.asked) == 1:
                return "image 7"
            return "A campus map." if ep_["name"] == "C" else "A chart."

        def write(path, rows, pairs, rgb, **k):
            written["pairs"], written["kw"] = dict(pairs), k
            return real[1](path, rows, pairs, rgb, **k)
        M.ai_alt_text, M.write_report = fake, write
        try:
            cfg = _cfg(mode, out, ai_alt=True, suggest=True,
                       ep2=ep("claude", name="C", model="c-1"),
                       escalations=5,
                       entries=[M._entry(src, "t.pdf")], source="test")
            M.process_worker({"branding": {}}, cfg,
                             ep("gemini", name="G", model="g-1"))
        finally:
            M.ai_alt_text, M.write_report = real
        return out, written

    def test_the_summary_sheet_and_checklist_say_what_the_ai_did(self):
        out, written = self._run()
        self.assertEqual(self.asked, ["G", "C", "G"])
        pairs = written["pairs"]
        self.assertTrue(pairs["AI tier"].startswith("1 — alt text and "
                                                    "titles on G"))
        self.assertIn("C (escalation once a request, at most 5 a run)",
                      pairs["Tier 2 endpoint"])
        self.assertTrue(pairs["Suggest only"].startswith("on"))
        self.assertEqual(pairs["AI suggestions"], "2 (2 alt text)")
        self.assertEqual(pairs["  written into files"], 0)
        self.assertTrue(pairs["Escalations"].startswith(
            "1 sent, 1 answered usefully, 0 not"))
        self.assertEqual(pairs["  tier-2 tokens"], "7 in, 3 out")
        rows = written["kw"]["suggestions"]
        self.assertEqual([r[2] for r in rows], ["Alt text", "Alt text"])
        self.assertEqual([r[6] for r in rows], ["C", "G"])
        self.assertEqual(rows[0][8], "Yes: the draft was placeholder text")
        self.assertEqual({r[9] for r in rows}, {"Suggested only"})
        runs = [n for n in os.listdir(out) if n.startswith("DC_OCR_Output_")]
        folder = os.path.join(out, runs[0], runs[0].replace(
            "DC_OCR_Output_", "DC_OCR_Checklists_"))
        page = Path(os.path.join(folder, "001-t.html")).read_text(
            encoding="utf-8")
        self.assertIn("<h2>Suggested by the AI</h2>", page)
        self.assertIn("A campus map.", page)
        self.assertIn("escalated because the draft was placeholder text",
                      page)
        lang, titles, mains, levels = _outline(page)
        for a, b in zip(levels, levels[1:]):
            self.assertLessEqual(b, a + 1, levels)

    def test_the_workbook_has_the_suggestions_sheet(self):
        import openpyxl
        out, _w = self._run()
        runs = [n for n in os.listdir(out) if n.startswith("DC_OCR_Output_")]
        run = os.path.join(out, runs[0])
        book = [n for n in os.listdir(run) if n.endswith(".xlsx")][0]
        wb = openpyxl.load_workbook(os.path.join(run, book))
        self.assertIn("Suggestions", wb.sheetnames)
        ws = wb["Suggestions"]
        self.assertEqual([c.value for c in ws[1]], M.SUGGESTION_HEADERS)
        self.assertEqual(ws.max_row, 3)

    def test_evaluate_sends_nothing_and_says_so(self):
        out, written = self._run(mode="evaluate")
        self.assertEqual(self.asked, [])
        self.assertEqual(written["pairs"]["AI tier"],
                         "not used — Evaluate sends nothing to an endpoint")
        self.assertIsNone(written["kw"]["suggestions"])


class SuggestionChecklist(unittest.TestCase):
    """The checklist's items for each kind of suggestion, and where it
    went."""

    def test_items_say_what_and_where(self):
        row = _row(file="t.pdf", format="PDF", suggestions=[
            {"kind": "alt", "page": 3, "element": "image Im1",
             "text": "A map.", "endpoint": "G", "served": "g-1",
             "escalated": False, "why": "", "written": ""},
            {"kind": "decorative", "page": 4, "element": "image Im2",
             "text": "", "endpoint": "C", "served": "",
             "escalated": True, "why": "the draft was placeholder text",
             "written": "file"},
            {"kind": "title", "page": 1, "element": "document title",
             "text": "A Study", "endpoint": "G", "served": "g-1",
             "escalated": False, "why": "", "written": ""}])
        items = M.suggestion_items(row)
        self.assertEqual([i[0] for i in items], [
            "Alt text: page 3, image Im1", "Decorative: page 4, image Im2",
            "Title"])
        self.assertIn("“A map.” (G, answered by g-1). Suggested "
                      "only.", items[0][1])
        self.assertIn("escalated because the draft was placeholder text). "
                      "Written.", items[1][1])
        self.assertIn("Edit Alternate Text; enter the text above",
                      items[0][2][0])
        self.assertIn("Check that the figure is decoration", items[1][2][0])
        self.assertIn("Description > Title, corrected", items[2][2][0])
        _t, _f, sections = M.checklist_sections(row, "r")
        heads = [h for h, _i, _x in sections]
        self.assertEqual(heads.index("Suggested by the AI") + 1,
                         heads.index("Review by a person (WCAG 2.1 AA)"))

    def test_no_suggestions_no_section(self):
        _t, _f, sections = M.checklist_sections(_row(file="t.pdf"), "r")
        self.assertNotIn("Suggested by the AI", [h for h, _i, _x in sections])


class TierPage(unittest.TestCase):
    def test_the_page_sends_and_keeps_the_tier_settings(self):
        """SOURCE check, said so (the start body is built in a click
        handler)."""
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="endpoint2"', 'id="aiescmax"', 'id="aisuggest"',
                      'id="aititle"', "endpoint2:endpoint2.value",
                      "ai_suggest:aisuggest.checked",
                      "ai_title:aititle.checked",
                      "escalations:aiescmax.value.trim()",
                      "None — AI off (tier 0)", "None — no escalation"):
            self.assertIn(token, page)
        self.assertNotIn("None — local tools only", page)
        for name in ("endpoint2", "aiescmax", "aisuggest", "aititle"):
            self.assertIn(name, M.FORM_FIELDS)


TIER_NODE = r"""
function mk(id){ return {id:id, value:'', disabled:false, checked:false,
  children:[], listeners:{},
  set textContent(v){ this.children=[]; }, get textContent(){ return ''; },
  append(o){ this.children.push(o); },
  cloneNode(){ return Object.assign(mk(this.id), {value:this.value}); },
  addEventListener(t,f){ this.listeners[t]=f; }}; }
const document={createElement(t){ return mk(t); }};
const names=['endpoint','endpoint2','testep','engai','englocal','aialt',
  'airetries','aiconc','aimaxtok','aialtmax','aisuggest','aititle','aiescmax','aiheads','aiheadpages',
  'ainotes','ainotepages','aimodel','aimodelpages','aimodelall'];
const E={}; names.forEach(n=>{ E[n]=mk(n); });
const {endpoint,endpoint2,testep,engai,englocal,aialt,airetries,aiconc,
  aimaxtok,aialtmax,aisuggest,aititle,aiescmax,aiheads,aiheadpages,
  ainotes,ainotepages,aimodel,aimodelpages,aimodelall}=E;
let aiCfg={endpoints:[{name:'G',kind:'gemini',model:'g'},
                      {name:'C',kind:'claude',model:'c'}],'default':''};
"""

TIER_DRIVE = r"""
const out={};
function look(){ return {e2:endpoint2.disabled, v2:endpoint2.value,
  cap:aiescmax.disabled, sug:aisuggest.disabled, tit:aititle.disabled}; }
endpoint.value=''; endpoint2.value='C'; syncAI(); out.off=look();
endpoint.value='G'; endpoint2.value=''; syncAI(); out.tier1=look();
endpoint2.value='C'; syncAI(); out.tier2=look();
renderEndpoints(); out.kept=endpoint2.value;
out.options=endpoint2.children.map(o=>o.value);
aiCfg.endpoints=[aiCfg.endpoints[0]]; renderEndpoints();
out.gone=endpoint2.value;
console.log(JSON.stringify(out));
"""


class TierPageDriven(unittest.TestCase):
    """The page's own syncAI() and renderEndpoints(), driven in node: the
    tier-2 controls follow the tier-1 choice, and a tier-2 endpoint that
    leaves the list is not kept."""

    def test_the_tier_controls_follow_the_choices(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = M.build_page({"branding": {}}).decode("utf-8")

        def fn(name):
            at = page.find("function {}(".format(name))
            depth, i = 0, page.index("{", at)
            for j in range(i, len(page)):
                depth += {"{": 1, "}": -1}.get(page[j], 0)
                if depth == 0:
                    return page[at:j + 1]
        script = TIER_NODE + fn("syncAI") + "\n" + fn("renderEndpoints") + \
            "\n" + TIER_DRIVE
        done = subprocess.run([node, "-e", script], capture_output=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0,
                         done.stderr.decode("utf-8", "replace"))
        got = json.loads(done.stdout.decode("utf-8").strip())
        self.assertEqual(got["off"], {"e2": True, "v2": "", "cap": True,
                                      "sug": True, "tit": True})
        self.assertEqual(got["tier1"], {"e2": False, "v2": "", "cap": True,
                                        "sug": False, "tit": False})
        self.assertEqual(got["tier2"]["cap"], False)
        self.assertEqual((got["kept"], got["options"]), ("C", ["", "G", "C"]))
        self.assertEqual(got["gone"], "")


class ImageSuggestion(_ImageRuns, unittest.TestCase):
    """An image file's alt draft is a sidecar beside it, and is recorded
    as a suggestion with the endpoint that wrote it."""

    def test_an_image_draft_is_recorded_as_a_sidecar(self):
        tmp = tempfile.mkdtemp()
        img = os.path.join(tmp, "p.jpg")
        Path(img).write_bytes(b"x")
        alt = {"candidates": [{"content": {"parts": [
            {"text": "A small square."}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5,
                              "candidatesTokenCount": 3}}
        script = [self.OK, alt]
        real = (M._image_send_bytes, M.urllib.request.urlopen, M.log)
        M._image_send_bytes = lambda p: (b"img", "image/png")
        M.urllib.request.urlopen = lambda req, timeout=None: FakeResponse(
            ("data: " + json.dumps(script.pop(0)) + "\n").encode("utf-8"))
        M.log = lambda m, *a: None
        try:
            out = os.path.join(tmp, "out")    # never the source's folder
            os.makedirs(out)
            cfg = _cfg("auto", out, engine="ai", ai_alt=True,
                       image_out="text", suggest=True)
            row = M.process_one(M._entry(img, "p.jpg"), 1, cfg,
                                ep("gemini", name="G"), out)
        finally:
            M._image_send_bytes, M.urllib.request.urlopen, M.log = real
        self.assertEqual(row["alt_drafted"], 1)
        s = row["suggestions"][0]
        self.assertEqual((s["kind"], s["text"], s["endpoint"], s["written"]),
                         ("alt", "A small square.", "G", "sidecar"))


def _heading_pdf(path, pages, title="Fixture"):
    """A tagged file of text blocks, one list per page: (role, size, text,
    bold). Each block is one line of real text, so its words can be read,
    and one element, a child of Document."""
    P = _pikepdf
    pdf = P.new()
    regular = pdf.make_indirect(P.Dictionary(
        Type=P.Name.Font, Subtype=P.Name.Type1, BaseFont=P.Name.Helvetica))
    bold = pdf.make_indirect(P.Dictionary(
        Type=P.Name.Font, Subtype=P.Name.Type1,
        BaseFont=P.Name("/Helvetica-Bold")))
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name.Document, P=tree))
    kids = []
    for items in pages:
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(Font=P.Dictionary(F1=regular,
                                                        F2=bold))
        pg = page.obj
        parts, y = [], 740
        for mcid, (role, size, text, is_bold) in enumerate(items):
            # is_bold may name a second run, in the regular font, after
            # a bold one: "bold+spaces" (two spaces) or "bold+word".
            tail = {"bold+spaces": b" /F1 %d Tf (  ) Tj" % size,
                    "bold+word": b" /F1 %d Tf ( more) Tj" % size}.get(
                        is_bold, b"") if isinstance(is_bold, str) else b""
            parts.append(b"/Span <</MCID %d>> BDC BT /F%d %d Tf 72 %d Td "
                         b"(%s) Tj%s ET EMC" % (mcid, 2 if is_bold else 1,
                                                size, y, text.encode("ascii"),
                                                tail))
            kids.append(pdf.make_indirect(P.Dictionary(
                Type=P.Name.StructElem, S=P.Name("/" + role), P=doc, Pg=pg,
                K=mcid)))
            y -= size + 14
        page.Contents = pdf.make_stream(b"\n".join(parts))
    doc.K = P.Array(kids)
    tree.K = doc
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.Root.Lang = P.String("en-US")
    pdf.docinfo["/Title"] = title
    pdf.save(path)
    return path


H_BODY = ("P", 10, "Body text of an ordinary paragraph goes here.", False)
H_PAGE_ONE = [("H1", 18, "Chapter One Introduction", False), H_BODY, H_BODY,
            ("P", 10, "Method", True), H_BODY,
            ("P", 14, "Results and Discussion", False), H_BODY]


class _HeadScript(object):
    """ai_heading_request replaced by a script of replies (text, or an
    exception); every request is recorded."""

    def scripted(self, replies):
        self.asked = []
        script = list(replies)
        real = M.ai_heading_request

        def fake(ep_, prompt, image, mime, retries=0, sink=None):
            self.asked.append((ep_["name"], prompt, image is None))
            M.add_usage(sink, {"in": 100, "out": 20, "model": ep_["model"]})
            step = script.pop(0)
            if isinstance(step, Exception):
                raise step
            return step
        M.ai_heading_request = fake
        self.addCleanup(setattr, M, "ai_heading_request", real)

    def ctx(self):
        return {"ep": ep("gemini", name="G", model="g-1"),
                "ep2": ep("claude", name="C", model="c-1"),
                "retries": 0, "max_tokens": 100, "usage": M.new_usage()}


def _blocks(*items):
    return json.dumps({"blocks": [
        {"id": i, "answer": a, "role": r, "reason": "because"}
        for i, a, r in items]})


def _levels(*items):
    return json.dumps({"levels": [{"id": i, "level": lv} for i, lv in items]})


class HeadPagesField(unittest.TestCase):
    def test_the_cap_is_parsed_like_every_number(self):
        self.assertEqual(M.parse_head_pages(None), (40, ""))
        self.assertEqual(M.parse_head_pages("1"), (1, ""))
        self.assertEqual(M.parse_head_pages("500"), (500, ""))
        for bad in ("", "0", "501", "x"):
            cap, err = M.parse_head_pages(bad)
            self.assertIsNone(cap, bad)
            self.assertIn("Heading pages per file", err)

    def test_only_heading_detectors_start_it(self):
        self.assertEqual(M.heading_findings([
            {"detector": "skipped-level"}, {"detector": "one-row-table"}]),
            [{"detector": "skipped-level"}])
        self.assertEqual(M.heading_findings(None), [])


@needs_pdf
class HeadingCandidates(_Quiet):
    """Candidates: a heading, larger type, or bold type — read from the
    content and the tree, with the words of the block's line."""

    def test_candidates_by_tag_size_and_bold(self):
        import fitz
        path = _heading_pdf(self.p("h.pdf"), [H_PAGE_ONE])
        with _pikepdf.open(path) as pdf:
            doc = fitz.open(path)
            try:
                by_page, els, text_blocks, blank = M.heading_candidates(
                    pdf, doc)
            finally:
                doc.close()
        got = [(b["id"], b["role"], b["size"], b["bold"], b["words"])
               for b in by_page[0]]
        self.assertEqual(got, [
            (1, "H1", 18.0, False, "Chapter One Introduction"),
            (4, "P", 10.0, True, "Method"),
            (6, "P", 14.0, False, "Results and Discussion")])
        downs = [b["down"] for b in by_page[0]]
        self.assertEqual(downs, sorted(downs))
        self.assertEqual((text_blocks, blank), (6, 0))

    def test_spaces_in_the_body_font_after_a_bold_title(self):
        """1.19.1: a bold title followed by spaces set in the body font
        is bold; one followed by a word in the body font is not; spaces
        alone in the body font are not a candidate (nor counted blank)."""
        import fitz
        path = _heading_pdf(self.p("s.pdf"), [[
            ("H1", 18, "Appendix Two", False),
            ("P", 10, "Survey Form Title", "bold+spaces"), H_BODY,
            ("P", 10, "Background", True), H_BODY,
            ("P", 10, "Mostly bold line", "bold+word"),
            ("P", 10, "   ", False), H_BODY]])
        with _pikepdf.open(path) as pdf:
            runs = M._page_text_runs(pdf.pages[0])
            doc = fitz.open(path)
            try:
                by_page, _els, _n, blank = M.heading_candidates(pdf, doc)
            finally:
                doc.close()
        self.assertEqual([runs[i]["bold"] for i in (1, 3, 5, 6)],
                         [True, True, False, False])
        self.assertEqual(set(runs[1]), {"size", "bold", "x", "y", "runs",
                                        "shows"})
        self.assertEqual([b["id"] for b in by_page[0]], [1, 2, 4])
        self.assertEqual(blank, 0)

    def test_spaces_count_only_in_a_simple_font(self):
        """A Type0 font's bytes are not read as characters, so its spaces
        still count against bold; a TrueType font's are read."""
        P = _pikepdf
        pdf = P.new()
        bold = P.Dictionary(Type=P.Name.Font, Subtype=P.Name.Type1,
                            BaseFont=P.Name("/Helvetica-Bold"))
        t0 = P.Dictionary(Type=P.Name.Font, Subtype=P.Name.Type0,
                          BaseFont=P.Name.Helvetica)
        tt = P.Dictionary(Type=P.Name.Font, Subtype=P.Name.TrueType,
                          BaseFont=P.Name.Helvetica)
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(Font=P.Dictionary(F1=bold, F2=t0,
                                                        F3=tt))
        page.Contents = pdf.make_stream(
            b"/P <</MCID 0>> BDC BT /F1 10 Tf 72 700 Td (Title) Tj "
            b"/F2 10 Tf (  ) Tj ET EMC\n"
            b"/P <</MCID 1>> BDC BT /F1 10 Tf 72 680 Td (Title) Tj "
            b"q /F3 10 Tf (  ) Tj Q ET EMC")
        runs = M._page_text_runs(pdf.pages[0])
        self.assertEqual((runs[0]["bold"], runs[1]["bold"]), (False, True))

    def test_only_spaces_and_run_bytes(self):
        P = _pikepdf
        self.assertTrue(M._only_spaces(b"  "))
        self.assertTrue(M._only_spaces(b"\xa0"))
        self.assertTrue(M._only_spaces(b""))
        self.assertFalse(M._only_spaces(b" a "))
        self.assertEqual(M._run_bytes("Tj", [P.String(b"ab")]), b"ab")
        self.assertEqual(M._run_bytes("TJ", [P.Array([P.String(b"a"), -120,
                                                      P.String(b" ")])]),
                         b"a ")
        self.assertEqual(M._run_bytes('"', [0, 0, P.String(b"c")]), b"c")

    def test_a_file_of_body_text_has_no_candidate(self):
        import fitz
        path = _heading_pdf(self.p("b.pdf"), [[H_BODY, H_BODY, H_BODY]])
        with _pikepdf.open(path) as pdf:
            doc = fitz.open(path)
            try:
                by_page, _els, _n, _b = M.heading_candidates(pdf, doc)
            finally:
                doc.close()
        self.assertEqual(by_page, {})

    def test_a_blank_bold_line_is_left_out_and_counted(self):
        import fitz
        path = _heading_pdf(self.p("e.pdf"), [[
            ("H1", 18, "Chapter One", False), H_BODY,
            ("P", 10, "   ", True), H_BODY]])
        with _pikepdf.open(path) as pdf:
            doc = fitz.open(path)
            try:
                by_page, _els, _n, blank = M.heading_candidates(pdf, doc)
            finally:
                doc.close()
        self.assertEqual([b["id"] for b in by_page[0]], [1])
        self.assertEqual(blank, 1)

    def test_a_centred_line_is_read_whole(self):
        import fitz
        path = _heading_pdf(self.p("c.pdf"), [[H_BODY]])
        with _pikepdf.open(path) as pdf:
            doc = fitz.open(path)
            try:
                # The block's first run at 300 pt; its line begins at 72.
                words = M._first_words(doc[0], 300, 740, 10)
            finally:
                doc.close()
        self.assertTrue(words.startswith("Body text"), words)


@needs_pdf
class AssessHeadings(_HeadScript, _Quiet):
    """The two steps, the closed answer set, and the checks."""

    def test_pages_then_the_outline(self):
        path = _heading_pdf(self.p("h.pdf"), [H_PAGE_ONE])
        before = Path(path).read_bytes()
        self.scripted([
            _blocks((1, "heading", ""), (4, "heading", ""),
                    (6, "not-heading", "P")),
            _levels((1, 1), (4, 2))])
        ctx = self.ctx()
        res = M.assess_headings(path, ctx, 40, self.said.append)
        self.assertEqual(Path(path).read_bytes(), before)
        self.assertEqual(ctx["usage"]["in"], 0)      # tier 1's count
        self.assertEqual([(a[0], a[2]) for a in self.asked],
                         [("C", False), ("C", True)])
        self.assertIn("id 4 | tag P | 10.0 pt bold |", self.asked[0][1])
        self.assertIn("Method", self.asked[0][1])
        self.assertIn("id 1 | page 1 | tag H1", self.asked[1][1])
        got = [(p["element"], p["current"], p["proposed"], p["change"],
                p["checks"]) for p in res["proposals"]]
        self.assertEqual(got, [
            ("#1 H1", "H1", "H1", "", []),
            ("#4 P", "P", "H2", "Yes", []),
            # 1.19.1: "not a heading", not the role the AI suggested.
            ("#6 P", "P", "not a heading", "", [])])
        self.assertEqual((res["requests"], res["sent"], res["sent_pages"],
                          res["refused"], res["served"]),
                         (2, 2, 1, 0, "c-1"))
        self.assertEqual(res["usage"]["in"], 200)

    def test_a_role_for_a_block_not_a_heading_is_not_proposed(self):
        """1.19.1: a P called not-heading reads "not a heading", no change,
        whatever role the AI suggests; a heading called not-heading still
        gets the suggested role, as a change."""
        path = _heading_pdf(self.p("h.pdf"), [H_PAGE_ONE])
        self.scripted([
            json.dumps({"blocks": [
                {"id": 1, "answer": "not-heading", "role": "P",
                 "reason": "a running head"},
                {"id": 4, "answer": "not-heading", "role": "Caption",
                 "reason": "labels a chart"},
                {"id": 6, "answer": "not-heading", "role": "P",
                 "reason": "body"}]}),
            _levels()])
        res = M.assess_headings(path, self.ctx(), 40, self.said.append)
        got = dict((p["element"], (p["proposed"], p["change"], p["reason"]))
                   for p in res["proposals"])
        self.assertEqual(got["#1 H1"], ("P", "Yes", "a running head"))
        self.assertEqual(got["#4 P"], (
            "not a heading", "",
            "labels a chart (Role suggested, not proposed: Caption.)"))
        self.assertEqual(got["#6 P"], ("not a heading", "", "body"))

    def test_a_heading_called_not_heading_with_no_role_is_a_change(self):
        path = _heading_pdf(self.p("h.pdf"), [[
            ("H1", 18, "Chapter One Introduction", False), H_BODY,
            ("H2", 14, "Running head text", False), H_BODY]])
        self.scripted([
            _blocks((1, "heading", ""), (3, "not-heading", "")),
            _levels((1, 1))])
        res = M.assess_headings(path, self.ctx(), 40, self.said.append)
        got = dict((p["element"], (p["proposed"], p["change"]))
                   for p in res["proposals"])
        self.assertEqual(got["#1 H1"], ("H1", ""))
        self.assertEqual(got["#3 H2"], ("not a heading", "Yes"))

    def test_answers_outside_the_closed_set_are_refused(self):
        path = _heading_pdf(self.p("h.pdf"), [H_PAGE_ONE])
        self.scripted([
            json.dumps({"blocks": [
                {"id": 1, "answer": "heading"},
                {"id": 1, "answer": "not-heading"},
                {"id": 99, "answer": "heading"},
                {"id": 4, "answer": "maybe"},
                {"id": "x", "answer": "heading"},
                {"id": 6, "answer": "not-heading", "role": "Span"}]}),
            _levels((1, 7), (1, 1), (4, 2), (1, 3))])
        res = M.assess_headings(path, self.ctx(), 40, self.said.append)
        self.assertEqual(res["refused"], 5 + 3)
        got = dict((p["element"], (p["answer"], p["checks"]))
                   for p in res["proposals"])
        self.assertEqual(got["#1 H1"], ("heading", []))
        # A level of 7, given first, is refused; the 1 after it stands.
        self.assertEqual([p["proposed"] for p in res["proposals"]
                          if p["element"] == "#1 H1"], ["H1"])
        self.assertEqual(got["#4 P"], ("no answer", ["unanswered"]))
        self.assertEqual(got["#6 P"], ("no answer", ["unanswered"]))

    def test_a_reply_that_is_not_json_answers_nothing(self):
        path = _heading_pdf(self.p("h.pdf"), [H_PAGE_ONE])
        self.scripted(["I think the first one is a heading."])
        res = M.assess_headings(path, self.ctx(), 40, self.said.append)
        self.assertEqual((res["refused"], res["requests"]), (1, 1))
        self.assertEqual({p["answer"] for p in res["proposals"]},
                         {"no answer"})

    def test_the_checks_mark_what_they_find(self):
        page = [("P", 10, "Part One", True), ("P", 10, "Part Two", True),
                ("P", 10, "Part Three", True)]
        path = _heading_pdf(self.p("h.pdf"), [page, H_PAGE_ONE])
        self.scripted([
            _blocks((1, "heading", ""), (2, "heading", ""),
                    (3, "heading", "")),
            _blocks((4, "heading", ""), (7, "heading", ""),
                    (9, "not-heading", "")),
            _levels((1, 2), (2, 2), (3, 4), (4, 4))])
        res = M.assess_headings(path, self.ctx(), 40, self.said.append)
        got = dict((p["element"], p["checks"]) for p in res["proposals"])
        every = "every block on the page called a heading"
        self.assertEqual(got["#1 P"], [every, "the first heading is not H1"])
        self.assertEqual(got["#3 P"], [every, "skipped level"])
        self.assertEqual(got["#7 P"], ["no level given"])
        self.assertEqual(res["checks"][every], 3)
        self.assertEqual(res["checks"]["skipped level"], 1)

    def test_the_cap_and_a_failed_page(self):
        path = _heading_pdf(self.p("h.pdf"), [H_PAGE_ONE, H_PAGE_ONE, H_PAGE_ONE])
        self.scripted([M.AIError("HTTP 500 — server"),
                       _blocks((8, "heading", ""), (11, "not-heading", ""),
                               (13, "unsure", "")),
                       _levels((8, 1))])
        res = M.assess_headings(path, self.ctx(), 2, self.said.append)
        self.assertEqual((res["pages"], res["sent_pages"], res["over_cap"],
                          res["failed"], res["requests"]), (3, 2, 1, 1, 3))
        got = dict((p["element"], (p["answer"], p["proposed"]))
                   for p in res["proposals"])
        self.assertEqual(got["#1 H1"], ("request failed", ""))
        self.assertEqual(got["#8 H1"], ("heading", "H1"))
        self.assertEqual(got["#11 P"], ("not-heading", "not a heading"))
        self.assertEqual(got["#13 P"], ("unsure", "unsure"))
        self.assertTrue(any("heading request for page 1 failed" in m
                            for m in self.said))

    def test_no_candidate_no_request(self):
        path = _heading_pdf(self.p("b.pdf"), [[H_BODY, H_BODY]])
        self.scripted([])
        res = M.assess_headings(path, self.ctx(), 40, self.said.append)
        self.assertTrue(res["no_candidates"])
        self.assertEqual(self.asked, [])
        review = []
        M.heading_steps(res, [], review)
        self.assertEqual(review, ["Heading assessment: no candidate heading "
                                  "by type or style; headings, if any, are "
                                  "set in body type"])


@needs_pdf
class HeadingsInProcess(_HeadScript, _Quiet):
    """The process mode runs the assessment for a tagged file with a
    heading finding, when the job is ticked and a tier-2 endpoint chosen;
    the file's tags are left as they were."""

    def p(self, name):
        os.makedirs(os.path.join(self.tmp, "in"), exist_ok=True)
        return os.path.join(self.tmp, "in", name)

    def fixture(self):
        # H1 then H3: a skipped level, a heading finding.
        return _heading_pdf(self.p("h.pdf"), [[
            ("H1", 18, "Chapter One", False), H_BODY,
            ("H3", 12, "A Subsection", True), H_BODY]])

    def run_one(self, path, mode="auto", **kw):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        cfg = _cfg(mode, out, ep2=ep("claude", name="C", model="c-1"), **kw)
        return M.process_one(M._entry(path, os.path.basename(path)), 1, cfg,
                             ep("gemini", name="G", model="g-1"), out)

    def test_the_assessment_runs_and_leaves_the_tags(self):
        self.scripted([_blocks((1, "heading", ""), (3, "heading", "")),
                       _levels((1, 1), (3, 2))])
        row = self.run_one(self.fixture(), ai_heads=True)
        self.assertEqual(len(self.asked), 2)
        self.assertIn("Heading assessment (tier 2, proposals only): 2 "
                      "block(s) on 1 page(s), 1 proposed change(s)",
                      row["next"])
        # The row says what tier 2 cost; its token columns are tier 1's.
        self.assertIn("tier 2 tokens: 200 in, 40 out", row["next"])
        with _pikepdf.open(row["output"]) as pdf:
            roles = [el["role"] for el in M._tree_elements(pdf)]
        self.assertIn("/H3", roles)

    def test_nothing_is_sent_without_the_job_or_in_evaluate(self):
        self.scripted([])
        self.run_one(self.fixture())
        self.run_one(self.fixture(), mode="evaluate", ai_heads=True)
        self.assertEqual(self.asked, [])

    def test_a_file_with_no_heading_finding_is_not_assessed(self):
        self.scripted([])
        path = _heading_pdf(self.p("ok.pdf"), [[
            ("H1", 18, "Chapter One", False), H_BODY,
            ("H2", 14, "A Section", False), H_BODY]])
        row = self.run_one(path, ai_heads=True)
        self.assertEqual(self.asked, [])
        self.assertNotIn("headings", row)

    def test_a_failure_costs_the_assessment_not_the_row(self):
        real = M.assess_headings

        def boom(*a, **k):
            raise RuntimeError("bad tree")
        M.assess_headings = boom
        try:
            row = self.run_one(self.fixture(), ai_heads=True)
        finally:
            M.assess_headings = real
        self.assertEqual(row["status"], "Processed")
        self.assertIn("The heading assessment could not run (RuntimeError)",
                      row["next"])


@needs_pdf
class HeadingsRun(_HeadScript, _Quiet):
    """The whole run: the Summary's lines, the Headings sheet and the
    checklist's section."""

    def test_summary_sheet_and_checklist(self):
        import openpyxl
        src_dir = os.path.join(self.tmp, "in")
        os.makedirs(src_dir)
        src = _heading_pdf(os.path.join(src_dir, "h.pdf"), [[
            ("H1", 18, "Chapter One", False), H_BODY,
            ("H3", 12, "A Subsection", True), H_BODY]])
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        self.scripted([_blocks((1, "heading", ""), (3, "heading", "")),
                       _levels((1, 1), (3, 2))])
        written = {}
        real = M.write_report

        def write(path, rows, pairs, rgb, **k):
            written["pairs"], written["kw"] = dict(pairs), k
            return real(path, rows, pairs, rgb, **k)
        M.write_report = write
        try:
            cfg = _cfg("auto", out, ai_heads=True, head_pages=40,
                       ep2=ep("claude", name="C", model="c-1"),
                       entries=[M._entry(src, "h.pdf")], source="test")
            M.process_worker({"branding": {}}, cfg,
                             ep("gemini", name="G", model="g-1"))
        finally:
            M.write_report = real
        pairs = written["pairs"]
        self.assertEqual(pairs["AI tier"],
                         "2 — alt text and titles on G; headings on C")
        self.assertEqual(pairs["Heading assessment"],
                         "1 file(s) assessed, 0 with no candidate heading; "
                         "tier 2 (C), proposals only")
        self.assertEqual(pairs["  requests"], "2 sent, 0 failed, 0 answer(s) "
                         "refused")
        self.assertEqual(pairs["  candidate pages"],
                         "1 sent, 0 over the cap of 40 a file")
        self.assertEqual(pairs["  proposals"],
                         "2 block(s): 2 H1-H6; 1 proposed change(s)")
        self.assertEqual(pairs["  tokens"], "200 in, 40 out")
        self.assertEqual(pairs["  blank blocks left out"],
                         "0 (bold or large type with no words on its line)")
        rows = written["kw"]["headings"]
        self.assertEqual([r[5] for r in rows], ["H1", "H2"])
        self.assertEqual([r[6] for r in rows], ["", "Yes"])
        runs = [n for n in os.listdir(out) if n.startswith("DC_OCR_Output_")]
        run = os.path.join(out, runs[0])
        book = [n for n in os.listdir(run) if n.endswith(".xlsx")][0]
        wb = openpyxl.load_workbook(os.path.join(run, book))
        self.assertEqual([c.value for c in wb["Headings"][1]],
                         M.HEADING_HEADERS)
        folder = os.path.join(run, runs[0].replace("DC_OCR_Output_",
                                                   "DC_OCR_Checklists_"))
        page = Path(os.path.join(folder, "001-h.html")).read_text(
            encoding="utf-8")
        self.assertIn("<h2>Heading proposals (tier 2)</h2>", page)
        self.assertIn("#3 H3: H3 → H2", page)
        levels = _outline(page)[3]
        for a, b in zip(levels, levels[1:]):
            self.assertLessEqual(b, a + 1, levels)


class HeadingSettings(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.model = _model(self.tmp)
        self.tools = {"ocrmypdf": True, "tesseract": True,
                      "ghostscript": True, "pikepdf": True,
                      "pymupdf": True, "python-docx": True,
                      "python-pptx": True}
        self.ai = {"endpoints": [ep("gemini", name="G"),
                                 ep("claude", name="C")], "default": "G"}

    def start(self, **kw):
        req = {"paths": [self.model[0]["path"]], "mode": "auto",
               "save": "copy", "out_dir": self.tmp, "engine": "local",
               "ai_alt": True, "endpoint": "G"}
        req.update(kw)
        return M.validate_start(req, self.model, self.tools, self.ai)

    def test_the_job_needs_a_tier_2_endpoint(self):
        msg, cfg, _ep = self.start(ai_heads=True)
        self.assertIn("Assessing headings is a tier-2 job", msg)
        msg, cfg, _ep = self.start(ai_heads=True, endpoint2="C",
                                   head_pages="12")
        self.assertEqual(msg, "")
        self.assertEqual((cfg["ai_heads"], cfg["head_pages"]), (True, 12))
        msg, cfg, _ep = self.start()
        self.assertEqual((cfg["ai_heads"], cfg["head_pages"]), (False, 40))
        msg, cfg, _ep = self.start(head_pages="0")
        self.assertIn("Heading pages per file", msg)

    def test_the_page_sends_and_keeps_the_job(self):
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="aiheads"', 'id="aiheadpages"',
                      "ai_heads:aiheads.checked&&!aiheads.disabled",
                      "head_pages:aiheadpages.value.trim()"):
            self.assertIn(token, page)
        for name in ("aiheads", "aiheadpages"):
            self.assertIn(name, M.FORM_FIELDS)


HEAD_DRIVE = r"""
const out={};
endpoint.value='G'; endpoint2.value=''; syncAI();
out.noTier2={heads:aiheads.disabled, pages:aiheadpages.disabled};
endpoint2.value='C'; aiheads.checked=false; syncAI();
out.unticked={heads:aiheads.disabled, pages:aiheadpages.disabled};
aiheads.checked=true; syncAI();
out.ticked={heads:aiheads.disabled, pages:aiheadpages.disabled};
console.log(JSON.stringify(out));
"""


class HeadingPageDriven(unittest.TestCase):
    def test_the_job_follows_the_tier_2_choice(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = M.build_page({"branding": {}}).decode("utf-8")
        at = page.find("function syncAI(")
        depth, i = 0, page.index("{", at)
        for j in range(i, len(page)):
            depth += {"{": 1, "}": -1}.get(page[j], 0)
            if depth == 0:
                break
        done = subprocess.run([node, "-e", TIER_NODE + page[at:j + 1] + "\n"
                               + HEAD_DRIVE], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0,
                         done.stderr.decode("utf-8", "replace"))
        got = json.loads(done.stdout.decode("utf-8").strip())
        self.assertEqual(got, {"noTier2": {"heads": True, "pages": True},
                               "unticked": {"heads": False, "pages": True},
                               "ticked": {"heads": False, "pages": False}})


# ---------------------------------------------------------------------------
# Part D3 (1.20.0): contrast and reading-order notes.
# ---------------------------------------------------------------------------
def _notes_pdf(path, across=True, gradient=True, empty=False):
    """Two tagged pages with a ParentTree, as MuPDF needs to read the
    structure. Page 1, one column: black text, grey text that fails
    (0.6 g, #999999, 10 pt), text over a gradient image (not one colour
    behind it) and an invisible line (3 Tr, an OCR layer). Page 2: a
    full-width heading over two columns of two blocks each, the tree
    reading across the columns (or down them)."""
    P = _pikepdf
    pdf = P.new()
    font = pdf.make_indirect(P.Dictionary(
        Type=P.Name.Font, Subtype=P.Name.Type1, BaseFont=P.Name.Helvetica,
        Encoding=P.Name.WinAnsiEncoding))
    grad = pdf.make_stream(bytes(v for i in range(256) for v in (i, i, i)))
    grad.Type, grad.Subtype = P.Name.XObject, P.Name.Image
    grad.Width, grad.Height, grad.BitsPerComponent = 256, 1, 8
    grad.ColorSpace = P.Name.DeviceRGB
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name.Document, P=tree))
    kids, nums = [], []

    def page_of(blocks, order, number):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(Font=P.Dictionary(F1=font),
                                      XObject=P.Dictionary(Im0=grad))
        page.StructParents = number
        parts, els = [], {}
        for mcid, (name, role, body) in enumerate(blocks):
            parts.append(b"/%s <</MCID %d>> BDC %s EMC" % (
                role.encode(), mcid, body))
            els[name] = (role, mcid)
        if gradient and number == 0:
            parts.insert(2, b"/Artifact BMC q 300 0 0 40 72 600 cm /Im0 Do "
                            b"Q EMC")
        page.Contents = pdf.make_stream(b"\n".join(parts))
        made = [None] * len(blocks)
        for name in order:
            role, mcid = els[name]
            el = pdf.make_indirect(P.Dictionary(
                Type=P.Name.StructElem, S=P.Name("/" + role), P=doc,
                Pg=page.obj, K=mcid))
            kids.append(el)
            made[mcid] = el
        nums.extend([number, P.Array(made)])

    def text(x, y, size, words, colour=b"0 g", mode=b""):
        return b"%s BT %s /F1 %d Tf %d %d Td (%s) Tj ET" % (
            colour, mode, size, x, y, words)
    page_of([("black", "P", text(72, 720, 12, b"Black text on white paper")),
             ("grey", "P", text(72, 680, 10, b"Grey text that is too light",
                                b"0.6 g")),
             ("over", "P", text(80, 612, 12, b"Text over a gradient")),
             ("ocr", "P", text(72, 500, 12, b"Invisible layer", b"0 g",
                               b"3 Tr"))],
            ["black", "grey", "over", "ocr"], 0)

    def block(x, y, name):
        return b" ".join(text(x, y - 14 * k, 10, b"Line %d of block %s" % (
            k, name)) for k in range(3))
    blocks = [("T", "H1", text(72, 720, 18, b"A Title Across the Page")),
              ("L1", "P", block(72, 650, b"L1")),
              ("L2", "P", block(72, 500, b"L2")),
              ("R1", "P", block(320, 650, b"R1")),
              ("R2", "P", block(320, 500, b"R2"))]
    order = (["T", "L1", "R1", "L2", "R2"] if across
             else ["T", "L1", "L2", "R1", "R2"])
    if empty:                   # an empty paragraph: only spaces
        blocks.append(("E", "P", text(72, 300, 10, b"   ")))
        order.insert(1, "E")
    page_of(blocks, order, 1)
    doc.K = P.Array(kids)
    tree.K = doc
    tree.ParentTree = pdf.make_indirect(P.Dictionary(Nums=P.Array(nums)))
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.Root.Lang = P.String("en-US")
    pdf.docinfo["/Title"] = "Notes fixture"
    pdf.save(path)
    return path


def _notes_reply(contrast=None, order=None):
    data = {}
    if contrast is not None:
        data["contrast"] = [{"id": i, "answer": a, "reason": "because"}
                            for i, a in contrast]
    if order is not None:
        data["order"] = dict(order, reason="because")
    return json.dumps(data)


def _unit(x0, y0, x1, y1, std="P"):
    return {"path": (0,), "std": std, "raw": std, "bbox": [x0, y0, x1, y1],
            "words": ""}


@needs_pdf
class StructureTextMissing(_HeadScript, _Quiet):
    """A PyMuPDF that cannot read a page's structure with its layout: the
    probe is forced to say so, contrast still runs, and reading order says
    it was not checked, on the row and on the Summary."""

    def setUp(self):
        super().setUp()
        self.saved = dict(M._STRUCT_TEXT)
        M._STRUCT_TEXT["ok"] = False
        self.addCleanup(lambda: (M._STRUCT_TEXT.clear(),
                                 M._STRUCT_TEXT.update(self.saved)))

    def test_contrast_runs_and_order_says_why_not(self):
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"))
        self.scripted([_notes_reply([(1, "low-contrast"), (2, "unsure")])])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        self.assertEqual((res["flagged"], res["order_pages"],
                          len(self.asked)), (1, 0, 1))
        self.assertEqual(res["order_unsupported"], M._pymupdf_version())
        self.assertEqual([n["kind"] for n in res["notes"]],
                         ["Contrast", "Contrast"])
        manual, review = [], []
        M.note_steps(res, manual, review)
        self.assertIn("Reading order not checked: PyMuPDF {} does not read "
                      "a page's structure with its layout (1.27.1 and later "
                      "do)".format(M._pymupdf_version()), review)
        pairs = dict(M.note_summary([{"notes": res}], {
            "ai_notes": True, "ep2": {"name": "C"}}))
        self.assertTrue(pairs["  reading order"].startswith(
            "not checked: PyMuPDF"), pairs["  reading order"])

    def test_the_probe_answers_and_is_kept(self):
        M._STRUCT_TEXT.clear()
        first = M.structure_text_supported()
        self.assertIsInstance(first, bool)
        self.assertEqual(M._STRUCT_TEXT, {"ok": first})
        self.assertIs(M.structure_text_supported(), first)


class NotePagesField(unittest.TestCase):
    def test_the_cap_is_parsed_like_every_number(self):
        self.assertEqual(M.parse_note_pages(None), (40, ""))
        self.assertEqual(M.parse_note_pages("1"), (1, ""))
        self.assertEqual(M.parse_note_pages("500"), (500, ""))
        for bad in ("", "0", "501", "x"):
            cap, err = M.parse_note_pages(bad)
            self.assertIsNone(cap, bad)
            self.assertIn("Notes pages per file", err)


class ContrastArithmetic(unittest.TestCase):
    def test_the_wcag_ratio(self):
        self.assertAlmostEqual(M.contrast_ratio((0, 0, 0), (255, 255, 255)),
                               21.0, places=6)
        self.assertEqual(round(M.contrast_ratio((0x76,) * 3, (255,) * 3), 2),
                         4.54)
        self.assertEqual(round(M.contrast_ratio((0x99,) * 3, (255,) * 3), 2),
                         2.85)
        self.assertEqual(M.contrast_ratio((1, 2, 3), (200, 100, 50)),
                         M.contrast_ratio((200, 100, 50), (1, 2, 3)))

    def test_traced_colours(self):
        self.assertEqual(M._srgb((0.6,), 1), (153, 153, 153))
        self.assertEqual(M._srgb((1.0, 0.0, 0.0), 3), (255, 0, 0))
        self.assertEqual(M._srgb((0, 0, 0, 1), 4), (0, 0, 0))
        self.assertEqual(M._srgb((0, 0, 0, 0), 4), (255, 255, 255))

    def test_runs_are_joined_and_large_text_is_named(self):
        def span(x0, x1, size=10, color=(0,), font="Helvetica", kind=0,
                 y=100):
            return {"bbox": (x0, y, x1, y + size), "color": color,
                    "colorspace": 1, "size": size, "flags": 0,
                    "font": font, "type": kind, "opacity": 1.0,
                    "chars": [(ord("a"), 0, (0, 0), (0, 0, 0, 0))]}
        runs, invisible = M.text_runs([
            span(10, 20), span(21, 30), span(31, 40, color=(0.5,)),
            span(10, 20, kind=3), span(10, 20, size=18, y=200),
            span(10, 20, size=14, font="Helvetica-Bold", y=300),
            span(10, 20, size=14, y=400)])
        self.assertEqual(invisible, 1)
        self.assertEqual([(r["bbox"][0], r["bbox"][2]) for r in runs],
                         [(10, 30), (31, 40), (10, 20), (10, 20), (10, 20)])
        self.assertEqual([r["large"] for r in runs],
                         [False, False, True, True, False])


class OrderLayout(unittest.TestCase):
    """The layout check on boxes alone."""

    def test_two_columns_read_down_then_across(self):
        title = _unit(72, 50, 540, 70, "H1")
        l1, l2 = _unit(72, 100, 290, 200), _unit(72, 210, 290, 300)
        r1, r2 = _unit(320, 100, 540, 200), _unit(320, 210, 540, 300)
        down = M.order_check([title, l1, l2, r1, r2])
        self.assertEqual((down["out_of_place"], down["columns"],
                          down["across"]), (0, 2, False))
        across = M.order_check([title, l1, r1, l2, r2])
        self.assertEqual((across["out_of_place"], across["columns"],
                          across["across"]), (1, 2, True))
        self.assertEqual(across["layout"], [0, 1, 3, 2, 4])

    def test_one_column_and_a_float(self):
        page = [_unit(72, 100, 540, 150), _unit(72, 160, 540, 400,
                                                "Figure"),
                _unit(72, 410, 540, 500)]
        got = M.order_check(page)
        self.assertEqual((got["out_of_place"], got["columns"], got["floats"],
                          got["across"]), (0, 1, 1, False))
        got = M.order_check([page[2], page[0], page[1]])
        self.assertEqual(got["out_of_place"], 1)
        self.assertEqual(M.order_check([])["units"], 0)


class NoteReplies(unittest.TestCase):
    RUNS = [{"id": 1}, {"id": 2}]
    UNITS = [{"id": 1}, {"id": 2}, {"id": 3}]

    def read(self, reply, runs=RUNS, units=UNITS):
        res = {"refused": 0}
        got, order = M.read_note_reply(reply, runs, units, res)
        return got, order, res["refused"]

    def test_a_good_reply(self):
        got, order, refused = self.read(_notes_reply(
            [(1, "readable"), (2, "low-contrast")],
            {"answer": "out-of-order", "order": [2, 1, 3]}))
        self.assertEqual(refused, 0)
        self.assertEqual({k: v["answer"] for k, v in got.items()},
                         {1: "readable", 2: "low-contrast"})
        self.assertEqual(order["order"], [2, 1, 3])

    def test_what_is_refused_and_counted(self):
        self.assertEqual(self.read("not json")[2], 1)
        got, order, refused = self.read(_notes_reply(
            [(1, "fine"), (9, "readable"), (2, "unsure"), (2, "readable")],
            {"answer": "sideways"}))
        self.assertEqual((list(got), order, refused), ([2], None, 4))
        got, _o, refused = self.read(_notes_reply(
            [(1, "in-picture"), (2, "not-visible")]), units=[])
        self.assertEqual(({k: v["answer"] for k, v in got.items()}, refused),
                         ({1: "in-picture", 2: "not-visible"}, 0))
        for bad in ([2, 1], [1, 1, 2, 3], [1, 2, 4], ["x"]):
            got, order, refused = self.read(_notes_reply(
                [], {"answer": "out-of-order", "order": bad}))
            self.assertEqual((order, refused), (None, 1), bad)
        got, order, refused = self.read(json.dumps({"order": {
            "answer": "in-order"}}), units=self.UNITS)
        self.assertEqual((order["answer"], refused), ("in-order", 1))


@needs_pdf
class NotesMeasured(_Quiet):
    """The fixture's pages, measured and read by MuPDF and the module's
    own walk, with no AI."""

    def test_contrast_as_drawn(self):
        import fitz
        doc = fitz.open(_notes_pdf(os.path.join(self.tmp, "n.pdf")))
        try:
            runs, invisible = M.measure_page_contrast(doc[0])
        finally:
            doc.close()
        self.assertEqual(invisible, 1)
        self.assertEqual([(r["verdict"], r["ratio"], M._hex(r["bg"]),
                           r["why"]) for r in runs], [
            ("passes", 21.0, "#FFFFFF", ""),
            ("fails", 2.85, "#FFFFFF", ""),
            ("cannot measure", None, "", "background not one colour")])

    def test_a_colour_not_seen_where_it_is_drawn(self):
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "Hidden under a box", fontsize=12)
        page.draw_rect(fitz.Rect(60, 80, 300, 110), color=None,
                       fill=(1, 1, 1))
        try:
            runs, _ = M.measure_page_contrast(page)
        finally:
            doc.close()
        self.assertEqual([(r["verdict"], r["why"]) for r in runs],
                         [("cannot measure",
                           "its colour is not seen where it is drawn")])

    def test_large_text_needs_3_to_1(self):
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        grey = (0x94 / 255.0,) * 3          # 3.03:1 on white
        page.insert_text((72, 100), "Large grey heading", fontsize=20,
                         color=grey)
        page.insert_text((72, 200), "Small grey body text", fontsize=10,
                         color=grey)
        try:
            runs, _ = M.measure_page_contrast(page)
        finally:
            doc.close()
        self.assertEqual([(r["large"], r["verdict"], r["ratio"])
                          for r in runs],
                         [(True, "passes", 3.03), (False, "fails", 3.03)])

    def test_white_on_a_dark_box_is_measured(self):
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.draw_rect(fitz.Rect(60, 70, 400, 120), color=None,
                       fill=(0, 0.2, 0.4))
        page.insert_text((72, 100), "White on navy", fontsize=12,
                         color=(1, 1, 1))
        try:
            runs, _ = M.measure_page_contrast(page)
        finally:
            doc.close()
        self.assertEqual([(r["verdict"], M._hex(r["bg"])) for r in runs],
                         [("passes", "#003366")])

    @needs_structure
    def test_the_tree_order_is_read_and_named(self):
        import fitz
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"))
        doc = fitz.open(path)
        try:
            units = M.order_units(json.loads(doc[1].get_text(
                "json", flags=fitz.TEXT_COLLECT_STRUCTURE)))
        finally:
            doc.close()
        with _pikepdf.open(path) as pdf:
            by_path = {e["path"]: e for e in M._tree_elements(pdf)}
        self.assertEqual([(by_path[u["path"]]["role"],
                           u["words"].split()[-1])
                          for u in units],
                         [("/H1", "Page"), ("/P", "L1"), ("/P", "R1"),
                          ("/P", "L2"), ("/P", "R2")])
        got = M.order_check(units)
        self.assertEqual((got["across"], got["out_of_place"]), (True, 1))


@needs_pdf
@needs_structure
class NotesAssessed(_HeadScript, _Quiet):
    """assess_notes() with the tier-2 endpoint scripted: what is sent, and
    the checks on what comes back."""

    def test_the_two_pages_and_their_checks(self):
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"))
        self.scripted([_notes_reply([(1, "readable"), (2, "low-contrast")]),
                       _notes_reply(order={"answer": "in-order"})])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        self.assertEqual((res["flagged"], res["sent_pages"], res["requests"],
                          res["refused"], res["invisible"]), (2, 2, 2, 0, 1))
        self.assertEqual(res["contrast"], {"passes": 14, "fails": 1,
                                           "cannot measure": 1})
        first, second = self.asked[0][1], self.asked[1][1]
        self.assertIn("CONTRAST.", first)
        self.assertNotIn("READING ORDER.", first)
        self.assertIn("id 1 | #999999 | 10 pt |", first)
        self.assertIn("READING ORDER.", second)
        self.assertNotIn("CONTRAST.", second)
        self.assertIn("id 3 | P |", second)
        self.assertFalse(self.asked[0][2])      # an image went with it
        notes = res["notes"]
        self.assertEqual([(n["page"], n["kind"], n["answer"], n["checks"])
                          for n in notes], [
            (1, "Contrast", "readable", ["AI disagrees with measurement"]),
            (1, "Contrast", "low-contrast", []),
            (2, "Reading order", "in-order",
             ["layout check found columns read across"])])
        self.assertEqual(notes[0]["measured"], "2.85:1, fails (needs 4.5:1)")
        self.assertEqual(notes[0]["colours"], "#999999 on #FFFFFF")
        self.assertEqual(notes[2]["element"], "5 block(s): #5 H1 at 12% "
                         "across, 7% down; #6 P at 12% across, 17% down; #7 "
                         "P at 52% across, 17% down; #8 P at 12% across, 36% "
                         "down; #9 P at 52% across, 36% down")
        self.assertEqual(notes[2]["measured"], "layout: 2 columns, 1 "
                         "block(s) out of place, reads across columns")
        self.assertEqual(res["checks"], {
            "AI disagrees with measurement": 1,
            "layout check found columns read across": 1})
        self.assertEqual(res["usage"]["in"], 200)

    def test_a_proposed_order_is_named_by_element(self):
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"))
        self.scripted([_notes_reply([(1, "low-contrast"), (2, "unsure")]),
                       _notes_reply(order={"answer": "out-of-order",
                                           "order": [1, 2, 4, 3, 5]})])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        order = res["notes"][2]
        self.assertEqual((order["answer"], order["proposed"], order["checks"]),
                         ("out-of-order", "#5 H1 at 12% across, 7% down; "
                          "#6 P at 12% across, 17% down; #8 P at 12% across, "
                          "36% down; #7 P at 52% across, 17% down; #9 P at "
                          "52% across, 36% down", []))
        self.scripted([_notes_reply([(1, "low-contrast"), (2, "unsure")]),
                       _notes_reply(order={"answer": "out-of-order",
                                           "order": [1, 2, 3, 4, 5]})])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        self.assertEqual(res["notes"][2]["checks"],
                         ["proposed order is the current order"])

    def test_the_cap_a_failure_and_an_untagged_file(self):
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"))
        self.scripted([M.AIError("boom")])
        res = M.assess_notes(path, self.ctx(), 1, lambda m: None)
        self.assertEqual((res["sent_pages"], res["over_cap"], res["failed"],
                          res["sent"]), (1, 1, 1, 0))
        self.assertEqual([n["answer"] for n in res["notes"]],
                         ["request failed", "request failed",
                          "not sent (over the limit)"])
        self.scripted([_notes_reply([(1, "low-contrast"), (2, "unsure")])])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None,
                             tagged=False)
        self.assertEqual((res["flagged"], res["order_pages"], len(self.asked)),
                         (1, 0, 1))
        self.assertEqual([n["kind"] for n in res["notes"]],
                         ["Contrast", "Contrast"])
        steps_m, steps_r = [], []
        M.note_steps(res, steps_m, steps_r)
        self.assertIn("Reading order not checked: the file has no tags of "
                      "its own", steps_r)
        self.assertIn("1 text run(s) measured below the WCAG 2.1 AA contrast "
                      "ratio (1.4.3) — see the Page Notes sheet", steps_m)

    def test_a_measured_fail_is_sent_for_its_exception(self):
        # 1.21.0: page 1 holds only a measured fail and is sent, so the
        # endpoint can say it is part of a pictured screen; page 2 is two
        # columns read down, in doubt, and sent.
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"), across=False,
                          gradient=False)
        self.scripted([_notes_reply([(1, "in-picture")]),
                       _notes_reply(order={"answer": "in-order"})])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        self.assertEqual((res["flagged"], res["requests"]), (2, 2))
        self.assertEqual([(n["kind"], n["answer"], n["checks"], n["remedy"])
                          for n in res["notes"]], [
            ("Contrast", "in-picture", [], M.REMEDY_PICTURE),
            ("Reading order", "in-order", [], M.REMEDY_IN_ORDER)])
        self.assertEqual(res["notes"][0]["measured"],
                         "2.85:1, fails (needs 4.5:1)")

    def test_an_empty_paragraph_is_left_out_of_the_order(self):
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"), empty=True)
        self.scripted([_notes_reply([(1, "low-contrast"), (2, "unsure")]),
                       _notes_reply(order={"answer": "in-order"})])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        order = res["notes"][2]
        self.assertEqual(order["element"], "5 block(s): #5 H1 at 12% "
                         "across, 7% down; #7 P at 12% across, 17% down; #8 "
                         "P at 52% across, 17% down; #9 P at 12% across, 36% "
                         "down; #10 P at 52% across, 36% down")
        self.assertEqual(order["measured"], "layout: 2 columns, 1 block(s) "
                         "out of place, reads across columns, 1 empty "
                         "block(s) left out")
        self.assertEqual(self.asked[1][1].count("\nid "), 5)

    def test_not_visible_against_a_measurement_is_marked(self):
        path = _notes_pdf(os.path.join(self.tmp, "n.pdf"), across=False,
                          gradient=False)
        self.scripted([_notes_reply([(1, "not-visible")]),
                       _notes_reply(order={"answer": "out-of-order",
                                           "order": [1, 3, 2, 4, 5]})])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        first, second = res["notes"]
        self.assertEqual((first["checks"], first["remedy"]),
                         (["AI disagrees with measurement"], M.REMEDY_CHECK))
        self.assertEqual(second["remedy"],
                         M.REMEDY_REORDER.format(M.ACROBAT_ORDER))


@needs_pdf
class NotesInProcess(_HeadScript, _Quiet):
    def run_one(self, path, mode="auto", **kw):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        cfg = _cfg(mode, out, ep2=ep("claude", name="C", model="c-1"), **kw)
        return M.process_one(M._entry(path, os.path.basename(path)), 1, cfg,
                             ep("gemini", name="G", model="g-1"), out)

    def src(self):
        os.makedirs(os.path.join(self.tmp, "in"), exist_ok=True)
        return _notes_pdf(os.path.join(self.tmp, "in", "n.pdf"))

    @needs_structure
    def test_the_notes_run_and_leave_the_file(self):
        self.scripted([_notes_reply([(1, "low-contrast"), (2, "unsure")]),
                       _notes_reply(order={"answer": "out-of-order",
                                           "order": [1, 2, 4, 3, 5]})])
        src = self.src()
        with open(src, "rb") as fh:
            before = fh.read()
        row = self.run_one(src, ai_notes=True)
        self.assertEqual(len(self.asked), 2)
        self.assertIn("Contrast and reading-order notes (tier 2, notes "
                      "only): 16 run(s) measured — 14 pass, 1 fail, 0 not "
                      "visible, 1 could not be measured; 1 page(s) with a "
                      "reading order in doubt; 2 page(s) sent", row["next"])
        self.assertIn("tier 2 tokens: 200 in, 40 out", row["next"])
        with open(src, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_nothing_is_sent_without_the_job_or_in_evaluate(self):
        self.scripted([])
        self.run_one(self.src())
        self.run_one(self.src(), mode="evaluate", ai_notes=True)
        self.assertEqual(self.asked, [])

    def test_a_failure_costs_the_notes_not_the_row(self):
        real = M.assess_notes

        def boom(*a, **k):
            raise RuntimeError("bad page")
        M.assess_notes = boom
        try:
            row = self.run_one(self.src(), ai_notes=True)
        finally:
            M.assess_notes = real
        self.assertEqual(row["status"], "Processed")
        self.assertIn("The contrast and reading-order notes could not run "
                      "(RuntimeError)", row["next"])


@needs_pdf
@needs_structure
class NotesRun(_HeadScript, _Quiet):
    """The whole run: the Summary's lines, the Page Notes sheet and the
    checklist's section."""

    def test_summary_sheet_and_checklist(self):
        import openpyxl
        src_dir = os.path.join(self.tmp, "in")
        os.makedirs(src_dir)
        src = _notes_pdf(os.path.join(src_dir, "n.pdf"))
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        self.scripted([_notes_reply([(1, "readable"), (2, "low-contrast")]),
                       _notes_reply(order={"answer": "in-order"})])
        written = {}
        real = M.write_report

        def write(path, rows, pairs, rgb, **k):
            written["pairs"], written["kw"] = dict(pairs), k
            return real(path, rows, pairs, rgb, **k)
        M.write_report = write
        try:
            cfg = _cfg("auto", out, ai_notes=True, note_pages=40,
                       ep2=ep("claude", name="C", model="c-1"),
                       entries=[M._entry(src, "n.pdf")], source="test")
            M.process_worker({"branding": {}}, cfg,
                             ep("gemini", name="G", model="g-1"))
        finally:
            M.write_report = real
        pairs = written["pairs"]
        self.assertEqual(pairs["AI tier"], "2 — alt text and titles on G; "
                         "contrast and reading order on C")
        self.assertEqual(pairs["Contrast and reading-order notes"],
                         "1 file(s); tier 2 (C), notes only")
        self.assertEqual(pairs["  contrast measured"],
                         "16 run(s): 14 pass, 1 fail, 0 not visible, 1 "
                         "could not be measured; 1 invisible span(s) not "
                         "measured")
        self.assertEqual(pairs["  reading order"],
                         "2 page(s) with structure read, 1 in doubt")
        self.assertEqual(pairs["  flagged pages"],
                         "2 flagged, 2 sent, 0 over the cap of 40 a file")
        self.assertEqual(pairs["  answers"], "1 contrast low-contrast, 1 "
                         "contrast readable, 1 reading order in-order")
        self.assertEqual(pairs["  checks failed"], "1 AI disagrees with "
                         "measurement, 1 layout check found columns read "
                         "across")
        rows = written["kw"]["notes"]
        self.assertEqual([r[3] for r in rows],
                         ["Contrast", "Contrast", "Reading order"])
        remedy = M.NOTES_HEADERS.index("Remedy")
        self.assertEqual([r[remedy] for r in rows],
                         [M.REMEDY_LOW, M.REMEDY_LOW, M.REMEDY_ORDER_CHECK])
        runs = [n for n in os.listdir(out) if n.startswith("DC_OCR_Output_")]
        run = os.path.join(out, runs[0])
        book = [n for n in os.listdir(run) if n.endswith(".xlsx")][0]
        wb = openpyxl.load_workbook(os.path.join(run, book))
        self.assertEqual([c.value for c in wb["Page Notes"][1]],
                         M.NOTES_HEADERS)
        folder = os.path.join(run, runs[0].replace("DC_OCR_Output_",
                                                   "DC_OCR_Checklists_"))
        page = Path(os.path.join(folder, "001-n.html")).read_text(
            encoding="utf-8")
        self.assertIn("<h2>Contrast and reading order (tier 2)</h2>", page)
        self.assertIn("2.85:1, fails (needs 4.5:1)", page)
        self.assertIn("The page as drawn is kept", page)
        self.assertNotIn("Edit text and images", page)
        self.assertIn("Remedy: " + M.REMEDY_LOW, page)
        self.assertIn("Page 2, reading order: in-order", page)
        levels = _outline(page)[3]
        for a, b in zip(levels, levels[1:]):
            self.assertLessEqual(b, a + 1, levels)


class NoteSettings(unittest.TestCase):
    """validate_start(): the job needs a tier-2 endpoint; its limit is its
    own field. HeadingSettings' setUp and start() are borrowed by
    assignment: a subclass would run its tests again."""
    setUp = HeadingSettings.setUp
    start = HeadingSettings.start

    def test_the_job_needs_a_tier_2_endpoint(self):
        msg, cfg, _ep = self.start(ai_notes=True)
        self.assertIn("Contrast and reading-order notes are a tier-2 job",
                      msg)
        msg, cfg, _ep = self.start(ai_notes=True, endpoint2="C",
                                   note_pages="7")
        self.assertEqual(msg, "")
        self.assertEqual((cfg["ai_notes"], cfg["note_pages"],
                          cfg["head_pages"]), (True, 7, 40))
        msg, cfg, _ep = self.start()
        self.assertEqual((cfg["ai_notes"], cfg["note_pages"]), (False, 40))
        msg, cfg, _ep = self.start(note_pages="0")
        self.assertIn("Notes pages per file", msg)

    def test_the_page_sends_and_keeps_the_job(self):
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="ainotes"', 'id="ainotepages"',
                      "ai_notes:ainotes.checked&&!ainotes.disabled",
                      "note_pages:ainotepages.value.trim()"):
            self.assertIn(token, page)
        for name in ("ainotes", "ainotepages"):
            self.assertIn(name, M.FORM_FIELDS)


NOTE_DRIVE = r"""
const out={};
endpoint.value='G'; endpoint2.value=''; syncAI();
out.noTier2={notes:ainotes.disabled, pages:ainotepages.disabled};
endpoint2.value='C'; ainotes.checked=false; syncAI();
out.unticked={notes:ainotes.disabled, pages:ainotepages.disabled};
ainotes.checked=true; syncAI();
out.ticked={notes:ainotes.disabled, pages:ainotepages.disabled};
console.log(JSON.stringify(out));
"""


class NotePageDriven(unittest.TestCase):
    def test_the_job_follows_the_tier_2_choice(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = M.build_page({"branding": {}}).decode("utf-8")
        at = page.find("function syncAI(")
        depth, i = 0, page.index("{", at)
        for j in range(i, len(page)):
            depth += {"{": 1, "}": -1}.get(page[j], 0)
            if depth == 0:
                break
        done = subprocess.run([node, "-e", TIER_NODE + page[at:j + 1] + "\n"
                               + NOTE_DRIVE], capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0,
                         done.stderr.decode("utf-8", "replace"))
        got = json.loads(done.stdout.decode("utf-8").strip())
        self.assertEqual(got, {"noTier2": {"notes": True, "pages": True},
                               "unticked": {"notes": False, "pages": True},
                               "ticked": {"notes": False, "pages": False}})


# ---------------------------------------------------------------------------
# 1.21.0: the D3 follow-up (decision 24: the page as drawn is authoritative).
# ---------------------------------------------------------------------------
def _drawn_pdf(path, drawers=4, spaces=True, nothing=True, lines=0):
    """One tagged page: a paragraph of real text; optionally a paragraph
    of only spaces and one whose marked content holds nothing; `drawers`
    Spans that each fill a bar (a chart drawn as text); `lines` Spans that
    each stroke a thin line (an underline or a rule: never counted since
    1.21.1); and a table cell outside any table that fills its shading
    (never counted: a cell is not a text element)."""
    P = _pikepdf
    pdf = P.new()
    font = _font(pdf)
    page = pdf.add_blank_page(page_size=(612, 792))
    page.Resources = P.Dictionary(Font=P.Dictionary(F1=font))
    parts, roles = [b"/P <</MCID 0>> BDC BT /F1 12 Tf 72 720 Td "
                    b"(Real words here) Tj ET EMC"], ["P"]
    if spaces:
        parts.append(b"/P <</MCID %d>> BDC BT /F1 12 Tf 72 700 Td (   ) Tj "
                     b"ET EMC" % len(roles))
        roles.append("P")
    if nothing:
        parts.append(b"/P <</MCID %d>> BDC EMC" % len(roles))
        roles.append("P")
    for k in range(drawers):
        parts.append(b"/Span <</MCID %d>> BDC 72 %d 20 8 re f EMC" % (
            len(roles), 600 - 12 * k))
        roles.append("Span")
    for k in range(lines):
        parts.append(b"/Span <</MCID %d>> BDC 72 %d m 300 %d l S EMC" % (
            len(roles), 500 - 10 * k, 500 - 10 * k))
        roles.append("Span")
    parts.append(b"/TD <</MCID %d>> BDC 72 380 200 20 re f EMC"
                 % len(roles))
    roles.append("TD")
    page.Contents = pdf.make_stream(b"\n".join(parts))
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name.Document, P=tree))
    doc.K = P.Array([pdf.make_indirect(P.Dictionary(
        Type=P.Name.StructElem, S=P.Name("/" + r), P=doc, Pg=page.obj, K=i))
        for i, r in enumerate(roles)])
    tree.K = doc
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.save(path)
    return path


@needs_pdf
class AppearanceDetectors(_Quiet):
    """empty-tag and drawing-in-text (1.21.0): tags that do not match the
    page as drawn."""

    def find(self, **kw):
        path = _drawn_pdf(os.path.join(self.tmp, "d.pdf"), **kw)
        with _pikepdf.open(path) as pdf:
            return [(f["detector"], f["page"], f["element"], f["observed"])
                    for f in M.structure_findings(pdf)
                    if f["detector"] in ("empty-tag", "drawing-in-text",
                                         "table-lines",
                                         "tagged-away-from-page")]

    def test_both_found_and_named(self):
        self.assertEqual(self.find(), [
            ("empty-tag", 1, "#2 P", "2 text element(s) show nothing on "
             "the page: #2 P, #3 P"),
            ("drawing-in-text", 1, "#4 Span", "4 text element(s) on the "
             "page draw filled shapes or curves and show no text, in #4 "
             "Span, #5 Span, #6 Span, #7 Span — tag the picture as one "
             "Figure")])

    def test_under_the_threshold_and_with_nothing_empty(self):
        self.assertEqual(self.find(drawers=M.DETECT_DRAWN_TEXT - 1,
                                   spaces=False, nothing=False), [])

    def test_lines_alone_are_not_a_drawing(self):
        # 1.21.1: underlines and rules are lines, never a picture, and do
        # not make up the count with fewer bars than the threshold
        self.assertEqual(self.find(drawers=0, lines=6, spaces=False,
                                   nothing=False), [])
        self.assertEqual(self.find(drawers=M.DETECT_DRAWN_TEXT - 1, lines=3,
                                   spaces=False, nothing=False), [])

    def test_each_has_its_acrobat_steps_and_says_the_page_stays(self):
        for d in ("empty-tag", "drawing-in-text", "table-lines",
                  "tagged-away-from-page"):
            steps = M.ACROBAT_STEPS[M.DETECTOR_STEPS[d]]
            self.assertIn("The page does not change.", steps[0])


# ---------------------------------------------------------------------------
# 1.21.1: drawings counted by what they draw, lines inside tables, elements
# tagged away from their page, and a drawing's blocks left out of the order.
# ---------------------------------------------------------------------------
def _tree_pdf(path, n_pages, spec, rolemap=None, root="Document"):
    """Tagged pages from a spec under a root element (a Document unless
    `root` names another tag): [(role, page or None,
    body or None, [children])]; a body is drawn on its page inside the
    element's own marked content, in tree order. With a ParentTree, as
    MuPDF needs to read the structure."""
    P = _pikepdf
    pdf = P.new()
    font = _font(pdf)
    pages = []
    for _ in range(n_pages):
        pg = pdf.add_blank_page(page_size=(612, 792))
        pg.Resources = P.Dictionary(Font=P.Dictionary(F1=font))
        pages.append(pg)
    streams = [[] for _ in pages]
    owners = [[] for _ in pages]
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name("/" + root), P=tree))

    def make(node, parent):
        role, page, body, kids = node
        el = pdf.make_indirect(P.Dictionary(
            Type=P.Name.StructElem, S=P.Name("/" + role), P=parent))
        k = []
        if body is not None:
            mcid = len(owners[page])
            streams[page].append(b"/%s <</MCID %d>> BDC %s EMC" % (
                role.encode(), mcid, body))
            owners[page].append(el)
            el.Pg = pages[page].obj
            k.append(mcid)
        for kid in kids:
            k.append(make(kid, el))
        el.K = k[0] if len(k) == 1 else P.Array(k)
        return el
    doc.K = P.Array([make(n, doc) for n in spec])
    for i, pg in enumerate(pages):
        pg.Contents = pdf.make_stream(b"\n".join(streams[i]) or b" ")
        pg.StructParents = i
    tree.K = doc
    tree.ParentTree = pdf.make_indirect(P.Dictionary(Nums=P.Array(
        [x for i in range(len(pages)) for x in (i, P.Array(owners[i]))])))
    if rolemap:
        tree.RoleMap = P.Dictionary({"/" + a: P.Name("/" + b)
                                     for a, b in rolemap.items()})
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.Root.Lang = P.String("en-US")
    pdf.save(path)
    return path


def _words(y, x=72):
    return b"BT /F1 12 Tf %d %d Td (Some words) Tj ET" % (x, y)


def _bar(x, h, y=500):
    return b"%d %d 20 %d re f" % (x, y, h)


def _rule(y):
    return b"72 %d m 300 %d l S 72 %d m 72 %d l S" % (y, y, y, y + 20)


def _chart_spec(tag="Chart"):
    return [("P", 0, _words(720), []),
            (tag, None, None,
             [("Span", 0, _bar(100 + 30 * k, 20 + 10 * k), [])
              for k in range(4)] + [("P", 0, _words(470, 100), [])]),
            ("P", 0, _words(300), [])]


@needs_pdf
class DrawnShapes(_Quiet):
    """_mcid_regions counts each subpath as an area or a line (1.21.1)."""

    def test_each_subpath_is_an_area_or_a_line(self):
        P = _pikepdf
        pdf = P.new()
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Contents = pdf.make_stream(
            b"/P <</MCID 0>> BDC 72 700 m 300 700 l S EMC "
            b"/P <</MCID 1>> BDC 72 600 20 40 re f EMC "
            b"/P <</MCID 2>> BDC 72 500 200 1 re f EMC "
            b"/P <</MCID 3>> BDC 72 400 200 1 re 72 300 30 30 re f EMC "
            b"/P <</MCID 4>> BDC 72 200 m 100 260 150 140 200 200 c S EMC "
            b"/P <</MCID 5>> BDC 72 100 m 300 140 l S EMC "
            b"/P <</MCID 6>> BDC q 2 0 0 2 0 0 cm 10 10 2 2 re f Q EMC "
            b"/P <</MCID 7>> BDC 400 400 m 400 400 l S EMC "
            b"/P <</MCID 8>> BDC /Sh0 sh EMC")
        got = M._mcid_regions(page, set(range(9)))
        self.assertEqual([(got[m]["areas"], got[m]["lines"])
                          for m in range(9)],
                         [(0, 1), (1, 0), (0, 1), (1, 1), (1, 0), (1, 0),
                          (1, 0), (0, 1), (1, 0)])


@needs_pdf
class TableLinesAndDrawings(_Quiet):
    """table-lines, and drawing-in-text named by the element a drawing
    belongs to (1.21.1)."""

    def find(self, spec, rolemap=None, n_pages=1, root="Document"):
        path = _tree_pdf(os.path.join(self.tmp, "t.pdf"), n_pages, spec,
                         rolemap, root)
        with _pikepdf.open(path) as pdf:
            return [(f["detector"], f["page"], f["element"], f["observed"])
                    for f in M.structure_findings(pdf)
                    if f["detector"] in ("drawing-in-text", "table-lines",
                                         "tagged-away-from-page")]

    def table(self, shading=0):
        rows = [("TR", None, None, [
            ("TD", None, None, [("P", 0, _words(700 - 40 * r, 80), [])]),
            ("Span", 0, _rule(690 - 40 * r), [])]) for r in range(2)]
        if shading:
            rows.append(("TR", None, None, [
                ("Span", 0, _bar(100 + 30 * k, 10, 400), [])
                for k in range(shading)]))
        return [("Table", None, None, rows)]

    def test_a_table_s_lines_inside_its_tags(self):
        self.assertEqual(self.find(self.table()), [
            ("table-lines", 1, "#1 Table", "2 element(s) inside the table "
             "draw its lines or shading and show no text: #5 Span, #9 Span "
             "— mark them as artifacts; the table stays as drawn")])

    def test_shading_inside_a_table_is_never_a_drawing(self):
        got = self.find(self.table(shading=M.DETECT_DRAWN_TEXT))
        self.assertEqual([(d, e) for d, _p, e, _o in got],
                         [("table-lines", "#1 Table")])
        self.assertIn("6 element(s) inside the table", got[0][3])

    def test_a_drawing_is_named_by_the_element_it_belongs_to(self):
        self.assertEqual(self.find(_chart_spec(), {"Chart": "Sect"}), [
            ("drawing-in-text", 1, "#2 Chart (Sect)", "4 text element(s) "
             "on the page draw filled shapes or curves and show no text, "
             "in #2 Chart (Sect) — tag the picture as one Figure")])

    def test_a_paragraph_a_shape_is_anchored_in_is_not_the_drawing(self):
        spec = [("P", 0, _words(720), []),
                ("P", 0, _words(470, 100), [
                    ("Span", 0, _bar(100 + 30 * k, 20 + 10 * k), [])
                    for k in range(4)])]
        got = self.find(spec)
        self.assertEqual([(d, e) for d, _p, e, _o in got],
                         [("drawing-in-text", "#3 Span")])

    def test_the_root_is_never_the_container(self):
        # a root with a file's own tag that the role map sends to a
        # grouping role (Office's Workbook) would otherwise be climbed
        got = self.find(_chart_spec(), {"Chart": "Sect",
                                        "Workbook": "Document"},
                        root="Workbook")
        self.assertEqual([(d, e) for d, _p, e, _o in got],
                         [("drawing-in-text", "#2 Chart (Sect)")])

    def test_shaded_paragraphs_are_not_a_drawing(self):
        spec = [("P", 0, _bar(72, 20, 700 - 40 * k) + b" " +
                 _words(705 - 40 * k), []) for k in range(5)]
        self.assertEqual(self.find(spec), [])

    def test_a_drawing_is_not_an_empty_tag(self):
        spec = [("P", 0, _bar(100 + 30 * k, 40), []) for k in range(4)]
        path = _tree_pdf(os.path.join(self.tmp, "e.pdf"), 1, spec)
        with _pikepdf.open(path) as pdf:
            got = [f["detector"] for f in M.structure_findings(pdf)
                   if f["detector"] in ("empty-tag", "drawing-in-text")]
        self.assertEqual(got, ["drawing-in-text"])

    def test_a_standard_grouping_element_is_not_climbed(self):
        got = self.find(_chart_spec("Sect"))
        self.assertEqual([(d, e) for d, _p, e, _o in got],
                         [("drawing-in-text", "#3 Span")])
        self.assertIn("in #3 Span, #4 Span, #5 Span, #6 Span — ", got[0][3])


@needs_pdf
class TaggedAwayFromPage(_Quiet):
    """tagged-away-from-page (1.21.1): elements tagged among content two or
    more pages from where they are drawn; a float one page early is not."""

    def find(self, spec, rolemap=None):
        path = _tree_pdf(os.path.join(self.tmp, "a.pdf"), 4, spec, rolemap)
        with _pikepdf.open(path) as pdf:
            return [(f["page"], f["element"], f["observed"])
                    for f in M.structure_findings(pdf)
                    if f["detector"] == "tagged-away-from-page"]

    def spec(self, drawn_on, figure=None):
        figure = figure or ("Figure", drawn_on, _bar(100, 40), [])
        return [("P", 0, _words(700), []), figure,
                ("P", 1, _words(700), []), ("P", 2, _words(700), []),
                ("P", 3, _words(700), [])]

    def test_a_figure_three_pages_away(self):
        self.assertEqual(self.find(self.spec(3)), [
            (4, "#2 Figure", "1 element(s) drawn on page(s) 4 are tagged "
             "after page 1's content and before page 2's: #2 Figure — a "
             "reader meets them there")])

    def test_a_float_one_page_early_is_not_away(self):
        self.assertEqual(self.find(self.spec(2)), [])

    def test_a_figure_away_inside_a_section(self):
        # one level down: the children of a section kept in its place are
        # searched too, and an only child is looked into
        inner = [("P", 0, _words(600), []), ("Figure", 3, _bar(100, 40), []),
                 ("P", 1, _words(700), []), ("P", 2, _words(700), [])]
        got = self.find([("P", 0, _words(700), []),
                         ("Sect", None, None, inner),
                         ("P", 3, _words(700), [])])
        self.assertEqual([(p, e) for p, e, _o in got], [(4, "#4 Figure")])
        got = self.find([("Sect", None, None, self.spec(3))])
        self.assertEqual([(p, e) for p, e, _o in got], [(4, "#3 Figure")])

    def test_a_chart_of_many_pieces_weighs_as_one(self):
        # a chart drawn in more pieces than the body has paragraphs is
        # still the one out of place
        chart = ("Chart", None, None, [("Span", 3, _bar(100 + 25 * k, 40), [])
                                       for k in range(6)])
        got = self.find(self.spec(3, chart), {"Chart": "Sect"})
        self.assertEqual([(p, e) for p, e, _o in got],
                         [(4, "#2 Chart (Sect)")])

    def test_a_drawing_is_named_by_its_highest_element(self):
        chart = ("Chart", None, None, [("Span", 3, _bar(100, 40), []),
                                       ("Span", 3, _bar(130, 50), [])])
        got = self.find(self.spec(3, chart), {"Chart": "Sect"})
        self.assertEqual([(p, e) for p, e, _o in got],
                         [(4, "#2 Chart (Sect)")])
        self.assertIn("1 element(s) drawn on page(s) 4", got[0][2])


@needs_pdf
@needs_structure
class NotesDrawing(_HeadScript, _Quiet):
    """A drawing's blocks are left out of the reading-order check, and the
    page's note recommends one Figure (1.21.1, decision 25)."""

    def test_a_drawing_is_left_out_and_noted(self):
        path = _tree_pdf(os.path.join(self.tmp, "c.pdf"), 1, _chart_spec(),
                         {"Chart": "Sect"})
        self.scripted([])
        res = M.assess_notes(path, self.ctx(), 40, lambda m: None)
        self.assertEqual((res["flagged"], res["requests"],
                          res["order_pages"]), (0, 0, 1))
        self.assertEqual([(n["kind"], n["element"], n["measured"],
                           n["answer"], n["remedy"]) for n in res["notes"]],
                         [("Reading order", "drawing: #2 Chart (Sect)",
                           "layout: 1 block(s) of a drawing made of text "
                           "left out (#2 Chart (Sect))",
                           "not asked (a drawing made of text)",
                           M.REMEDY_DRAWING.format("#2 Chart (Sect)"))])
        manual, review = [], []
        M.note_steps(res, manual, review)
        self.assertIn("1 page(s) hold a drawing made of text: its blocks "
                      "were left out of the reading-order check; tag each "
                      "as one Figure with alt text — see the Page Notes "
                      "sheet", review)
        self.assertEqual(len(M.note_items({"notes": res})), 1)
        pairs = dict(M.note_summary([{"notes": res}], {
            "ai_notes": True, "mode": "process", "ep2": {"name": "C"}}))
        self.assertEqual(pairs["  reading order"], "1 page(s) with structure "
                         "read, 0 in doubt, 1 holding a drawing made of text")


@needs_pdf
class TaggerSpaces(_Quiet):
    """The heuristic tagger (1.21.0): a text object that shows only spaces
    is an Artifact, not an empty P; real text is still a P."""

    def test_spaces_become_an_artifact(self):
        P = _pikepdf
        path = os.path.join(self.tmp, "s.pdf")
        pdf = P.new()
        page = pdf.add_blank_page(page_size=(612, 792))
        # F2 is a Type0 font: its bytes cannot be read as characters here,
        # so its text object stays a P whatever its bytes are.
        page.Resources = P.Dictionary(Font=P.Dictionary(
            F1=_font(pdf), F2=pdf.make_indirect(P.Dictionary(
                Type=P.Name.Font, Subtype=P.Name.Type0,
                BaseFont=P.Name("/Arial")))))
        page.Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 720 Td (Real words) Tj ET "
            b"BT /F1 12 Tf 72 700 Td (   ) Tj ET "
            b"BT /F1 12 Tf 72 680 Td [(  ) -200 ( )] TJ ET "
            b"BT /F2 12 Tf 72 670 Td (  ) Tj ET "
            b"BT /F1 12 Tf 72 660 Td (More) Tj ET")
        pdf.save(path)
        res = M.tag_pdf(path, "en-US", "T")
        self.assertEqual((res["tagged"], res["p"], res["spaces"]),
                         (True, 3, 2))
        with _pikepdf.open(path) as pdf:
            roles = [el["role"] for el in M._tree_elements(pdf)]
            body = pdf.pages[0].Contents.read_bytes()
        self.assertEqual(roles.count("/P"), 3)
        self.assertEqual(body.count(b"/Artifact"), 2)

    def test_the_row_says_so(self):
        P = _pikepdf
        os.makedirs(os.path.join(self.tmp, "in"))
        path = os.path.join(self.tmp, "in", "s.pdf")
        pdf = P.new()
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(Font=P.Dictionary(F1=_font(pdf)))
        page.Contents = pdf.make_stream(
            b"BT /F1 12 Tf 72 720 Td (Real words) Tj ET "
            b"BT /F1 12 Tf 72 700 Td (   ) Tj ET")
        pdf.save(path)
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        row = M.process_one(M._entry(path, "s.pdf"), 1, _cfg("auto", out),
                            None, out)
        self.assertIn(M.SPACES_STEP.format(1), row["next"])
        with _pikepdf.open(row["output"]) as pdf:
            self.assertNotIn("empty-tag", [f["detector"] for f in
                                           M.structure_findings(pdf)])


class AppearanceRemedies(unittest.TestCase):
    """Every note's remedy keeps the page as drawn (decision 24)."""

    def test_contrast(self):
        cases = {
            ("not visible", ""): M.REMEDY_HIDDEN,
            ("cannot measure", "in-picture"): M.REMEDY_PICTURE,
            ("fails", "in-picture"): M.REMEDY_PICTURE,
            ("cannot measure", "not-visible"): M.REMEDY_HIDDEN,
            ("fails", "not-visible"): M.REMEDY_CHECK,
            ("fails", "readable"): M.REMEDY_LOW,
            ("fails", ""): M.REMEDY_LOW,
            ("cannot measure", "low-contrast"): M.REMEDY_LOW,
            ("cannot measure", "readable"): M.REMEDY_READABLE,
            ("cannot measure", "unsure"): M.REMEDY_CHECK,
            ("cannot measure", ""): M.REMEDY_CHECK}
        for (verdict, answer), want in cases.items():
            self.assertEqual(M.contrast_remedy(verdict, answer), want,
                             (verdict, answer))

    def test_order(self):
        self.assertEqual(M.order_remedy("in-order", []), M.REMEDY_IN_ORDER)
        self.assertEqual(M.order_remedy("in-order", ["x"]),
                         M.REMEDY_ORDER_CHECK)
        self.assertIn(M.ACROBAT_ORDER, M.order_remedy("out-of-order", []))
        self.assertEqual(M.order_remedy("unsure", []), M.REMEDY_ORDER_CHECK)

    def test_nothing_asks_for_a_change_of_appearance(self):
        words = " ".join([M.REMEDY_LOW, M.REMEDY_PICTURE, M.REMEDY_HIDDEN,
                          M.REMEDY_READABLE, M.REMEDY_CHECK,
                          M.REMEDY_IN_ORDER, M.REMEDY_REORDER,
                          M.REMEDY_ORDER_CHECK, dict(M.WCAG_REVIEW)[
                              "Color contrast (WCAG 1.4.3 and 1.4.11)"]])
        for bad in ("Edit text", "change the colo", "darker", "larger",
                    "recolor the", "move the"):
            self.assertNotIn(bad, words)
        self.assertIn("the page stays as it is", dict(M.WCAG_REVIEW)[
            "Color contrast (WCAG 1.4.3 and 1.4.11)"])

    def test_the_prompt_makes_the_page_the_authority(self):
        text = M._note_request_text(
            [{"id": 1, "rgb": (0, 0, 0), "size": 10, "bold": False,
              "where": "1% across, 1% down", "text": "x"}],
            [{"id": 1, "raw": "P", "where": "1% across, 1% down",
              "words": "y"}])
        self.assertIn("The page as drawn is the authority", text)
        self.assertIn("where the page places it", text)
        self.assertNotIn("captions with their figures", text)
        for a in M.CONTRAST_ANSWERS:
            self.assertIn(a, text)


@needs_pdf
class NotVisibleText(_Quiet):
    def test_text_the_colour_of_its_page(self):
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 100), "Chapter One", fontsize=12)
        page.insert_text((150, 100), "..........", fontsize=12,
                         color=(1, 1, 1))
        page.insert_text((230, 100), "7", fontsize=12)
        try:
            runs, _ = M.measure_page_contrast(page)
        finally:
            doc.close()
        self.assertEqual([(r["verdict"], r["ratio"], r["why"])
                          for r in runs], [
            ("passes", 21.0, ""),
            ("not visible", 1.0, "the same colour as what is behind it"),
            ("passes", 21.0, "")])

    def test_not_visible_is_noted_and_never_sent(self):
        import fitz
        path = os.path.join(self.tmp, "nv.pdf")
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((150, 100), "..........", fontsize=12,
                         color=(1, 1, 1))
        for i in range(30):             # a gradient, as thin grey bands
            page.draw_rect(fitz.Rect(72 + 10 * i, 300, 82 + 10 * i, 340),
                           color=None, fill=(0.3 + i / 50.0,) * 3)
        page.insert_text((80, 325), "Text over a gradient", fontsize=12)
        doc.save(path)
        doc.close()
        script = _HeadScript()
        script.addCleanup = self.addCleanup
        script.scripted([_notes_reply([(2, "readable")])])
        res = M.assess_notes(path, script.ctx(), 40, lambda m: None,
                             tagged=False)
        self.assertEqual(len(script.asked), 1)
        self.assertNotIn("id 1 |", script.asked[0][1])
        self.assertIn("id 2 |", script.asked[0][1])
        self.assertEqual([(n["answer"], n["remedy"]) for n in res["notes"]],
                         [("not asked (not visible)", M.REMEDY_HIDDEN),
                          ("readable", M.REMEDY_READABLE)])
        self.assertTrue(res["notes"][0]["measured"].startswith(
            "not visible: the same colour as what is behind it"))

    def test_white_on_navy_is_still_measured(self):
        import fitz
        doc = fitz.open()
        page = doc.new_page()
        page.draw_rect(fitz.Rect(60, 70, 400, 120), color=None,
                       fill=(0, 0.2, 0.4))
        page.insert_text((72, 100), "White on navy", fontsize=12,
                         color=(1, 1, 1))
        try:
            runs, _ = M.measure_page_contrast(page)
        finally:
            doc.close()
        self.assertEqual([r["verdict"] for r in runs], ["passes"])


# ---------------------------------------------------------------------------
# 1.22.0: part E1, the page model (decisions 26-28, 31-34).
# ---------------------------------------------------------------------------
def _pm_pdf(path):
    """Three tagged pages with a ParentTree, each with a footer paragraph
    in the bottom margin that repeats ("Page N"). Page 1: two plain
    paragraphs (a plain page). Page 2: a whole line in a bold font at body
    size, a line led by bold words, a plain paragraph. Page 3: a plain
    paragraph and an image drawn as an artifact (no tag on the page)."""
    P = _pikepdf
    pdf = P.new()
    reg = pdf.make_indirect(P.Dictionary(
        Type=P.Name.Font, Subtype=P.Name.Type1, BaseFont=P.Name.Helvetica,
        Encoding=P.Name.WinAnsiEncoding))
    bold = pdf.make_indirect(P.Dictionary(
        Type=P.Name.Font, Subtype=P.Name.Type1,
        BaseFont=P.Name("/Helvetica-Bold"), Encoding=P.Name.WinAnsiEncoding))
    img = pdf.make_stream(bytes([200, 30, 30] * 4))
    img.Type, img.Subtype = P.Name.XObject, P.Name.Image
    img.Width, img.Height, img.BitsPerComponent = 2, 2, 8
    img.ColorSpace = P.Name.DeviceRGB
    tree = pdf.make_indirect(P.Dictionary(Type=P.Name.StructTreeRoot))
    doc = pdf.make_indirect(P.Dictionary(Type=P.Name.StructElem,
                                         S=P.Name.Document, P=tree))
    kids, nums = [], []

    def text(x, y, body, font=b"F1"):
        return b"BT /%s 12 Tf %d %d Td (%s) Tj ET" % (font, x, y, body)

    def page_of(blocks, number, extra=b""):
        page = pdf.add_blank_page(page_size=(612, 792))
        page.Resources = P.Dictionary(
            Font=P.Dictionary(F1=reg, F2=bold),
            XObject=P.Dictionary(Im0=img))
        page.StructParents = number
        parts, made = [], []
        for mcid, (role, body) in enumerate(blocks):
            parts.append(b"/%s <</MCID %d>> BDC %s EMC" % (
                role.encode(), mcid, body))
            el = pdf.make_indirect(P.Dictionary(
                Type=P.Name.StructElem, S=P.Name("/" + role), P=doc,
                Pg=page.obj, K=mcid))
            kids.append(el)
            made.append(el)
        if extra:
            parts.append(extra)
        page.Contents = pdf.make_stream(b"\n".join(parts))
        nums.extend([number, P.Array(made)])

    def foot(n):
        return ("P", text(290, 30, b"Page %d" % n))
    page_of([("P", text(72, 700, b"Plain body text on the first page")),
             ("P", text(72, 660, b"More plain body text follows here")),
             foot(1)], 0)
    page_of([("P", text(72, 700, b"A Line Set In Bold", b"F2")),
             ("P", b"BT /F2 12 Tf 72 660 Td (Term:) Tj /F1 12 Tf "
                   b"( and its description in plain type) Tj ET"),
             ("P", text(72, 620, b"A plain paragraph after the pair")),
             foot(2)], 1)
    page_of([("P", text(72, 700, b"Plain text above a picture")),
             foot(3)], 2,
            extra=b"/Artifact BMC q 200 0 0 100 72 400 cm /Im0 Do Q EMC")
    doc.K = P.Array(kids)
    tree.K = doc
    tree.ParentTree = pdf.make_indirect(P.Dictionary(Nums=P.Array(nums)))
    pdf.Root.StructTreeRoot = tree
    pdf.Root.MarkInfo = P.Dictionary(Marked=True)
    pdf.Root.Lang = P.String("en-US")
    pdf.docinfo["/Title"] = "Page model fixture"
    pdf.save(path)
    return path


def _pm_reply(roles, order=None, relations=(), continues=None, tables=(),
              contrast=None):
    data = {"roles": [{"id": i, "role": r, "of": of, "reason": "because"}
                      for i, r, of in roles],
            "order": dict(order or {"answer": "in-order", "order": []},
                          reason="because"),
            "relations": [{"type": t, "id": a, "to": b}
                          for t, a, b in relations],
            "continues": continues,
            "tables": [{"id": i, "kind": k, "header_rows": n}
                       for i, k, n in tables]}
    if contrast is not None:
        data["contrast"] = [{"id": i, "answer": a, "reason": "because"}
                            for i, a in contrast]
    return json.dumps(data)


class PMPagesField(unittest.TestCase):
    def test_the_limit_is_parsed_with_zero_for_none(self):
        self.assertEqual(M.parse_pm_pages(None), (0, ""))
        self.assertEqual(M.parse_pm_pages("0"), (0, ""))
        self.assertEqual(M.parse_pm_pages("40"), (40, ""))
        self.assertEqual(M.parse_pm_pages("5000"), (5000, ""))
        for bad in ("", "-1", "5001", "x"):
            cap, err = M.parse_pm_pages(bad)
            self.assertIsNone(cap, bad)
            self.assertIn("Page-model pages per file", err)


def _span(size=12.0, flags=0, font="Helvetica", bbox=(10, 100, 60, 112)):
    return {"size": size, "flags": flags, "font": font, "bbox": list(bbox),
            "text": "x"}


class _Rect(object):
    def __init__(self, w=612.0, h=792.0):
        self.x0, self.y0, self.width, self.height = 0.0, 0.0, w, h


def _pmu(std="P", kind="", ratio=1.0, **kw):
    u = {"std": std, "raw": std, "style": {"kind": kind, "marks": [],
                                           "ratio": ratio}}
    u.update(kw)
    return u


class PMPure(unittest.TestCase):
    """The page model's pure parts: body size, running text, style, code's
    role, the triggers and the reply's checks."""

    def test_body_size_is_where_most_characters_are(self):
        self.assertEqual(M.body_size([(12.0, 100), (10.0, 30),
                                      (12.0, 5)]), 12.0)
        self.assertEqual(M.body_size([(11.0, 40), (12.0, 39)]), 11.0)
        self.assertEqual(M.body_size([]), 0.0)

    def test_running_text_is_keyed_by_margin_and_words(self):
        r = _Rect()
        self.assertEqual(M.running_key("Page 12", [290, 760, 330, 772], r),
                         ("foot", "page #"))
        self.assertEqual(M.running_key("Page iv", [290, 760, 330, 772], r),
                         ("foot", "page #"))
        self.assertEqual(M.running_key("Chapter 3", [72, 20, 200, 32], r),
                         ("top", "chapter #"))
        self.assertIsNone(M.running_key("Body", [72, 300, 200, 312], r))
        self.assertIsNone(M.running_key("", [72, 760, 200, 772], r))

    def test_style_at_body_size_or_smaller(self):
        bold = _span(flags=16)
        self.assertEqual(M.unit_style([[bold]], 12.0, []),
                         {"kind": "whole", "marks": ["bold"], "ratio": 1.0})
        small = M.unit_style([[_span(size=10.0, font="Times-Bold")]], 12.0,
                             [])
        self.assertEqual((small["kind"], small["marks"]), ("whole",
                                                          ["bold"]))
        big = M.unit_style([[_span(size=16.0, flags=16)]], 12.0, [])
        self.assertEqual(big["kind"], "")
        self.assertAlmostEqual(big["ratio"], 16 / 12.0)
        self.assertEqual(M.unit_style([[bold, _span()]], 12.0, [])["kind"],
                         "lead")
        self.assertEqual(M.unit_style([[_span(), _span(font="Times-Italic")]],
                                      12.0, [])["kind"], "inline")
        self.assertEqual(M.unit_style([[_span()]], 12.0, [])["kind"], "")
        under = M.unit_style([[_span()]], 12.0, [(10, 113, 60, 113.5)])
        self.assertEqual((under["kind"], under["marks"]),
                         ("whole", ["underlined"]))
        away = M.unit_style([[_span()]], 12.0, [(10, 140, 60, 140.5)])
        self.assertEqual(away["kind"], "")

    def test_code_is_sure_only_where_the_rules_say(self):
        cases = [
            (_pmu(), ("paragraph", True)),
            (_pmu(ratio=1.05), ("paragraph", True)),
            (_pmu(ratio=1.2), ("unsure", False)),
            (_pmu(kind="whole"), ("unsure", False)),
            (_pmu(kind="lead"), ("unsure", False)),
            (_pmu(kind="inline"), ("paragraph", True)),
            (_pmu("H1", ratio=1.3), ("heading", True)),
            (_pmu("H2", kind="whole"), ("heading", True)),
            (_pmu("H1"), ("heading", False)),
            (_pmu("Title"), ("title", True)),
            (_pmu("TOCI"), ("toc-entry", True)),
            (_pmu("LI"), ("list-item", True)),
            (_pmu("LI", kind="whole"), ("unsure", False)),
            (_pmu("Table"), ("table", False)),
            (_pmu("Figure"), ("figure", False)),
            (_pmu("Formula"), ("formula", False)),
            (_pmu("Image", image=True), ("figure", False)),
            (_pmu("Figure", drawing="#9 Chart (Sect)"), ("figure", False)),
            (_pmu(running=4), ("artifact-running", True)),
            (_pmu(unjoined=True, running=4), ("unsure", False)),
            (_pmu("Note"), ("unsure", False))]
        for u, want in cases:
            role, sure, why = M.code_role(u, 12.0)
            self.assertEqual((role, sure), want, u)
            self.assertTrue(why)

    def test_the_triggers(self):
        def page(**kw):
            p = {"images": 0, "areas": 0, "curves": 0, "units": [],
                 "check": None, "runs": [], "detectors": [], "away": 0,
                 "words": True, "empty": 0, "outside": 0, "inside": 100}
            p.update(kw)
            return p
        sure = dict(_pmu(), sure=True)
        self.assertEqual(M.page_triggers(page(units=[sure])), [])
        self.assertEqual(M.page_triggers(page()), ["untagged-text"])
        self.assertEqual(M.page_triggers(page(units=[sure], empty=1)), [])
        self.assertEqual(M.page_triggers(page(units=[sure], outside=50)),
                         ["outside"])
        self.assertEqual(M.page_triggers(page(units=[sure], outside=19,
                                              inside=10)), [])
        self.assertEqual(M.page_triggers(page(units=[dict(
            sure, located="by its first line")])), ["located"])
        big = dict(_pmu("H1", ratio=1.5), sure=True)
        self.assertEqual(M.page_triggers(page(units=[sure, big])),
                         ["larger"])
        run = dict(_pmu(kind="whole", ratio=1.5), sure=True, running=3)
        self.assertEqual(M.page_triggers(page(units=[sure, run])), [])
        got = M.page_triggers(page(
            images=1, units=[dict(_pmu("Table"), sure=False)],
            check={"columns": 2, "out_of_place": 1},
            runs=[{"verdict": "cannot measure"}], detectors=["split-table"],
            away=2))
        self.assertEqual(got, ["drawn", "table-figure", "columns", "order",
                               "contrast", "detector", "away", "unplaced"])
        self.assertEqual([k for k, _w in M.PM_TRIGGERS],
                         ["drawn", "table-figure", "columns", "order",
                          "styled-line", "styled-lead", "larger",
                          "contrast", "detector", "away", "untagged-text",
                          "outside", "located", "unplaced"])

    def test_the_order_check_leaves_out_images_and_running_text(self):
        units = [{"std": "P", "path": (0, 0), "raw": "P", "words": "a",
                  "bbox": [72, 100, 300, 112]},
                 {"std": "P", "path": (0, 1), "raw": "P", "words": "b",
                  "bbox": [400, 760, 420, 772], "running": 3},
                 {"std": "Image", "path": (10 ** 9, 1), "raw": "image",
                  "words": "", "bbox": [72, 300, 300, 400], "image": True},
                 {"std": "P", "path": (0, 2), "raw": "P", "words": "c",
                  "bbox": [72, 140, 300, 152]}]
        chk = M.pm_order_check(units)
        self.assertEqual((chk["units"], chk["columns"], chk["layout"]),
                         (2, 1, [0, 3]))
        self.assertIsNone(M.pm_order_check(units[1:3]))

    def test_inside_outside_stream_facts_and_paragraph_elements(self):
        pj = {"blocks": [
            {"std": "P", "index": 0, "blocks": [
                {"lines": [{"spans": [{"text": "abc "}]}]}]},
            {"lines": [{"spans": [{"text": "12"}, {"text": "  "}]}]}]}
        self.assertEqual(M._pm_inside_outside(pj), (3, 2))
        runs = {0: {"size": 12.0, "bold": True, "shows": True},
                1: {"size": 10.0, "bold": False, "shows": False}}
        self.assertEqual(M.stream_facts(runs, [0, 1]),
                         {"size": 12.0, "bold": True, "shows": True})
        self.assertEqual(M.stream_facts(runs, [1]),
                         {"size": 10.0, "bold": False, "shows": False})
        self.assertIsNone(M.stream_facts(runs, [5]))
        els = [{"n": 1, "role": "/Document", "parent": None},
               {"n": 2, "role": "/P", "parent": 1},
               {"n": 3, "role": "/Span", "parent": 2},
               {"n": 4, "role": "/L", "parent": 1},
               {"n": 5, "role": "/LI", "parent": 4},
               {"n": 6, "role": "/P", "parent": 5}]
        self.assertEqual([(e["n"], std) for e, std in
                          M.paragraph_elements(els)], [(2, "P"), (5, "LI")])
        self.assertEqual(M._overlap_share([0, 0, 10, 10], [5, 0, 20, 10]),
                         0.5)
        self.assertEqual(M._overlap_share([0, 0, 10, 10], [20, 0, 30, 10]),
                         0.0)


class PMReply(unittest.TestCase):
    """read_pm_reply(): closed sets, refused and counted per field."""
    units = [{"id": 1, "std": "P"}, {"id": 2, "std": "Table"},
             {"id": 3, "std": "Figure"}]

    def read(self, data, runs=()):
        res = {"refused": {}}
        got = M.read_pm_reply(data if isinstance(data, str)
                              else json.dumps(data), self.units,
                              list(runs), res)
        return got, res["refused"]

    def test_not_json(self):
        got, refused = self.read("no")
        self.assertEqual(refused, {"not JSON": 1})
        self.assertEqual(got["roles"], {})

    def test_roles(self):
        got, refused = self.read({"roles": [
            {"id": 1, "role": "Paragraph"}, {"id": 1, "role": "heading"},
            {"id": 9, "role": "heading"}, {"id": 2, "role": "banner"},
            {"id": "x", "role": "table"}, {"id": 3, "role": "figure"}],
            "order": {"answer": "in-order"}})
        self.assertEqual({k: v["role"] for k, v in got["roles"].items()},
                         {1: "paragraph", 3: "figure"})
        self.assertEqual(refused, {"roles": 4})

    def test_part_of_names_a_whole(self):
        got, refused = self.read({"roles": [
            {"id": 1, "role": "part-of", "of": 3},
            {"id": 3, "role": "figure"}], "order": {"answer": "unsure"}})
        self.assertEqual(got["roles"][1]["of"], 3)
        self.assertEqual(refused, {})
        for of, whole in ((2, "paragraph"), (1, "figure"), (9, "figure"),
                          (None, "figure")):
            got, refused = self.read({"roles": [
                {"id": 1, "role": "part-of", "of": of},
                {"id": 2, "role": whole}], "order": {"answer": "unsure"}})
            self.assertNotIn(1, got["roles"], of)
            self.assertEqual(refused, {"roles": 1}, of)

    def test_order(self):
        got, refused = self.read({"roles": [], "order": {
            "answer": "out-of-order", "order": [3, 1, 2]}})
        self.assertEqual((got["order"]["order"], refused), ([3, 1, 2], {}))
        for bad in ({"answer": "out-of-order", "order": [1, 2]},
                    {"answer": "out-of-order", "order": [1, 2, 2]},
                    {"answer": "sideways"}, None):
            got, refused = self.read({"roles": [], "order": bad})
            self.assertIsNone(got["order"], bad)
            self.assertEqual(refused, {"order": 1}, bad)

    def test_relations_continues_tables_and_contrast(self):
        got, refused = self.read({
            "roles": [{"id": 1, "role": "table"}],
            "order": {"answer": "in-order"},
            "relations": [{"type": "caption-of", "id": 1, "to": 3},
                          {"type": "caption-of", "id": 1, "to": 1},
                          {"type": "next-to", "id": 1, "to": 2},
                          {"type": "label-of", "id": 1, "to": 9}],
            "continues": True,
            "tables": [{"id": 2, "kind": "data", "header_rows": 1},
                       {"id": 1, "kind": "layout", "header_rows": 0},
                       {"id": 3, "kind": "data", "header_rows": 1},
                       {"id": 2, "kind": "data", "header_rows": 1},
                       {"id": 1, "kind": "grid", "header_rows": 0}],
            "contrast": [{"id": 1, "answer": "readable"},
                         {"id": 2, "answer": "readable"},
                         {"id": 1, "answer": "dim"}]}, runs=[{"id": 1}])
        self.assertEqual(got["relations"], [("caption-of", 1, 3)])
        self.assertIs(got["continues"], True)
        self.assertEqual(sorted(got["tables"]), [1, 2])
        self.assertEqual(got["contrast"][1]["answer"], "readable")
        self.assertEqual(refused, {"relations": 3, "tables": 3,
                                   "contrast": 2})
        got, refused = self.read({"roles": [], "order": {"answer": "unsure"},
                                  "continues": "yes"}, runs=[{"id": 1}])
        self.assertEqual(refused, {"continues": 1, "contrast": 1})


@needs_pdf
@needs_structure
class PageModelAssessed(_HeadScript, _Quiet):
    """assess_page_model() on three pages with the tier-2 endpoint
    scripted: code's model, the pages sent, the request, the checks."""

    def path(self):
        return _pm_pdf(os.path.join(self.tmp, "m.pdf"))

    def good(self):
        return [_pm_reply([(1, "heading", None), (2, "list-label", None),
                           (3, "paragraph", None),
                           (4, "artifact-running", None)],
                          relations=[("term-of", 2, 3)]),
                _pm_reply([(1, "paragraph", None),
                           (2, "artifact-running", None),
                           (3, "figure", None)],
                          order={"answer": "out-of-order",
                                 "order": [1, 3, 2]}),
                json.dumps({"levels": [{"id": 4, "level": 1}]})]

    def test_the_model_the_requests_and_the_rows(self):
        self.scripted(self.good())
        res = M.assess_page_model(self.path(), self.ctx(), 0,
                                  lambda m: None)
        self.assertEqual(
            (res["pages"], res["plain"], res["unsure"], res["sent_pages"],
             res["over_cap"], res["requests"], res["failed"], res["refused"],
             res["units"]), (3, 1, 2, 2, 0, 3, 0, {}, 10))
        self.assertEqual(res["triggers"], {"styled-line": 1,
                                           "styled-lead": 1, "drawn": 1,
                                           "unplaced": 2})
        first, second, outline = self.asked
        self.assertFalse(first[2])              # an image went with it
        self.assertTrue(outline[2])             # the outline is text only
        self.assertTrue(outline[1].startswith(M.HEAD_OUTLINE_PROMPT))
        self.assertIn("id 1 | P | 12% across, 10% down, 17% wide | body | "
                      "whole line (bold) | code: unsure (unsure) |", first[1])
        self.assertIn("| lead words (bold) | code: unsure (unsure) |",
                      first[1])
        self.assertIn("| code: artifact-running (sure) |", first[1])
        self.assertIn("NEIGHBOURS", first[1])
        self.assertEqual((first[1].count("\nprevious page 1 |"),
                          first[1].count("\nnext page 3 |")), (2, 2))
        self.assertNotIn("CONTRAST.", first[1])
        self.assertIn("id 3 | image (no tag on this page) |", second[1])
        rows = {r["unit"]: r for r in res["rows"]}
        self.assertEqual([(r["code_role"], r["code_sure"], r["ai_role"])
                          for r in res["rows"][:3]],
                         [("paragraph", "Yes", ""), ("paragraph", "Yes", ""),
                          ("artifact-running", "Yes", "")])
        self.assertEqual((rows[4]["ai_role"], rows[4]["agree"],
                          rows[4]["level"], rows[4]["checks"]),
                         ("heading", "No", "H1", []))
        self.assertEqual(rows[5]["relations"], "term-of unit 6")
        self.assertEqual((rows[10]["element"], rows[10]["tree"],
                          rows[10]["ai_pos"], rows[10]["size"],
                          rows[10]["style"]),
                         ("image (no tag on this page)", "", 2, "", ""))
        self.assertEqual((rows[3]["layout"], rows[1]["layout"]), ("", 1))
        pages = res["page_rows"]
        self.assertEqual([(p["model"], p["state"], p["order"])
                          for p in pages],
                         [("plain", "plain: code's model", ""),
                          ("unsure", "answered", "in-order"),
                          ("unsure", "answered", "out-of-order")])
        manual, review = [], []
        M.page_model_steps(res, manual, review)
        self.assertEqual(review, [
            "Page model (tier 2, proposals only): 3 page(s) — 1 plain, 2 "
            "unsure; 2 page(s) sent — see the Page Model sheets; the file is "
            "unchanged; tier 2 tokens: 300 in, 60 out",
            "2 block(s) where the AI's role differs from code's — see the "
            "Page Model sheet"])
        self.assertEqual(manual, [])

    def test_refused_answers_keep_code_s_model(self):
        self.scripted(["not json", _pm_reply(
            [(1, "paragraph", None), (1, "heading", None),
             (2, "banner", None), (3, "part-of", 1)],
            order={"answer": "out-of-order", "order": [1, 2]},
            relations=[("caption-of", 3, 3)], tables=[(1, "data", 1)])])
        res = M.assess_page_model(self.path(), self.ctx(), 0,
                                  lambda m: None)
        self.assertEqual(res["refused"], {"not JSON": 1, "roles": 3,
                                          "order": 1, "relations": 1,
                                          "tables": 1})
        self.assertEqual(res["requests"], 2)    # no heading: no outline
        rows = {r["unit"]: r for r in res["rows"]}
        self.assertEqual((rows[4]["ai_role"], rows[4]["checks"]),
                         ("", ["no role given"]))
        self.assertEqual((rows[8]["ai_role"], rows[9]["ai_role"]),
                         ("paragraph", ""))
        self.assertEqual(res["page_rows"][2]["refused"],
                         "order 1; relations 1; roles 3; tables 1")
        manual, review = [], []
        M.page_model_steps(res, manual, review)
        self.assertIn("Answers from the tier-2 endpoint refused (not the "
                      "form asked for): 1 not JSON, 1 order, 1 relations, 3 "
                      "roles, 1 tables", review)

    def test_the_limit_every_page_and_a_failure(self):
        self.scripted([M.AIError("boom")])
        res = M.assess_page_model(self.path(), self.ctx(), 1,
                                  lambda m: None)
        self.assertEqual((res["sent_pages"], res["over_cap"], res["failed"],
                          res["sent"]), (1, 1, 1, 0))
        self.assertEqual([p["state"] for p in res["page_rows"]],
                         ["plain: code's model", "request failed",
                          "not sent (over the limit)"])
        manual, review = [], []
        M.page_model_steps(res, manual, review)
        self.assertIn("1 page-model request(s) failed; their pages keep "
                      "code's model", manual)
        self.assertIn("1 more unsure page(s) were not sent (Page-model pages "
                      "per file)", review)
        self.scripted([_pm_reply([(i, "paragraph", None) for i in (1, 2, 3)]),
                       _pm_reply([(i, "paragraph", None)
                                  for i in (1, 2, 3, 4)]),
                       _pm_reply([(i, "paragraph", None) for i in (1, 2, 3)])])
        res = M.assess_page_model(self.path(), self.ctx(), 0,
                                  lambda m: None, every=True)
        self.assertEqual((res["sent_pages"], res["requests"], res["plain"]),
                         (3, 3, 1))
        self.assertEqual(res["page_rows"][0]["state"], "answered")

    def test_what_code_reads_besides_mupdf(self):
        import fitz
        path = self.path()
        with _pikepdf.open(path) as pdf:
            by_path = {e["path"]: e for e in M._tree_elements(pdf)}
        doc = fitz.open(path)
        try:
            page = doc[0]
            plain = M._pm_model_page(page, 0, 12.0, by_path, {}, {}, {},
                                     fitz)
            self.assertEqual([u["label"] for u in plain["units"]],
                             ["#1 P", "#2 P", "#3 P"])
            lost = M._pm_model_page(page, 0, 12.0, by_path, {}, {}, {},
                                    fitz, joined=lambda path: False)
            self.assertEqual([(u["label"], u.get("unjoined"))
                              for u in lost["units"]],
                             [("P (element not found)", True)] * 3)
            self.assertEqual(M.code_role(lost["units"][0], 12.0)[:2],
                             ("unsure", False))
            bold = M._pm_model_page(page, 0, 12.0, by_path, {}, {}, {},
                                    fitz, facts=lambda path: {
                                        "size": 12.0, "bold": True,
                                        "shows": True})
            self.assertEqual({u["style"]["kind"] for u in bold["units"]},
                             {"whole"})
            extra = {"path": (0, 99), "std": "P", "raw": "P",
                     "bbox": [72, 400, 300, 412], "words": "w",
                     "located": "by its first line"}
            found = M._pm_model_page(page, 0, 12.0, by_path, {}, {}, {},
                                     fitz, extra=lambda have, dr: [extra])
            self.assertEqual(len(found["units"]), 4)
            for u in found["units"]:
                u["running"] = 0
                u["role"], u["sure"], _w = M.code_role(u, 12.0)
            self.assertIn("located", M.page_triggers(found))
            self.assertEqual((found["inside"], found["outside"],
                              found["hidden_runs"]), (72, 0, 0))
        finally:
            doc.close()

    def test_the_rows_for_the_sheets(self):
        self.scripted(self.good())
        res = M.assess_page_model(self.path(), self.ctx(), 0,
                                  lambda m: None)
        row = {"order": 1, "file": "m.pdf", "page_model": res}
        sheet = M.page_model_sheet([row])
        self.assertEqual(len(sheet), 10)
        self.assertTrue(all(len(r) == len(M.PAGE_MODEL_HEADERS)
                            for r in sheet))
        self.assertEqual(sheet[0][:5], [1, "m.pdf", 1, 1, "#1 P"])
        self.assertEqual(sheet[0][-1], "c-1")
        pages = M.pm_pages_sheet([row])
        self.assertEqual([len(r) for r in pages],
                         [len(M.PM_PAGES_HEADERS)] * 3)
        self.assertEqual(len(M.PAGE_MODEL_WIDTHS),
                         len(M.PAGE_MODEL_HEADERS))
        self.assertEqual(len(M.PM_PAGES_WIDTHS), len(M.PM_PAGES_HEADERS))
        items = M.page_model_items(row)
        self.assertEqual([h for h, _b, _s in items],
                         ["Page 2, block 4 (#4 P, 12% across, 10% down)",
                          "Page 2, block 5 (#5 P, 12% across, 15% down)"])
        self.assertIn("Code: unsure (a whole line styled at body size: "
                      "heading or emphasis by its place). AI: heading H1 — "
                      "because", items[0][1])


@needs_pdf
class PageModelUnsupported(_HeadScript, _Quiet):
    def setUp(self):
        super().setUp()
        self.saved = dict(M._STRUCT_TEXT)
        M._STRUCT_TEXT["ok"] = False
        self.addCleanup(lambda: (M._STRUCT_TEXT.clear(),
                                 M._STRUCT_TEXT.update(self.saved)))

    def test_nothing_is_built_and_the_row_says_why(self):
        self.scripted([])
        res = M.assess_page_model(_pm_pdf(os.path.join(self.tmp, "m.pdf")),
                                  self.ctx(), 0, lambda m: None)
        self.assertEqual((res["order_unsupported"], res["requests"],
                          res["rows"]), (M._pymupdf_version(), 0, []))
        manual, review = [], []
        M.page_model_steps(res, manual, review)
        self.assertEqual(review, [
            "Page model not built: PyMuPDF {} does not read a page's "
            "structure with its layout (1.27.1 and later do)".format(
                M._pymupdf_version())])


@needs_pdf
class PageModelInProcess(_HeadScript, _Quiet):
    def run_one(self, path, mode="auto", **kw):
        out = os.path.join(self.tmp, "out")
        os.makedirs(out, exist_ok=True)
        cfg = _cfg(mode, out, ep2=ep("claude", name="C", model="c-1"), **kw)
        return M.process_one(M._entry(path, os.path.basename(path)), 1, cfg,
                             ep("gemini", name="G", model="g-1"), out)

    def src(self):
        os.makedirs(os.path.join(self.tmp, "in"), exist_ok=True)
        return _pm_pdf(os.path.join(self.tmp, "in", "m.pdf"))

    @needs_structure
    def test_the_model_runs_and_leaves_the_file(self):
        self.scripted(PageModelAssessed.good(self))
        src = self.src()
        with open(src, "rb") as fh:
            before = fh.read()
        row = self.run_one(src, ai_model=True)
        self.assertEqual(len(self.asked), 3)
        self.assertIn("Page model (tier 2, proposals only): 3 page(s) — 1 "
                      "plain, 2 unsure; 2 page(s) sent — see the Page Model "
                      "sheets; the file is unchanged; tier 2 tokens: 300 in, "
                      "60 out", row["next"])
        with open(src, "rb") as fh:
            self.assertEqual(fh.read(), before)

    def test_nothing_is_sent_without_the_job_or_in_evaluate(self):
        self.scripted([])
        self.run_one(self.src())
        self.run_one(self.src(), mode="evaluate", ai_model=True)
        self.assertEqual(self.asked, [])

    def test_a_failure_costs_the_model_not_the_row(self):
        real = M.assess_page_model

        def boom(*a, **k):
            raise RuntimeError("bad page")
        M.assess_page_model = boom
        try:
            row = self.run_one(self.src(), ai_model=True)
        finally:
            M.assess_page_model = real
        self.assertEqual(row["status"], "Processed")
        self.assertIn("The page model could not run (RuntimeError)",
                      row["next"])


@needs_pdf
@needs_structure
class PageModelRun(_HeadScript, _Quiet):
    """The whole run: the Summary's lines, the two sheets and the
    checklist's section."""

    def test_summary_sheets_and_checklist(self):
        import openpyxl
        src_dir = os.path.join(self.tmp, "in")
        os.makedirs(src_dir)
        src = _pm_pdf(os.path.join(src_dir, "m.pdf"))
        out = os.path.join(self.tmp, "out")
        os.makedirs(out)
        self.scripted(PageModelAssessed.good(self))
        written = {}
        real = M.write_report

        def write(path, rows, pairs, rgb, **k):
            written["pairs"], written["kw"] = dict(pairs), k
            return real(path, rows, pairs, rgb, **k)
        M.write_report = write
        try:
            cfg = _cfg("auto", out, ai_model=True, model_pages=0,
                       ep2=ep("claude", name="C", model="c-1"),
                       entries=[M._entry(src, "m.pdf")], source="test")
            M.process_worker({"branding": {}}, cfg,
                             ep("gemini", name="G", model="g-1"))
        finally:
            M.write_report = real
        pairs = written["pairs"]
        self.assertEqual(pairs["AI tier"], "2 — alt text and titles on G; "
                         "page model on C")
        self.assertEqual(pairs["Page model"],
                         "1 file(s); tier 2 (C), proposals only")
        self.assertEqual(pairs["  pages"], "3 page(s): 1 plain (code's "
                         "model), 2 unsure; 2 sent, 0 over the limit (no "
                         "limit)")
        self.assertEqual(pairs["  blocks"], "10 modelled; 0 empty block(s) "
                         "and 0 piece(s) of drawings counted, not listed")
        self.assertEqual(pairs["  why unsure"], "1 drawn, 1 styled-line, 1 "
                         "styled-lead, 2 unplaced")
        self.assertEqual(pairs["  requests"], "3 sent, 0 failed; refused: "
                         "none")
        self.assertEqual(pairs["  roles"], "7 block(s) answered: 5 agree "
                         "with code, 2 differ")
        self.assertEqual(pairs["  tokens"], "300 in, 60 out")
        self.assertEqual(pairs["  how to read"], M.PAGE_MODEL_NOTE)
        self.assertEqual(len(written["kw"]["page_model"]), 10)
        runs = [n for n in os.listdir(out) if n.startswith("DC_OCR_Output_")]
        run = os.path.join(out, runs[0])
        book = [n for n in os.listdir(run) if n.endswith(".xlsx")][0]
        wb = openpyxl.load_workbook(os.path.join(run, book))
        self.assertEqual([c.value for c in wb["Page Model"][1]],
                         M.PAGE_MODEL_HEADERS)
        self.assertEqual([c.value for c in wb["Page Model Pages"][1]],
                         M.PM_PAGES_HEADERS)
        folder = os.path.join(run, runs[0].replace("DC_OCR_Output_",
                                                   "DC_OCR_Checklists_"))
        page = Path(os.path.join(folder, "001-m.html")).read_text(
            encoding="utf-8")
        self.assertIn("<h2>Page model (tier 2)</h2>", page)
        self.assertIn("Page 2, block 4 (#4 P, 12% across, 10% down)", page)
        levels = _outline(page)[3]
        for a, b in zip(levels, levels[1:]):
            self.assertLessEqual(b, a + 1, levels)


class PageModelSettings(unittest.TestCase):
    """validate_start(): the page model needs a tier-2 endpoint; its limit
    is its own field, 0 for none. HeadingSettings' setUp and start() are
    borrowed by assignment: a subclass would run its tests again."""
    setUp = HeadingSettings.setUp
    start = HeadingSettings.start

    def test_the_job_needs_a_tier_2_endpoint(self):
        msg, cfg, _ep = self.start(ai_model=True)
        self.assertIn("The page model is a tier-2 job", msg)
        msg, cfg, _ep = self.start(ai_model=True, endpoint2="C",
                                   model_pages="7", model_every=True)
        self.assertEqual(msg, "")
        self.assertEqual((cfg["ai_model"], cfg["model_pages"],
                          cfg["model_every"], cfg["note_pages"]),
                         (True, 7, True, 40))
        msg, cfg, _ep = self.start()
        self.assertEqual((cfg["ai_model"], cfg["model_pages"],
                          cfg["model_every"]), (False, 0, False))
        for bad in ("", "-1"):
            msg, cfg, _ep = self.start(model_pages=bad)
            self.assertIn("Page-model pages per file", msg)

    def test_the_page_sends_and_keeps_the_job(self):
        page = M.build_page({"branding": {}}).decode("utf-8")
        for token in ('id="aimodel"', 'id="aimodelpages"',
                      'id="aimodelall"', 'aria-describedby="modelhint"',
                      "ai_model:aimodel.checked&&!aimodel.disabled",
                      "model_every:aimodelall.checked&&!aimodelall.disabled",
                      "model_pages:aimodelpages.value.trim()"):
            self.assertIn(token, page)
        for name in ("aimodel", "aimodelpages", "aimodelall"):
            self.assertIn(name, M.FORM_FIELDS)


MODEL_DRIVE = r"""
const out={};
function look(){ return {job:aimodel.disabled, pages:aimodelpages.disabled,
  every:aimodelall.disabled}; }
endpoint.value='G'; endpoint2.value=''; aimodel.checked=true; syncAI();
out.noTier2=look();
endpoint2.value='C'; aimodel.checked=false; syncAI();
out.unticked=look();
aimodel.checked=true; syncAI();
out.ticked=look();
console.log(JSON.stringify(out));
"""


class PageModelPageDriven(unittest.TestCase):
    def test_the_job_follows_the_tier_2_choice(self):
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        page = M.build_page({"branding": {}}).decode("utf-8")
        at = page.find("function syncAI(")
        depth, i = 0, page.index("{", at)
        for j in range(i, len(page)):
            depth += {"{": 1, "}": -1}.get(page[j], 0)
            if depth == 0:
                break
        done = subprocess.run([node, "-e", TIER_NODE + page[at:j + 1] + "\n"
                               + MODEL_DRIVE], capture_output=True,
                              timeout=60)
        self.assertEqual(done.returncode, 0,
                         done.stderr.decode("utf-8", "replace"))
        got = json.loads(done.stdout.decode("utf-8").strip())
        self.assertEqual(got, {
            "noTier2": {"job": True, "pages": True, "every": True},
            "unticked": {"job": False, "pages": True, "every": True},
            "ticked": {"job": False, "pages": False, "every": False}})


if __name__ == "__main__":
    # Say which version is under test, read from the module rather than from
    # this file's name. Nothing here hard-codes a version.
    print("OCR & Accessibility Toolkit v{} — verification".format(M.MANIFEST["version"]))
    unittest.main(verbosity=2)
