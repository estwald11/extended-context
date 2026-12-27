"""Regression tests for the first pass, without documents or network calls."""
import io
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Allow importing agents/extract on a fresh clone without a local config.json
_REAL_EXISTS = Path.exists
_REAL_READ_TEXT = Path.read_text
_CFG_PATH = (ROOT / "config.json").resolve()
_EXAMPLE_PATH = (ROOT / "config.example.json").resolve()


def _fake_exists(self):
    if self.resolve() == _CFG_PATH:
        return True
    return _REAL_EXISTS(self)


def _fake_read_text(self, *args, **kwargs):
    if self.resolve() == _CFG_PATH and not _REAL_EXISTS(_CFG_PATH):
        return _REAL_READ_TEXT(_EXAMPLE_PATH, *args, **kwargs)
    return _REAL_READ_TEXT(self, *args, **kwargs)


with patch.object(Path, "exists", _fake_exists), patch.object(Path, "read_text", _fake_read_text):
    import agents


class FirstPass(unittest.TestCase):
    def setUp(self):
        self.map = [dict(id="A01-01"), dict(id="A01-02"), dict(id="A01-03")]
        self.replies = ["1: YES | «item» [#123 p.1]", "1: MAYBE", "1: YES | «wrong» [#321 p.2]"]
        self.real_answer = agents.answer
        self.follow = Mock(return_value=dict(ok=True, text="NO", cost=0))
        hooks = patch.multiple(
            agents,
            read_map=lambda: self.map,
            loaded_at=lambda _: float("inf"),
            hear=self.hear,
            answer=self.follow,
            paths_of=lambda _: None,
            by_page=lambda p: {("123", "1"): "item 15 m", ("234", "3"): "next", ("321", "2"): "wrong"},
            check=lambda p, t, q: (1, ["bad"] if "wrong" in t else []),
            at_once=lambda n: n,
            ready_to_send=lambda: None,
            BACKEND=dict(cache_minutes=60, parallel=4),
        )
        hooks.start()
        self.addCleanup(hooks.stop)

    def hear(self, pid, questions):
        text = self.replies[int(pid[-1]) - 1]
        return dict(ok=text != "error", text=text, cost=.001)

    def run_query(self, **args):
        buf = io.StringIO()
        with redirect_stdout(buf):
            agents.questions(["Question"], **args)
        return buf.getvalue()

    def test_wait_for_last_agent_and_no_automatic_programs(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        release, checked = threading.Event(), threading.Event()
        output = io.StringIO()

        def respond(pid, questions):
            if pid == "A01-03":
                release.wait(5)
            return self.hear(pid, questions)

        original = agents.evidence

        def verify(*args):
            result = original(*args)
            if result:
                checked.set()
            return result

        with patch.object(agents, "hear", respond), patch.object(agents, "evidence", verify), redirect_stdout(output), ThreadPoolExecutor(1) as pool:
            future = pool.submit(agents.questions, ["Question"])
            try:
                self.assertTrue(checked.wait(3))
                self.assertFalse(future.done())
                self.assertEqual(output.getvalue(), "")
            finally:
                release.set()
            future.result(timeout=3)
        self.follow.assert_not_called()
        self.assertIn("«item» [#123 p.1]", output.getvalue())
        self.assertNotIn("A01-02", output.getvalue())
        self.assertNotIn("wrong", output.getvalue())

    def test_failure_does_not_publish_partial_results(self):
        self.replies[-1] = "error"
        buf = io.StringIO()
        with redirect_stdout(buf), self.assertRaisesRegex(RuntimeError, "Incomplete search.*A01-03"):
            agents.questions(["Question"])
        self.assertEqual(buf.getvalue(), "")

    def test_wide(self):
        self.run_query(wide=True)
        self.assertCountEqual([c.args[0] for c in self.follow.call_args_list], ["A01-02", "A01-03"])

    def test_two_questions(self):
        self.replies = ["1: NO\n2: YES | «item» [#123 p.1]", "1: YES | «next» [#234 p.3]\n2: NO", "1: NO\n2: NO"]
        with redirect_stdout(io.StringIO()) as buf:
            agents.questions(["Question", "Another"])
        self.assertIn("A01-01: «item»", buf.getvalue())
        self.assertIn("A01-02: «next»", buf.getvalue())
        self.follow.assert_not_called()

    def test_no_bare_claims_or_partial_numbers(self):
        for text in ["10 m [#123 p.1]", "«5 m» [#123 p.1]", "«item» [#123 p.2]", "«item» [#999 p.1]", "«other» [#123 p.1]"]:
            self.assertEqual(agents.evidence("A01-01", text, "q"), "")

    def test_named_and_cached_results_filtered(self):
        reply = dict(ok=True, text="guessed total 99. «item 15 m» [#123 p.1] «extra» [#123 p.1]", programs=[("code", "unverified")])
        with patch.object(agents, "answer_", return_value=reply):
            got = self.real_answer("A01-01", "question")
        self.assertEqual(got["text"], "«item 15 m» [#123 p.1]")
        buf = io.StringIO()
        with redirect_stdout(buf):
            agents.show_answer("A01-01", got)
            agents.show_answer("A01-02", dict(ok=True, text=""))
        self.assertNotIn("unverified", buf.getvalue())
        self.assertNotIn("A01-02", buf.getvalue())

    def test_ambiguous_with_citation(self):
        self.replies = ["1: NO", "1: MAYBE | «item» [#123 p.1]", "1: PARTIAL | «next» [#234 p.3]"]
        result = self.run_query()
        self.assertNotIn("«", result)
        self.follow.assert_not_called()

    def test_named(self):
        with patch.object(agents, "ask") as ask:
            agents.questions(["A01-02: check the workbook"], fresh=True)
            ask.assert_called_once_with(["A01-02: check the workbook"], fresh=True)

    def test_pdf_table_header_context_attached(self):
        page = "\n".join([
            "General notes.",
            "Thermal Conductivity Outer diameter (mm)",
            "of Insulation from 20 from 40 from 60",
            "(W/mK) <20 to 39 to 59 >60",
            "0.030 13 19 26 33",
            "0.040 20 30 40 50",
        ])
        with patch.object(agents, "by_page", return_value={("34", "7"): page}), patch.object(agents, "check", return_value=(1, [])):
            out = agents.evidence("A02-16", "«0.040 20 30 40 50» [#34 p.7]", "thickness")
        self.assertIn("«0.040 20 30 40 50» [#34 p.7]", out)
        self.assertIn("[table header #34 p.7]", out)
        self.assertIn("(W/mK) <20 to 39 to 59 >60", out)
        self.assertNotIn("General notes.", out)

    def test_excel_header_and_full_row_attached_once(self):
        sheet = "\n".join([
            "r1: PROJECT: TEST",
            "r4: F: x | BUDGET | W: Vendor A | Z: Vendor B",
            "r5: Code | Desc | Unit | Qty | Price | Total",
            'r7: 01.02.03.04.a | Insulation 20 mm, d < 3/8" | m2 | 10 | 55 | 550',
            'r8: 01.02.03.04.b | Insulation 25 mm, d 1/2" | m2 | 20 | 60 | 1200',
        ])
        text = '«Insulation 20 mm, d < 3/8"» [#12 p.Sheet1]; «Insulation 25 mm, d 1/2"» [#12 p.Sheet1]'
        with patch.object(agents, "by_page", return_value={("12", "Sheet1"): sheet}), patch.object(agents, "check", return_value=(2, [])):
            out = agents.evidence("A02-02", text, "thickness")
        self.assertEqual(out.count("[table header #12 p.Sheet1]"), 1)
        self.assertIn("r4: F: x | BUDGET | W: Vendor A | Z: Vendor B", out)
        self.assertIn("r5: Code | Desc | Unit | Qty | Price | Total", out)
        self.assertIn("[row #12 p.Sheet1] r7: 01.02.03.04.a |", out)
        self.assertIn("[row #12 p.Sheet1] r8: 01.02.03.04.b |", out)


if __name__ == "__main__":
    unittest.main()
