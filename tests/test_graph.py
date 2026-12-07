"""End-to-end checks: build a fresh store from the sample data and walk it. Run: python -m unittest -v"""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="ldg-test-")
os.environ["LDG_STORE"] = str(Path(TMP) / "test.rl")
os.environ["LDG_LLM"] = "none"

from ldg import ingest  # noqa: E402
from ldg.agent import answer, parse_question  # noqa: E402
from ldg.flat import flat_search  # noqa: E402
from ldg.investigate import investigate, save, subgraph  # noqa: E402
from ldg.signature import template  # noqa: E402
from ldg.store import connect, rows  # noqa: E402

AT = datetime(2026, 12, 3, 14, 5, tzinfo=timezone.utc)


class GraphTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        ingest.build(ROOT / "data" / "sample", Path(os.environ["LDG_STORE"]), log=lambda m: None)

    def test_template(self):
        self.assertEqual(template("idempotency key 'ord-1-2' is not valid after 3000ms on 42"),
                         "idempotency key '<str>' is not valid after <dur> on <n>")

    def test_derived_edges(self):
        with connect(read_only=True) as c:
            causes = rows(c, "MATCH (a)-[:CAUSES]->(b) RETURN a.service AS a, b.service AS b")
            self.assertIn({"a": "payment", "b": "checkout"}, causes)
            self.assertIn({"a": "checkout", "b": "api-gateway"}, causes)
            started = rows(c, "MATCH (s:ErrorSignature)-[:STARTED_AFTER]->(d:Deploy) RETURN DISTINCT d.id AS d")
            self.assertIn({"d": "deploy:payment-service-deploy#418"}, started)

    def test_investigation_finds_deploy_commit_and_rollback(self):
        rep = investigate("checkout", AT)
        f = rep.found
        self.assertEqual(f["root_service"], "payment")
        self.assertEqual(f["build"], "payment-service-deploy#418")
        self.assertEqual(f["commit"], "e5ae26b")
        self.assertEqual(f["resolution"], "deploy:payment-service-deploy#419")
        self.assertEqual(f["similar_incident"], "INC-2026-0914")
        self.assertIn("order-worker", f["impacted"])
        self.assertIn("deploy:notification-deploy#77", f["dismissed"])
        self.assertTrue(any("Redis" in d for d in f["dismissed"]))
        g = subgraph(rep)
        self.assertGreater(len(g["nodes"]), 10)

    def test_flat_search_points_at_the_wrong_deploy(self):
        flat = flat_search(ROOT / "data" / "sample", "checkout", AT)
        self.assertEqual(flat["recent_deploys"][0]["build"], "notification-deploy#77")

    def test_parse_question(self):
        with connect(read_only=True) as c:
            self.assertEqual(parse_question("Why is checkout failing at 14:05 on Dec 3?", c), ("checkout", AT))
            self.assertEqual(parse_question("12월 3일 14:05에 checkout 왜 실패했어?", c), ("checkout", AT))
            svc, at = parse_question("why are users seeing errors?", c)
            self.assertEqual(svc, "api-gateway")

    def test_answer_without_llm(self):
        with connect(read_only=True) as c:
            res = answer("Why is checkout failing at 14:05 on Dec 3?", c)
        self.assertIsNone(res["llm"])
        self.assertIn("payment-service-deploy#418", res["text"])

    def test_save_investigation_is_remembered(self):
        rep = investigate("checkout", AT)
        inv = save(rep)
        again = investigate("checkout", AT)
        prior = next(s for s in again.steps if s.title.startswith("15."))
        self.assertEqual(prior.rows[0]["id"], inv)


if __name__ == "__main__":
    unittest.main()
