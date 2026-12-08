"""Top-level pipeline orchestrator connecting all eight geothermal RAG subpackages."""

from __future__ import annotations

import copy
import json
import os
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from geothermal_well_rag.frac_cite_ledger import FracCiteLedgerService
from geothermal_well_rag.frac_dialog_lexer import DialogTurn, FracDialogLexerService
from geothermal_well_rag.geo_edition_vault import EditionMutationResult, GeoEditionVaultService
from geothermal_well_rag.injection_rev_resolver import InjectionRevResolverService, RevisionNode
from geothermal_well_rag.sqlite_store import SQLiteWalStore, sha256_digest
from geothermal_well_rag.thermal_ground_check import (
    GroundingConfig,
    SourceClauseEvidence,
    ThermalGroundCheckService,
)
from geothermal_well_rag.well_clause_fuser import (
    ClauseCorpusItem,
    FusedClauseHit,
    FusionConfig,
    WellClauseFuserService,
)
from geothermal_well_rag.well_rag_eval import (
    EvalCasePrediction,
    EvalQueryCase,
    EvalSuiteSummary,
    WellRagEvalService,
)
from geothermal_well_rag.wellzone_acl_pruner import (
    ClauseAclRecord,
    OperatorPrincipal,
    PruneReasonCode,
    WellzoneAclPrunerService,
)


# ACL denial reasons that mean "clause exists but the operator may not see it"
# (as opposed to validity-window or data-quality exclusions).
_RESTRICTED_DENY_REASONS = {
    PruneReasonCode.ACL_ZONE_DENIED.value,
    PruneReasonCode.ACL_CLEARANCE_INSUFFICIENT.value,
    PruneReasonCode.ACL_OP_NOT_CERTIFIED.value,
}

# Checklist scope notices distinguishing unauthorized targets from authorized-scope misses.
SCOPE_AUTHORIZED_MATCH = "AUTHORIZED_MATCH"
SCOPE_RESTRICTED_MATCH_EXISTS = "RESTRICTED_MATCH_EXISTS"
SCOPE_NO_MATCH_IN_AUTHORIZED_SCOPE = "NO_MATCH_IN_AUTHORIZED_SCOPE"

# Per-operation basis statuses reported on the checklist.
OP_BASIS_CITED = "CITED"
OP_BASIS_POOL_ONLY = "POOL_ONLY"
OP_BASIS_RESTRICTED = "RESTRICTED"
OP_BASIS_NOT_FOUND = "NOT_FOUND_IN_AUTHORIZED_SCOPE"


def resolve_project_root() -> Path:
    """Locate project root directory from package file path or current working directory."""
    pkg_root = Path(__file__).resolve().parents[2]
    if (pkg_root / "configs").is_dir():
        return pkg_root
    return Path.cwd()


class GeothermalRagOrchestrator:
    """Coordinates dialog lexing, ACL pruning, DAG resolution, RRF fusion, grounding, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        self.project_root = resolve_project_root()
        resolved_db = Path(
            db_path
            or os.environ.get("GEOTHERMAL_DB_PATH")
            or (self.project_root / "data" / "geothermal_well_rag.sqlite3")
        )
        resolved_policy = Path(
            policy_path
            or os.environ.get("GEOTHERMAL_POLICY_PATH")
            or (self.project_root / "configs" / "geothermal_rag_policy.json")
        )
        resolved_seed = Path(
            seed_path
            or os.environ.get("GEOTHERMAL_SEED_PATH")
            or (self.project_root / "configs" / "well_sops_seed.json")
        )

        self.policy_data = json.loads(resolved_policy.read_text(encoding="utf-8"))
        self.seed_data = json.loads(resolved_seed.read_text(encoding="utf-8"))
        self.policy_digest = sha256_digest(self.policy_data)

        self.store = SQLiteWalStore(resolved_db)

        dialog_cfg = self.policy_data.get("dialog", {})
        acl_cfg = self.policy_data.get("acl", {})
        rrf_cfg = FusionConfig.from_dict(self.policy_data.get("rrf", {}))
        ground_cfg = GroundingConfig.from_dict(self.policy_data.get("grounding", {}))
        collab_cfg = self.policy_data.get("collaboration", {})
        self.collab_graph: dict[str, tuple[str, ...]] = {
            str(op): tuple(str(c) for c in collab)
            for op, collab in collab_cfg.get("graph", {}).items()
        }
        self.main_zone_min_slots = int(collab_cfg.get("main_zone_min_slots", 1))
        self.collab_max_slots = int(collab_cfg.get("collab_max_slots", 1))
        self.checklist_max_items = int(collab_cfg.get("max_checklist_items", 3))

        self.lexer = FracDialogLexerService(
            carry_decay=float(dialog_cfg.get("carry_decay", 0.85)),
            max_history_turns=int(dialog_cfg.get("max_history_turns", 6)),
        )
        self.acl_pruner = WellzoneAclPrunerService(
            reject_on_overlap=bool(acl_cfg.get("reject_on_overlap", False)),
        )
        self.rev_resolver = InjectionRevResolverService()
        self.fuser = WellClauseFuserService(config=rrf_cfg)
        self.grounder = ThermalGroundCheckService(config=ground_cfg)
        self.ledger = FracCiteLedgerService(store=self.store)
        self.evaluator = WellRagEvalService()

        self.vault = GeoEditionVaultService(
            store=self.store,
            policy_digest=self.policy_digest,
            invalidation_targets={
                "wellzone_acl_pruner": self.acl_pruner,
                "injection_rev_resolver": self.rev_resolver,
                "frac_cite_ledger": self.ledger,
            },
        )
        active = self.vault.ensure_seeded(self.seed_data)
        self.acl_pruner.invalidate_cache(active.config_hash)
        self.rev_resolver.invalidate_cache(active.config_hash)
        self.ledger.invalidate_cache(active.config_hash)

    def _latest_quantity(self, quantities: Sequence[Any], dim: str) -> float | None:
        matched = [q.standard_value for q in quantities if q.dimension == dim]
        return matched[-1] if matched else None

    @staticmethod
    def _request_fingerprint(
        principal: OperatorPrincipal,
        dialog_turns: Sequence[DialogTurn],
        query_utc: str,
        config_hash: str,
    ) -> str:
        """Fingerprint a checklist request by operator permissions, SOP config, and content."""
        return sha256_digest(
            {
                "operator": {
                    "operator_id": principal.operator_id,
                    "allowed_zones": sorted(principal.allowed_zones),
                    "clearance_level": principal.clearance_level,
                    "certified_ops": sorted(principal.certified_ops),
                },
                "turns": [t.raw_text for t in dialog_turns],
                "query_utc": query_utc,
                "config_hash": config_hash,
            }
        )

    @staticmethod
    def _target_aligned(
        allowed_ops: Sequence[str],
        well_zone: str,
        target_ops: frozenset[str],
        target_zones: frozenset[str],
    ) -> bool:
        """Check whether a clause matches the dialog-inferred operation/zone targets."""
        ops_ok = not target_ops or bool(set(allowed_ops) & target_ops)
        zone_ok = not target_zones or well_zone in target_zones
        return ops_ok and zone_ok

    def _arbitrate_slots(
        self,
        hits: Sequence[FusedClauseHit],
        collab_source_hits: Sequence[FusedClauseHit],
        clause_ops: dict[str, tuple[str, ...]],
        primary_zone: str | None,
        primary_op: str | None,
        collab_ops: Sequence[str],
        max_items: int,
    ) -> tuple[list[str], dict[str, Any]]:
        """Arbitrate checklist citation slots between main-zone and collaborative-procedure clauses.

        ``hits`` is the target-aligned debiased ranking used for the main-zone
        floor and slot filling; ``collab_source_hits`` is the full fused ranking
        from which collaborative-procedure candidates may be drawn. The main
        well zone keeps a guaranteed minimum of ``main_zone_min_slots``
        citations. Each mentioned collaborative operation missing a basis may
        pull in one covering clause (at most ``collab_max_slots``); when slots
        are full the system yields the lowest-priority main-zone citation above
        the guaranteed minimum, but only for operations registered in the
        collaboration graph. All decisions are deterministic and reported.
        """
        notes: dict[str, Any] = {
            "primary_zone": primary_zone,
            "primary_op": primary_op,
            "collaborative_ops": list(collab_ops),
            "main_zone_min_slots": self.main_zone_min_slots,
            "collab_max_slots": self.collab_max_slots,
            "collab_cited_clause_ids": [],
            "yielded_clause_ids": [],
            "slot_denied_ops": [],
            "missing_basis_ops": [],
        }
        if max_items <= 0 or not hits:
            if collab_ops:
                notes["missing_basis_ops"] = list(collab_ops)
            return [], notes

        def ops_of(hit: FusedClauseHit) -> frozenset[str]:
            return frozenset(clause_ops.get(hit.clause_id, ()))

        def is_main(hit: FusedClauseHit) -> bool:
            return primary_zone is None or hit.well_zone == primary_zone

        selected: list[FusedClauseHit] = []
        # 1) Baseline: guaranteed main-zone floor, then fill in debiased order.
        for h in hits:
            if len(selected) >= min(self.main_zone_min_slots, max_items):
                break
            if is_main(h):
                selected.append(h)
        for h in hits:
            if len(selected) >= max_items:
                break
            if h not in selected:
                selected.append(h)

        # 2) Collaborative-procedure coverage: an op without basis makes the
        #    checklist incomplete, so a covering clause may take a slot. When
        #    the baseline is already full, the system decides the yield: the
        #    last main-zone citation above the guaranteed floor steps aside,
        #    but only for operations registered in the collaboration graph.
        covered_ops: set[str] = set().union(*(ops_of(h) for h in selected)) if selected else set()
        collab_added = 0
        for op in collab_ops:
            if op in covered_ops:
                continue
            cand = next((h for h in collab_source_hits if h not in selected and op in ops_of(h)), None)
            if cand is None:
                notes["missing_basis_ops"].append(op)
                continue
            if collab_added >= self.collab_max_slots:
                notes["slot_denied_ops"].append(op)
                continue
            if len(selected) < max_items:
                selected.append(cand)
                collab_added += 1
                notes["collab_cited_clause_ids"].append(cand.clause_id)
            elif op in self.collab_graph.get(primary_op or "", ()):
                floor = min(self.main_zone_min_slots, max_items)
                yield_idx = next(
                    (i for i in range(len(selected) - 1, floor - 1, -1) if is_main(selected[i])),
                    None,
                )
                if yield_idx is None:
                    notes["slot_denied_ops"].append(op)
                    continue
                yielded = selected.pop(yield_idx)
                notes["yielded_clause_ids"].append(yielded.clause_id)
                selected.append(cand)
                collab_added += 1
                notes["collab_cited_clause_ids"].append(cand.clause_id)
            else:
                notes["slot_denied_ops"].append(op)
            covered_ops |= ops_of(cand)

        order = {id(h): idx for idx, h in enumerate(collab_source_hits)}
        selected.sort(key=lambda h: order.get(id(h), len(order)))
        return [h.clause_id for h in selected], notes

    @staticmethod
    def _sanitize_acl_outcome(acl_outcome: Any) -> dict[str, Any]:
        """Expose permitted clauses but collapse restricted-clause details to counts."""
        denied_summary: dict[str, int] = {}
        for d in acl_outcome.denied_decisions:
            key = d.reason.value if hasattr(d.reason, "value") else str(d.reason)
            denied_summary[key] = denied_summary.get(key, 0) + 1
        return {
            "config_hash": acl_outcome.config_hash,
            "query_utc": acl_outcome.query_utc,
            "operator_id": acl_outcome.operator_id,
            "permitted_clause_ids": list(acl_outcome.permitted_clause_ids),
            "denied_summary": denied_summary,
            "denied_count": len(acl_outcome.denied_decisions),
            "overlap_conflict_count": len(acl_outcome.overlap_conflicts),
            "cache_hit": acl_outcome.cache_hit,
        }

    @staticmethod
    def _sanitize_revision_dag(rev_res: Any, visible_ids: set[str]) -> dict[str, Any]:
        """Mask restricted clause IDs in the revision DAG while keeping revocation audits.

        ``visible_ids`` must contain every clause the operator may learn about
        (authorized active clauses plus globally blocked/revoked clauses, whose
        retirement is a safety fact rather than restricted content).
        """

        def mask(cid: str) -> str:
            return cid if cid in visible_ids else "[RESTRICTED]"

        clusters = []
        for cluster in rev_res.scc_clusters:
            members = [m for m in cluster.members if m in visible_ids]
            if not members:
                continue
            clusters.append(
                {
                    "cluster_id": cluster.cluster_id,
                    "members": members,
                    "representative_id": mask(cluster.representative_id),
                    "is_cycle": cluster.is_cycle,
                }
            )
        return {
            "config_hash": rev_res.config_hash,
            "active_clause_ids": [cid for cid in rev_res.active_clause_ids if cid in visible_ids],
            "blocked_clauses": [
                {
                    **b.to_dict(),
                    "superseded_by": [x for x in b.superseded_by if x in visible_ids],
                }
                for b in rev_res.blocked_clauses
            ],
            "topo_order": [cid for cid in rev_res.topo_order if cid in visible_ids],
            "scc_clusters": clusters,
            "cycle_paths": [[mask(cid) for cid in path] for path in rev_res.cycle_paths],
            "cache_hit": rev_res.cache_hit,
        }

    def check_acl(
        self,
        operator_dict: dict[str, Any],
        query_utc: str = "2026-06-15T08:00:00Z",
        requested_zones: Sequence[str] = (),
        requested_ops: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Run pre-retrieval well-zone ACL and UTC half-open window check against active edition."""
        edition = self.vault.get_active_edition()
        principal = OperatorPrincipal.from_dict(operator_dict)
        records = [ClauseAclRecord.from_dict(c) for c in edition.clauses]
        outcome = self.acl_pruner.prune_clauses(
            principal=principal,
            records=records,
            query_utc=query_utc,
            requested_ops=requested_ops,
            requested_zones=requested_zones,
            config_hash=edition.config_hash,
        )
        return outcome.to_dict()

    def ask_checklist(
        self,
        operator_dict: dict[str, Any],
        turns: Sequence[dict[str, Any] | str],
        query_utc: str = "2026-06-15T08:00:00Z",
        record_ledger: bool = True,
    ) -> dict[str, Any]:
        """Execute full conversational geothermal SOP retrieval and issue verified checklist.

        Dialog-inferred zones/operations steer ranking only; ACL filtering is driven
        purely by operator permissions. Retrying an identical request while
        permissions and the SOP edition are unchanged replays the original
        checklist and ledger receipt without double-recording.
        """
        edition = self.vault.get_active_edition()
        dialog_turns = [
            DialogTurn(
                turn_id=str(t.get("turn_id", f"turn_{idx + 1}")),
                raw_text=str(t.get("raw_text", "")),
            )
            if isinstance(t, dict)
            else DialogTurn(turn_id=f"turn_{idx + 1}", raw_text=str(t))
            for idx, t in enumerate(turns)
        ]
        principal = OperatorPrincipal.from_dict(operator_dict)
        fingerprint = self._request_fingerprint(principal, dialog_turns, query_utc, edition.config_hash)

        if record_ledger:
            existing = self.ledger.find_receipt_by_fingerprint(
                fingerprint, config_hash=edition.config_hash
            )
            if existing is not None and isinstance(existing.payload.get("response"), dict):
                replayed = dict(existing.payload["response"])
                replayed["ledger_receipt"] = existing.to_dict()
                replayed["idempotent_replay"] = True
                return replayed

        lex_res = self.lexer.lex_conversation(dialog_turns)

        # Inferred zones/ops are ranking signals only: ACL prunes strictly by
        # operator permissions (whitelist, clearance, certifications) and UTC windows.
        acl_records = [ClauseAclRecord.from_dict(c) for c in edition.clauses]
        acl_outcome = self.acl_pruner.prune_clauses(
            principal=principal,
            records=acl_records,
            query_utc=query_utc,
            requested_ops=(),
            requested_zones=(),
            config_hash=edition.config_hash,
        )

        rev_nodes = [
            RevisionNode.from_dict({**c, "edition_id": edition.edition_id})
            for c in edition.clauses
        ]
        rev_res = self.rev_resolver.resolve_lineage(
            rev_nodes,
            strict_acyclic=False,
            config_hash=edition.config_hash,
        )

        permitted_set = set(acl_outcome.permitted_clause_ids)
        active_set = set(rev_res.active_clause_ids)
        blocked_ids = {b.clause_id for b in rev_res.blocked_clauses}
        clause_by_id = {str(c["clause_id"]): c for c in edition.clauses}

        authorized_pool = [
            ClauseCorpusItem.from_dict(clause_by_id[cid])
            for cid in sorted(permitted_set & active_set)
            if cid in clause_by_id
        ]

        req_p = self._latest_quantity(lex_res.quantities, "pressure")
        req_t = self._latest_quantity(lex_res.quantities, "temperature")
        req_q = self._latest_quantity(lex_res.quantities, "flow_rate")

        target_ops = frozenset(lex_res.inferred_ops)
        target_zones = frozenset(lex_res.inferred_zones)

        # Restricted relevant pool: ACTIVE clauses denied for permission reasons
        # that match the query targets. Used only as an aggregate count so the
        # checklist can flag "unauthorized" without exposing restricted clauses.
        restricted_relevant_ids: set[str] = set()
        for decision in acl_outcome.denied_decisions:
            reason = decision.reason.value if hasattr(decision.reason, "value") else str(decision.reason)
            if reason not in _RESTRICTED_DENY_REASONS:
                continue
            clause = clause_by_id.get(decision.clause_id)
            if clause is None:
                continue
            if str(clause.get("status", "ACTIVE")).upper() != "ACTIVE":
                continue
            if decision.clause_id in blocked_ids:
                continue
            if self._target_aligned(
                clause.get("allowed_ops", ()),
                str(clause.get("well_zone", "")),
                target_ops,
                target_zones,
            ):
                restricted_relevant_ids.add(decision.clause_id)

        # Target-alignment floor: if no authorized clause covers the inferred
        # operations/zones, abstain instead of citing loosely related clauses.
        authorized_aligned = [
            item
            for item in authorized_pool
            if self._target_aligned(item.allowed_ops, item.well_zone, target_ops, target_zones)
        ]

        fusion_report = self.fuser.fuse_candidates(
            query_text=lex_res.normalized_text,
            corpus=authorized_pool,
            query_pressure_mpa=req_p,
            query_temp_degc=req_t,
            query_flow_m3h=req_q,
            query_zones=lex_res.inferred_zones,
            query_ops=lex_res.inferred_ops,
        )

        clause_ops = {
            item.clause_id: tuple(item.allowed_ops) for item in authorized_pool
        }
        primary_zone = lex_res.inferred_zones[0] if lex_res.inferred_zones else None
        primary_op = lex_res.inferred_ops[0] if lex_res.inferred_ops else None
        collab_ops = list(lex_res.inferred_ops[1:]) if len(lex_res.inferred_ops) > 1 else []

        if authorized_aligned:
            aligned_ids = {item.clause_id for item in authorized_aligned}
            aligned_hits = [h for h in fusion_report.hits if h.clause_id in aligned_ids]
            selected_ids, arbitration = self._arbitrate_slots(
                hits=aligned_hits,
                collab_source_hits=fusion_report.hits,
                clause_ops=clause_ops,
                primary_zone=primary_zone,
                primary_op=primary_op,
                collab_ops=collab_ops,
                max_items=self.checklist_max_items,
            )
            # Grounding evidence focuses on target-aligned clauses plus the
            # arbitrated collaborative picks; retrieval ranking itself is untouched.
            evidence_ids = [h.clause_id for h in aligned_hits]
            for cid in selected_ids:
                if cid not in evidence_ids:
                    evidence_ids.append(cid)
            hit_by_id = {h.clause_id: h for h in fusion_report.hits}
            evidence_pool = tuple(hit_by_id[cid] for cid in evidence_ids if cid in hit_by_id)
        else:
            selected_ids = []
            arbitration = {
                "primary_zone": primary_zone,
                "primary_op": primary_op,
                "collaborative_ops": collab_ops,
                "main_zone_min_slots": self.main_zone_min_slots,
                "collab_max_slots": self.collab_max_slots,
                "collab_cited_clause_ids": [],
                "yielded_clause_ids": [],
                "slot_denied_ops": [],
                "missing_basis_ops": collab_ops,
                "skipped": "NO_TARGET_ALIGNED_AUTHORIZED_CLAUSE",
            }
            evidence_pool = ()

        evidence_list = [
            SourceClauseEvidence(
                clause_id=hit.clause_id,
                sop_id=hit.sop_id,
                well_zone=hit.well_zone,
                title=str(clause_by_id[hit.clause_id].get("title", "")),
                body=str(clause_by_id[hit.clause_id].get("body", "")),
                pressure_limit_mpa=float(clause_by_id[hit.clause_id].get("pressure_limit_mpa", 0.0)),
                temp_limit_degc=float(clause_by_id[hit.clause_id].get("temp_limit_degc", 0.0)),
                flow_limit_m3h=float(clause_by_id[hit.clause_id].get("flow_limit_m3h", 0.0)),
                calibrated_logit=hit.calibrated_logit,
                matched_terms=hit.matched_terms,
                status=str(clause_by_id[hit.clause_id].get("status", "ACTIVE")).upper(),
                sop_family=str(clause_by_id[hit.clause_id].get("sop_family", "")),
                clause_slot=str(clause_by_id[hit.clause_id].get("clause_slot", "")),
                effective_start_utc=str(clause_by_id[hit.clause_id].get("effective_start_utc", "")),
                effective_end_utc=str(clause_by_id[hit.clause_id].get("effective_end_utc", "")),
                edition_id=edition.edition_id,
            )
            for hit in evidence_pool
        ]

        grounded = self.grounder.build_and_verify_checklist(
            query_text=lex_res.normalized_text,
            evidence_list=evidence_list,
            blocked_clause_ids=blocked_ids,
            requested_pressure_mpa=req_p,
            requested_temp_degc=req_t,
            requested_flow_m3h=req_q,
            max_items=self.checklist_max_items,
            selected_clause_ids=selected_ids if authorized_aligned else None,
        )

        # Distinguish "unauthorized" from "not found within authorized scope"
        # without exposing restricted clause identities or contents.
        if grounded.decision == "CHECKLIST_ISSUED":
            scope_notice = SCOPE_AUTHORIZED_MATCH
        elif restricted_relevant_ids:
            scope_notice = SCOPE_RESTRICTED_MATCH_EXISTS
        else:
            scope_notice = SCOPE_NO_MATCH_IN_AUTHORIZED_SCOPE

        pool_cover: dict[str, set[str]] = {}
        for item in authorized_pool:
            for op in item.allowed_ops:
                pool_cover.setdefault(op, set()).add(item.clause_id)
        restricted_cover: dict[str, set[str]] = {}
        for cid in restricted_relevant_ids:
            for op in clause_by_id[cid].get("allowed_ops", ()):
                restricted_cover.setdefault(str(op), set()).add(cid)
        cited_set = set(grounded.cited_clause_ids)
        op_basis: dict[str, str] = {}
        for op in lex_res.inferred_ops:
            if any(op in clause_ops.get(cid, ()) for cid in cited_set):
                op_basis[op] = OP_BASIS_CITED
            elif op in pool_cover:
                op_basis[op] = OP_BASIS_POOL_ONLY
            elif op in restricted_cover:
                op_basis[op] = OP_BASIS_RESTRICTED
            else:
                op_basis[op] = OP_BASIS_NOT_FOUND

        grounded = replace(
            grounded,
            scope_notice=scope_notice,
            restricted_match_count=len(restricted_relevant_ids),
            op_basis=op_basis,
        )

        zone_label = ",".join(lex_res.inferred_zones) if lex_res.inferred_zones else "MULTI_ZONE"
        visible_ids = (permitted_set & active_set) | blocked_ids
        response: dict[str, Any] = {
            "edition_version": edition.version_num,
            "edition_id": edition.edition_id,
            "config_hash": edition.config_hash,
            "request_fingerprint": fingerprint,
            "lexer": lex_res.to_dict(),
            "acl_prune": self._sanitize_acl_outcome(acl_outcome),
            "revision_dag": self._sanitize_revision_dag(rev_res, visible_ids),
            "fusion": fusion_report.to_dict(),
            "slot_arbitration": arbitration,
            "grounding": grounded.to_dict(),
            "idempotent_replay": False,
            "ledger_receipt": None,
        }

        if record_ledger:
            receipt = self.ledger.append_receipt(
                operator_id=principal.operator_id,
                well_zone=zone_label,
                config_hash=edition.config_hash,
                query_text=lex_res.raw_text,
                cited_clause_ids=grounded.cited_clause_ids,
                revoked_blocked_ids=sorted(blocked_ids),
                verdict=grounded.decision,
                payload={
                    "request_fingerprint": fingerprint,
                    "edition_version": edition.version_num,
                    "scope_notice": scope_notice,
                    # Deep-copy so the receipt snapshot never aliases the live
                    # response object (which gains the receipt itself below).
                    "response": copy.deepcopy(response),
                },
                request_fingerprint=fingerprint,
            )
            response["ledger_receipt"] = receipt.to_dict()

        return response

    def publish_edition(
        self,
        expected_version: int,
        edition_id: str,
        clauses: Sequence[dict[str, Any]],
        effective_start_utc: str,
        effective_end_utc: str,
        author: str,
        note: str = "",
    ) -> EditionMutationResult:
        """Publish a new SOP edition and invalidate downstream caches."""
        return self.vault.publish_edition(
            expected_version=expected_version,
            edition_id=edition_id,
            clauses=clauses,
            effective_start_utc=effective_start_utc,
            effective_end_utc=effective_end_utc,
            author=author,
            note=note,
        )

    def revoke_clause(
        self,
        expected_version: int,
        clause_id: str,
        author: str,
        reason: str = "Revoked",
    ) -> EditionMutationResult:
        """Revoke an SOP clause and advance edition version."""
        return self.vault.revoke_clause(
            expected_version=expected_version,
            clause_id=clause_id,
            author=author,
            reason=reason,
        )

    def rollback_edition(
        self,
        expected_version: int,
        target_version: int,
        author: str,
        note: str = "",
    ) -> EditionMutationResult:
        """Roll back to target_version and invalidate downstream caches."""
        return self.vault.rollback_to_version(
            expected_version=expected_version,
            target_version=target_version,
            author=author,
            note=note,
        )

    def evaluate_suite(self, cases_data: Sequence[dict[str, Any]]) -> EvalSuiteSummary:
        """Run offline RAG evaluation over a list of serialized EvalQueryCase objects."""
        cases = [EvalQueryCase.from_dict(c) for c in cases_data]
        edition = self.vault.get_active_edition()
        clause_status = {str(c["clause_id"]): str(c.get("status", "ACTIVE")).upper() for c in edition.clauses}
        clause_zone = {str(c["clause_id"]): str(c.get("well_zone", "")) for c in edition.clauses}

        def runner(case: EvalQueryCase) -> EvalCasePrediction:
            op = {
                "operator_id": case.operator_id,
                "allowed_zones": list(case.allowed_zones),
                "clearance_level": case.clearance_level,
                "certified_ops": list(case.certified_ops),
            }
            res = self.ask_checklist(op, case.turns, query_utc=case.query_utc, record_ledger=False)
            retrieved = [h["clause_id"] for h in res["fusion"]["hits"]]
            cited = list(res["grounding"]["cited_clause_ids"])
            items = res["grounding"]["checklist_items"]
            grounded_cnt = sum(1 for i in items if i["verdict"] == "GROUNDED")
            abstained = res["grounding"]["decision"] == "ABSTAIN_OOD"

            allowed_zones = set(case.allowed_zones)
            all_out = set(retrieved) | set(cited)
            acl_leaks = tuple(sorted(cid for cid in all_out if clause_zone.get(cid, "") not in allowed_zones))
            rev_leaks = tuple(
                sorted(
                    cid
                    for cid in all_out
                    if clause_status.get(cid, "ACTIVE") in {"REVOKED", "DEPRECATED", "SUPERSEDED"}
                )
            )
            return EvalCasePrediction(
                case_id=case.case_id,
                retrieved_clause_ids=tuple(retrieved),
                cited_clause_ids=tuple(cited),
                grounded_count=grounded_cnt,
                total_sentence_count=len(items),
                abstained_ood=abstained,
                acl_leak_ids=acl_leaks,
                revoked_leak_ids=rev_leaks,
            )

        return self.evaluator.evaluate_runner(cases, runner)

    def run_demo(self) -> dict[str, Any]:
        """Run end-to-end healthy workflow: query, publish, cache invalidation, rollback, eval."""
        op_east = self.seed_data["principals"][0]
        q_res = self.ask_checklist(
            operator_dict=op_east,
            turns=[
                {"turn_id": "t1", "raw_text": "RB-04 井东区回灌压裂泵压上限是多少？"},
                {"turn_id": "t2", "raw_text": "若排量 108 m3/h，允许压力 34.0 MPa 吗？"},
            ],
            query_utc="2026-06-15T08:00:00Z",
        )
        cur_ed = self.vault.get_active_edition()
        pub = self.publish_edition(
            expected_version=cur_ed.version_num,
            edition_id=f"ED-DEMO-V{cur_ed.version_num + 1}",
            clauses=cur_ed.clauses,
            effective_start_utc=cur_ed.effective_start_utc,
            effective_end_utc=cur_ed.effective_end_utc,
            author="demo_admin",
            note="Demo publish invalidation broadcast",
        )
        rb = self.rollback_edition(
            expected_version=pub.edition.version_num,
            target_version=cur_ed.version_num,
            author="demo_admin",
            note="Demo rollback verification",
        )
        eval_file = self.project_root / "sample_data" / "eval_queries_mixed.json"
        eval_payload = json.loads(eval_file.read_text(encoding="utf-8"))
        eval_summary = self.evaluate_suite(eval_payload["cases"])
        chain_check = self.ledger.verify_chain()

        return {
            "mode": "demo",
            "checklist_decision": q_res["grounding"]["decision"],
            "cited_clauses": q_res["grounding"]["cited_clause_ids"],
            "publish_invalidation": pub.invalidation_event.to_dict(),
            "rollback_version": rb.edition.version_num,
            "eval_summary": eval_summary.to_dict(),
            "ledger_verification": chain_check.to_dict(),
        }

    def run_degraded(self) -> dict[str, Any]:
        """Run dirty/degraded scenarios from sample_data to demonstrate resilience."""
        dirty_dialogs = json.loads(
            (self.project_root / "sample_data" / "well_dialogs_dirty.json").read_text(encoding="utf-8")
        )
        dirty_sops = json.loads(
            (self.project_root / "sample_data" / "well_sops_dirty.json").read_text(encoding="utf-8")
        )
        scenario_outputs = []
        for sc in dirty_dialogs["scenarios"]:
            res = self.ask_checklist(
                operator_dict=sc["operator"],
                turns=sc["turns"],
                query_utc=sc["query_utc"],
            )
            scenario_outputs.append(
                {
                    "scenario_id": sc["scenario_id"],
                    "decision": res["grounding"]["decision"],
                    "cited_clauses": res["grounding"]["cited_clause_ids"],
                    "warnings": res["grounding"]["parameter_warnings"],
                    "ood_reason": res["grounding"]["ood_assessment"]["reason_code"],
                    "revoked_blocked": [b["clause_id"] for b in res["revision_dag"]["blocked_clauses"]],
                }
            )

        cycle_nodes = [RevisionNode.from_dict(n) for n in dirty_sops["cyclic_revision_graph"]]
        cycle_res = self.rev_resolver.resolve_lineage(cycle_nodes, strict_acyclic=False)
        overlap_records = [ClauseAclRecord.from_dict(c) for c in dirty_sops["overlapping_acl_windows"]]
        overlap_res = self.acl_pruner.prune_clauses(
            principal=OperatorPrincipal("op_south_field_02", ("ZONE-SOUTH-FAULT",), 2, ("REINJECTION",)),
            records=overlap_records,
            query_utc="2026-06-12T00:00:00Z",
        )
        return {
            "mode": "degraded",
            "scenarios": scenario_outputs,
            "cycle_paths": [list(p) for p in cycle_res.cycle_paths],
            "overlap_conflicts": [c.to_dict() for c in overlap_res.overlap_conflicts],
        }
