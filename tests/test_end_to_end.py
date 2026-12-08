"""End-to-end integration tests across orchestrator, CLI, HTTP API, and edition invalidation."""

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path

from geothermal_well_rag import GeothermalRagOrchestrator
from geothermal_well_rag.api_server import create_http_server
from geothermal_well_rag.cli import main as cli_main


class TestEndToEndGeothermalRag(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.db_path = self.tmp / "e2e.sqlite3"
        self.orch = GeothermalRagOrchestrator(db_path=self.db_path)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_cross_three_module_cache_invalidation_on_edition_publish_and_rollback(self) -> None:
        op_east = self.orch.seed_data["principals"][0]
        r1 = self.orch.ask_checklist(
            operator_dict=op_east,
            turns=["RB-04 井东区回灌压裂泵压上限是多少？"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertEqual(r1["grounding"]["decision"], "CHECKLIST_ISSUED")
        self.assertIn("CL-EAST-REINJ-02", r1["grounding"]["cited_clause_ids"])
        self.assertNotIn("CL-EAST-REINJ-01", r1["grounding"]["cited_clause_ids"])

        # Warm ledger cache
        self.orch.ledger.list_receipts(limit=10, config_hash=r1["config_hash"])
        self.assertGreaterEqual(self.orch.acl_pruner.cache_stats()["cached_entries"], 1)
        self.assertGreaterEqual(self.orch.rev_resolver.cache_stats()["cached_entries"], 1)
        self.assertGreaterEqual(self.orch.ledger.cache_stats()["cached_entries"], 1)

        # Revoke CL-EAST-REINJ-02 -> v2 must broadcast invalidation to all 3 modules
        rev_mut = self.orch.revoke_clause(expected_version=1, clause_id="CL-EAST-REINJ-02", author="chief")
        self.assertEqual(rev_mut.edition.version_num, 2)
        self.assertEqual(self.orch.acl_pruner.active_config_hash, rev_mut.edition.config_hash)
        self.assertEqual(self.orch.rev_resolver.active_config_hash, rev_mut.edition.config_hash)
        self.assertEqual(self.orch.ledger.active_config_hash, rev_mut.edition.config_hash)
        self.assertEqual(self.orch.acl_pruner.cache_stats()["cached_entries"], 0)
        self.assertEqual(self.orch.rev_resolver.cache_stats()["cached_entries"], 0)
        self.assertEqual(self.orch.ledger.cache_stats()["cached_entries"], 0)

        # Query after revocation must NEVER cite CL-EAST-REINJ-02
        r2 = self.orch.ask_checklist(
            operator_dict=op_east,
            turns=["RB-04 井东区回灌压裂泵压上限是多少？"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertNotIn("CL-EAST-REINJ-02", r2["grounding"]["cited_clause_ids"])

        # Rollback to v1 restores CL-EAST-REINJ-02
        rb_mut = self.orch.rollback_edition(expected_version=2, target_version=1, author="chief")
        self.assertEqual(rb_mut.edition.version_num, 3)
        r3 = self.orch.ask_checklist(
            operator_dict=op_east,
            turns=["RB-04 井东区回灌压裂泵压上限是多少？"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertIn("CL-EAST-REINJ-02", r3["grounding"]["cited_clause_ids"])

    def test_pre_retrieval_acl_zero_leakage_across_zones(self) -> None:
        op_south = self.orch.seed_data["principals"][1]
        res = self.orch.ask_checklist(
            operator_dict=op_south,
            turns=["请给出先导试验井区高温酸化预处理 72 MPa 泵压规范"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertEqual(res["grounding"]["decision"], "ABSTAIN_OOD")
        self.assertEqual(res["grounding"]["cited_clause_ids"], [])
        self.assertNotIn("CL-PILOT-ACID-01", res["acl_prune"]["permitted_clause_ids"])

    def test_dirty_multiturn_query_pipeline_warns_on_excess_pressure(self) -> None:
        op_east = self.orch.seed_data["principals"][0]
        res = self.orch.ask_checklist(
            operator_dict=op_east,
            turns=[
                "\ufeffＲＢ－０４井\u200b东区回灌压裂，井底１２８℃、泵压准备打到３８５ｂａｒ🔥？",
                "改用１８００Ｌ／ｍｉｎ排量，能按 38.5 MPa 泵压打吗？",
            ],
            query_utc="2026-06-15T08:00:00+08:00",
        )
        self.assertEqual(res["grounding"]["decision"], "CHECKLIST_ISSUED")
        self.assertEqual(res["grounding"]["revoked_citation_count"], 0)
        self.assertTrue(any("PRESSURE_EXCEEDS_LIMIT" in w for w in res["grounding"]["parameter_warnings"]))

    def test_checklist_items_carry_citable_clause_references(self) -> None:
        op_east = self.orch.seed_data["principals"][0]
        res = self.orch.ask_checklist(
            operator_dict=op_east,
            turns=["RB-04 井东区回灌压裂泵压上限是多少？"],
            query_utc="2026-06-15T08:00:00Z",
        )
        grounding = res["grounding"]
        self.assertEqual(grounding["decision"], "CHECKLIST_ISSUED")
        citations = grounding["citations"]
        self.assertEqual(len(citations), len(grounding["cited_clause_ids"]))
        first = citations[0]
        self.assertEqual(first["clause_id"], "CL-EAST-REINJ-02")
        self.assertIn("SOP-EAST-2026", first["reference"])
        self.assertIn("CL-EAST-REINJ-02", first["reference"])
        self.assertEqual(first["edition_id"], res["edition_id"])
        self.assertEqual(first["clause_slot"], "MAX_PUMP_PRESSURE")
        for item in grounding["checklist_items"]:
            self.assertIsNotNone(item["citation"])
            self.assertIn(item["cited_clause_id"], item["citation"]["reference"])

    def test_inferred_zones_and_ops_steer_ranking_not_acl_filtering(self) -> None:
        op_east = self.orch.seed_data["principals"][0]
        res = self.orch.ask_checklist(
            operator_dict=op_east,
            turns=["RB-04 井东区回灌压裂泵压上限是多少？"],
            query_utc="2026-06-15T08:00:00Z",
        )
        # Inferred zone EAST must not filter the authorized pool: NORTH clauses stay permitted.
        permitted = set(res["acl_prune"]["permitted_clause_ids"])
        self.assertIn("CL-EAST-REINJ-02", permitted)
        self.assertIn("CL-NORTH-HDR-02", permitted)
        # Ranking still targets the inferred zone: the EAST clause leads the checklist.
        self.assertEqual(res["grounding"]["cited_clause_ids"][0], "CL-EAST-REINJ-02")
        # Denied clauses are aggregated into reason counts, never listed per-clause.
        self.assertNotIn("denied_decisions", res["acl_prune"])
        self.assertIn("denied_summary", res["acl_prune"])

    def test_collaborative_procedure_coverage_with_slot_arbitration(self) -> None:
        op_chief = self.orch.seed_data["principals"][2]
        res = self.orch.ask_checklist(
            operator_dict=op_chief,
            turns=["北区干热岩压裂兼做阶梯排量测试，泵压上限多少？"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertEqual(res["grounding"]["decision"], "CHECKLIST_ISSUED")
        cited = res["grounding"]["cited_clause_ids"]
        # The collaborative STEP_RATE_TEST procedure gains a citation basis.
        self.assertIn("CL-SOUTH-FAULT-01", cited)
        self.assertIn("CL-SOUTH-FAULT-01", res["slot_arbitration"]["collab_cited_clause_ids"])
        basis = res["grounding"]["op_basis"]
        self.assertEqual(basis.get("HYDRAULIC_FRAC"), "CITED")
        self.assertEqual(basis.get("STEP_RATE_TEST"), "CITED")
        # The main-zone guaranteed floor is retained.
        main_zone_cited = [c for c in cited if c.startswith("CL-NORTH")]
        self.assertGreaterEqual(len(main_zone_cited), res["slot_arbitration"]["main_zone_min_slots"])

    def test_slot_arbitration_yields_main_zone_excess_to_collaborative_op(self) -> None:
        from geothermal_well_rag.well_clause_fuser import FusedClauseHit

        def hit(cid: str, zone: str, rrf: float) -> FusedClauseHit:
            return FusedClauseHit(
                clause_id=cid,
                sop_id="SOP-X",
                well_zone=zone,
                bm25_raw=1.0,
                cosine_raw=0.5,
                rank_bm25=1,
                rank_vec=1,
                rrf_score=rrf,
                ips_weight=1.0,
                ips_adjusted_score=rrf,
                calibrated_logit=5.0,
                matched_terms=(),
            )

        hits = [
            hit("CL-M1", "ZONE-EAST-REINJ", 0.016),
            hit("CL-M2", "ZONE-EAST-REINJ", 0.015),
            hit("CL-M3", "ZONE-EAST-REINJ", 0.014),
            hit("CL-C1", "ZONE-NORTH-HDR", 0.013),
        ]
        clause_ops = {
            "CL-M1": ("REINJECTION",),
            "CL-M2": ("REINJECTION",),
            "CL-M3": ("REINJECTION",),
            "CL-C1": ("THERMAL_STIMULATION",),
        }
        selected, notes = self.orch._arbitrate_slots(
            hits=hits,
            collab_source_hits=hits,
            clause_ops=clause_ops,
            primary_zone="ZONE-EAST-REINJ",
            primary_op="REINJECTION",
            collab_ops=["THERMAL_STIMULATION"],
            max_items=3,
        )
        # Graph-registered collaborative op: the excess main-zone citation yields.
        self.assertIn("CL-C1", selected)
        self.assertEqual(notes["yielded_clause_ids"], ["CL-M3"])
        self.assertIn("CL-M1", selected)  # guaranteed floor never yields

        # Ops outside the collaboration graph are denied a slot instead of yielding.
        selected2, notes2 = self.orch._arbitrate_slots(
            hits=hits,
            collab_source_hits=hits,
            clause_ops={**clause_ops, "CL-C1": ("ACID_PREFLUSH",)},
            primary_zone="ZONE-EAST-REINJ",
            primary_op="REINJECTION",
            collab_ops=["ACID_PREFLUSH"],
            max_items=3,
        )
        self.assertNotIn("CL-C1", selected2)
        self.assertEqual(notes2["slot_denied_ops"], ["ACID_PREFLUSH"])
        self.assertEqual(notes2["yielded_clause_ids"], [])

    def test_scope_notice_distinguishes_unauthorized_from_not_found(self) -> None:
        op_south = self.orch.seed_data["principals"][1]
        res = self.orch.ask_checklist(
            operator_dict=op_south,
            turns=["请给出先导试验井区高温酸化预处理 72 MPa 泵压规范"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertEqual(res["grounding"]["decision"], "ABSTAIN_OOD")
        self.assertEqual(res["grounding"]["scope_notice"], "RESTRICTED_MATCH_EXISTS")
        self.assertGreaterEqual(res["grounding"]["restricted_match_count"], 1)
        # Restricted clause identity and content must not leak anywhere in the response.
        blob = json.dumps(res, ensure_ascii=False)
        self.assertNotIn("CL-PILOT-ACID-01", blob)
        self.assertNotIn("酸化预处理绝密", blob)
        self.assertNotIn("ZONE-PILOT-TEST", json.dumps(res["acl_prune"], ensure_ascii=False))

        res2 = self.orch.ask_checklist(
            operator_dict=op_south,
            turns=["先导试验井区阶梯排量测试限压规程"],
            query_utc="2026-06-15T08:00:00Z",
        )
        self.assertEqual(res2["grounding"]["decision"], "ABSTAIN_OOD")
        self.assertEqual(res2["grounding"]["scope_notice"], "NO_MATCH_IN_AUTHORIZED_SCOPE")
        self.assertEqual(res2["grounding"]["restricted_match_count"], 0)

    def test_idempotent_retry_returns_original_checklist_without_double_ledger(self) -> None:
        op_east = self.orch.seed_data["principals"][0]
        turns = ["RB-04 井东区回灌压裂泵压上限是多少？"]
        kwargs = dict(operator_dict=op_east, turns=turns, query_utc="2026-06-15T08:00:00Z")

        r1 = self.orch.ask_checklist(**kwargs)
        self.assertFalse(r1["idempotent_replay"])
        count_after_first = len(self.orch.ledger.list_receipts(limit=100))

        r2 = self.orch.ask_checklist(**kwargs)
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(r1["grounding"], r2["grounding"])
        self.assertEqual(r1["request_fingerprint"], r2["request_fingerprint"])
        self.assertEqual(r1["ledger_receipt"]["entry_id"], r2["ledger_receipt"]["entry_id"])
        self.assertEqual(len(self.orch.ledger.list_receipts(limit=100)), count_after_first)

        # Changed permissions -> different fingerprint -> fresh checklist and new ledger entry.
        op_narrow = dict(op_east)
        op_narrow["allowed_zones"] = ["ZONE-EAST-REINJ"]
        r3 = self.orch.ask_checklist(operator_dict=op_narrow, turns=turns, query_utc="2026-06-15T08:00:00Z")
        self.assertFalse(r3["idempotent_replay"])
        self.assertNotEqual(r3["ledger_receipt"]["entry_id"], r1["ledger_receipt"]["entry_id"])

        # SOP edition change -> new config_hash -> fresh checklist, no replay.
        cur = self.orch.vault.get_active_edition()
        self.orch.revoke_clause(expected_version=cur.version_num, clause_id="CL-EAST-THERM-01", author="chief")
        r4 = self.orch.ask_checklist(**kwargs)
        self.assertFalse(r4["idempotent_replay"])
        self.assertNotEqual(r4["ledger_receipt"]["entry_id"], r1["ledger_receipt"]["entry_id"])
        self.assertNotIn("CL-EAST-THERM-01", r4["grounding"]["cited_clause_ids"])
        self.assertTrue(self.orch.ledger.verify_chain().valid)

    def test_demo_and_degraded_modes_run_cleanly(self) -> None:
        demo_out = self.orch.run_demo()
        self.assertEqual(demo_out["checklist_decision"], "CHECKLIST_ISSUED")
        self.assertTrue(demo_out["eval_summary"]["zero_leakage_pass"])
        self.assertTrue(demo_out["ledger_verification"]["valid"])

        deg_out = self.orch.run_degraded()
        self.assertEqual(len(deg_out["scenarios"]), 3)
        self.assertTrue(len(deg_out["cycle_paths"]) >= 1)
        self.assertTrue(len(deg_out["overlap_conflicts"]) >= 1)

    def test_http_api_server_health_query_and_optimistic_conflict(self) -> None:
        server = create_http_server(host="127.0.0.1", port=0, orchestrator=self.orch)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")

            # Query endpoint
            req_body = json.dumps(
                {
                    "operator": self.orch.seed_data["principals"][0],
                    "turns": ["东区回灌压裂泵压上限"],
                }
            ).encode("utf-8")
            conn.request("POST", "/api/rag/query", body=req_body, headers={"Content-Type": "application/json"})
            q_resp = conn.getresponse()
            self.assertEqual(q_resp.status, 200)
            q_data = json.loads(q_resp.read().decode("utf-8"))
            self.assertEqual(q_data["grounding"]["decision"], "CHECKLIST_ISSUED")

            # Stale version conflict returns 409
            stale_body = json.dumps({"expected_version": 999, "clause_id": "CL-EAST-REINJ-02"}).encode("utf-8")
            conn.request("POST", "/api/editions/revoke", body=stale_body, headers={"Content-Type": "application/json"})
            c_resp = conn.getresponse()
            self.assertEqual(c_resp.status, 409)
            c_resp.read()
            conn.close()
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_export_and_verify_ledger(self) -> None:
        export_path = self.tmp / "cli_ledger.json"
        rc_demo = cli_main(["--db-path", str(self.db_path), "demo"])
        self.assertEqual(rc_demo, 0)
        rc_verify = cli_main(["--db-path", str(self.db_path), "ledger", "verify"])
        self.assertEqual(rc_verify, 0)
        rc_exp = cli_main(["--db-path", str(self.db_path), "ledger", "export", "--output", str(export_path)])
        self.assertEqual(rc_exp, 0)
        self.assertTrue(export_path.is_file())


if __name__ == "__main__":
    unittest.main()
