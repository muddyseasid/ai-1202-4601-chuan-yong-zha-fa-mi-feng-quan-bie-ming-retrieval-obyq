import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from valvealias.gasket_lexicon.contracts import GasketParsedQuery
from valvealias.marine_spec_gate.contracts import GasketAccessGrant, GasketVisibilitySnapshot
from valvealias.marine_spec_gate.tolerance_guard import vlv_in_half_open
from valvealias.fit_ranker.contracts import GasketRankingPlan
from valvealias.requisition_audit.contracts import (
    VLV_AUTHZ_BLOCK_REASONS,
    VLV_GRANT_EXPIRED,
    VLV_GRANT_NOT_YET_ACTIVE,
    VLV_GRANT_REVOKED,
    VLV_RECEIPT_NOT_FOUND_REASON,
    VLV_RECEIPT_OWNER_MISMATCH,
    VLV_RECEIPT_VALID_REASON,
    VLV_STALE_EDITION_REASON,
    GasketEditionVector,
    GasketReceiptCheck,
    RequisitionSlip,
)
from valvealias.requisition_audit.slip_ledger import (
    vlv_atomic_write_json,
    vlv_build_receipt_id,
    vlv_compare_editions,
    vlv_compute_edition_digest,
)


class GasketStaleReceiptError(RuntimeError):
    def __init__(self, vlv_chk: GasketReceiptCheck) -> None:
        super().__init__(vlv_chk.vlv_block_reason)
        self.vlv_check = vlv_chk


class GasketReceiptAuthorizationError(RuntimeError):
    """核验人无权使用该回执（持有人不一致或授权过期/撤销），入口必须拒绝放行。"""

    def __init__(self, vlv_chk: GasketReceiptCheck) -> None:
        super().__init__(vlv_chk.vlv_block_reason)
        self.vlv_check = vlv_chk


def vlv_current_utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GasketAuditService:
    def __init__(self, vlv_conn: sqlite3.Connection) -> None:
        self._vlv_conn = vlv_conn

    def read_vlv_editions(self) -> GasketEditionVector:
        vlv_rows = self._vlv_conn.execute("SELECT vlv_domain_slot, vlv_generation FROM vlv_edition_ledger").fetchall()
        vlv_vals = {str(sl): int(gn) for sl, gn in vlv_rows}
        return GasketEditionVector(
            vlv_lex_g=vlv_vals.get("lexicon", 1),
            vlv_cat_g=vlv_vals.get("catalog", 1),
            vlv_res_g=vlv_vals.get("restriction", 1),
            vlv_tel_g=vlv_vals.get("telemetry", 1),
        )

    def read_vlv_grant(self, vlv_owner_id: str) -> Optional[GasketAccessGrant]:
        """读取操作员当前授权凭据（runtime_state 中的 vlv_grant:<user_id>）。"""
        if not vlv_owner_id:
            return None
        vlv_row = self._vlv_conn.execute(
            "SELECT vlv_state_json FROM vlv_runtime_state WHERE vlv_state_key = ?",
            (f"vlv_grant:{vlv_owner_id}",),
        ).fetchone()
        if vlv_row is None:
            return None
        vlv_d = json.loads(vlv_row[0])
        return GasketAccessGrant(
            vlv_user_id=str(vlv_d.get("user_id", vlv_owner_id)),
            vlv_tenant=str(vlv_d.get("tenant", "")),
            vlv_role=str(vlv_d.get("role", "")),
            vlv_win_start=str(vlv_d.get("win_start", "")),
            vlv_win_end=str(vlv_d.get("win_end", "")),
            vlv_revoked=bool(vlv_d.get("revoked", False)),
        )

    def issue_vlv_receipt(
        self,
        vlv_parsed: GasketParsedQuery,
        vlv_vis: GasketVisibilitySnapshot,
        vlv_plan: GasketRankingPlan,
        vlv_cat_gen: int,
        vlv_tel_gen: int,
        vlv_at: str,
        vlv_export: Optional[Path] = None,
        vlv_owner_id: str = "",
        vlv_grant: Optional[GasketAccessGrant] = None,
    ) -> RequisitionSlip:
        vlv_editions = GasketEditionVector(
            vlv_lex_g=vlv_parsed.vlv_lex_gen,
            vlv_cat_g=vlv_cat_gen,
            vlv_res_g=vlv_vis.vlv_rest_gen,
            vlv_tel_g=vlv_tel_gen,
        )
        vlv_iids = tuple(e.gasket_id for e in vlv_plan.vlv_entries)
        vlv_dig = vlv_compute_edition_digest(vlv_editions, vlv_iids, vlv_plan.vlv_outcome_code)
        vlv_owner = str(vlv_owner_id or "").strip()
        vlv_rid = vlv_build_receipt_id(vlv_at, vlv_parsed.gasket_query, vlv_dig, vlv_owner)
        vlv_grant_snapshot = vlv_grant.serialize_vlv_grant() if vlv_grant is not None else {}
        with self._vlv_conn:
            self._vlv_conn.execute(
                "INSERT OR REPLACE INTO vlv_issued_receipts "
                "(vlv_receipt_id, vlv_issued_at, vlv_query_text, vlv_outcome_code, vlv_editions_json, "
                "vlv_edition_digest, vlv_result_ids_json, vlv_feedback_cnt, vlv_owner_id, vlv_grant_snapshot_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE((SELECT vlv_feedback_cnt FROM vlv_issued_receipts WHERE vlv_receipt_id = ?), 0), ?, ?)",
                (
                    vlv_rid,
                    vlv_at,
                    vlv_parsed.gasket_query,
                    vlv_plan.vlv_outcome_code,
                    json.dumps(vlv_editions.serialize_vlv_editions(), sort_keys=True),
                    vlv_dig,
                    json.dumps(list(vlv_iids), ensure_ascii=False),
                    vlv_rid,
                    vlv_owner,
                    json.dumps(vlv_grant_snapshot, ensure_ascii=False, sort_keys=True),
                ),
            )
        vlv_slip = RequisitionSlip(
            vlv_receipt_id=vlv_rid,
            vlv_issued_at=vlv_at,
            vlv_query_text=vlv_parsed.gasket_query,
            vlv_outcome_code=vlv_plan.vlv_outcome_code,
            vlv_editions=vlv_editions,
            vlv_edition_digest=vlv_dig,
            vlv_item_ids=vlv_iids,
            vlv_feedback_cnt=0,
            vlv_owner_id=vlv_owner,
            vlv_grant_snapshot=vlv_grant_snapshot,
        )
        if vlv_export is not None:
            vlv_atomic_write_json(vlv_export, vlv_slip.serialize_vlv_receipt())
        return vlv_slip

    def load_vlv_receipt(self, vlv_receipt_id: str) -> Optional[RequisitionSlip]:
        vlv_row = self._vlv_conn.execute(
            "SELECT vlv_receipt_id, vlv_issued_at, vlv_query_text, vlv_outcome_code, vlv_editions_json, "
            "vlv_edition_digest, vlv_result_ids_json, vlv_feedback_cnt, vlv_owner_id, vlv_grant_snapshot_json "
            "FROM vlv_issued_receipts WHERE vlv_receipt_id = ?",
            (vlv_receipt_id,),
        ).fetchone()
        if vlv_row is None:
            return None
        vlv_ed = json.loads(vlv_row[4])
        return RequisitionSlip(
            vlv_receipt_id=vlv_row[0],
            vlv_issued_at=vlv_row[1],
            vlv_query_text=vlv_row[2],
            vlv_outcome_code=vlv_row[3],
            vlv_editions=GasketEditionVector(
                vlv_lex_g=int(vlv_ed["lexicon"]),
                vlv_cat_g=int(vlv_ed["catalog"]),
                vlv_res_g=int(vlv_ed["restriction"]),
                vlv_tel_g=int(vlv_ed["telemetry"]),
            ),
            vlv_edition_digest=vlv_row[5],
            vlv_item_ids=tuple(json.loads(vlv_row[6])),
            vlv_feedback_cnt=int(vlv_row[7]),
            vlv_owner_id=str(vlv_row[8] or ""),
            vlv_grant_snapshot=json.loads(vlv_row[9] or "{}"),
        )

    def _evaluate_vlv_authorization(
        self,
        vlv_slip: RequisitionSlip,
        vlv_actor_user_id: Optional[str],
        vlv_at: Optional[str],
    ) -> Dict[str, Any]:
        """核验持有人一致性与授权生命周期，返回授权裁决明细。"""
        vlv_owner = vlv_slip.vlv_owner_id or ""
        vlv_actor = str(vlv_actor_user_id or "").strip()
        vlv_checked_at = str(vlv_at or "").strip() or vlv_current_utc_iso()
        vlv_detail: Dict[str, Any] = {"checked_at": vlv_checked_at, "grant": None}

        if not vlv_owner:
            # 匿名/旧链路回执：不绑定持有人，保持既有版本核验语义。
            return {
                "reason": VLV_RECEIPT_VALID_REASON,
                "auth_code": "VLV_AUTH_ANONYMOUS",
                "detail": vlv_detail,
            }

        if not vlv_actor or vlv_actor != vlv_owner:
            return {
                "reason": VLV_RECEIPT_OWNER_MISMATCH,
                "auth_code": "VLV_AUTH_OWNER_MISMATCH",
                "detail": {
                    **vlv_detail,
                    "owner_id": vlv_owner,
                    "actor_id": vlv_actor,
                    "grant": vlv_slip.vlv_grant_snapshot or None,
                },
            }

        vlv_grant = self.read_vlv_grant(vlv_owner)
        vlv_detail["grant"] = vlv_grant.serialize_vlv_grant() if vlv_grant is not None else None
        if vlv_grant is None:
            # 授权台账中无记录时与检索侧语义一致：不额外制造拦截；
            # 撤销/过期一律以显式授权记录为准。
            return {
                "reason": VLV_RECEIPT_VALID_REASON,
                "auth_code": "VLV_AUTH_GRANT_IMPLICIT",
                "detail": vlv_detail,
            }
        if vlv_grant.vlv_revoked:
            return {
                "reason": VLV_GRANT_REVOKED,
                "auth_code": "VLV_AUTH_GRANT_REVOKED",
                "detail": vlv_detail,
            }
        if not vlv_in_half_open(vlv_checked_at, vlv_grant.vlv_win_start, vlv_grant.vlv_win_end):
            if vlv_checked_at < vlv_grant.vlv_win_start:
                vlv_reason = VLV_GRANT_NOT_YET_ACTIVE
                vlv_code = "VLV_AUTH_GRANT_NOT_YET_ACTIVE"
            else:
                vlv_reason = VLV_GRANT_EXPIRED
                vlv_code = "VLV_AUTH_GRANT_EXPIRED"
            return {"reason": vlv_reason, "auth_code": vlv_code, "detail": vlv_detail}

        return {
            "reason": VLV_RECEIPT_VALID_REASON,
            "auth_code": "VLV_AUTH_GRANT_VALID",
            "detail": vlv_detail,
        }

    def verify_vlv_receipt(
        self,
        vlv_receipt_id: str,
        vlv_actor_user_id: Optional[str] = None,
        vlv_at: Optional[str] = None,
    ) -> GasketReceiptCheck:
        vlv_slip = self.load_vlv_receipt(vlv_receipt_id)
        if vlv_slip is None:
            return GasketReceiptCheck(
                vlv_receipt_id=vlv_receipt_id,
                vlv_valid=False,
                vlv_block_reason=VLV_RECEIPT_NOT_FOUND_REASON,
                vlv_actor_id=str(vlv_actor_user_id or "").strip(),
                vlv_auth_code="VLV_AUTH_NOT_FOUND",
            )
        vlv_live = self.read_vlv_editions()
        vlv_ed_chk = vlv_compare_editions(vlv_receipt_id, vlv_slip.vlv_editions, vlv_live)
        vlv_auth = self._evaluate_vlv_authorization(vlv_slip, vlv_actor_user_id, vlv_at)
        vlv_owner = vlv_slip.vlv_owner_id or ""
        vlv_actor = str(vlv_actor_user_id or "").strip()

        # 授权/越权闸门优先于版本漂移：先证明“谁在核、授权是否仍有效”，
        # 再汇报四维世代一致性；两类拦截都携带完整对照明细。
        if vlv_auth["reason"] in VLV_AUTHZ_BLOCK_REASONS:
            return GasketReceiptCheck(
                vlv_receipt_id=vlv_receipt_id,
                vlv_valid=False,
                vlv_block_reason=vlv_auth["reason"],
                vlv_mismatched=vlv_ed_chk.vlv_mismatched,
                vlv_bound_ed=vlv_ed_chk.vlv_bound_ed,
                vlv_live_ed=vlv_ed_chk.vlv_live_ed,
                vlv_owner_id=vlv_owner,
                vlv_actor_id=vlv_actor,
                vlv_auth_code=vlv_auth["auth_code"],
                vlv_authorization=vlv_auth["detail"],
            )

        if not vlv_ed_chk.vlv_valid:
            return GasketReceiptCheck(
                vlv_receipt_id=vlv_receipt_id,
                vlv_valid=False,
                vlv_block_reason=VLV_STALE_EDITION_REASON,
                vlv_mismatched=vlv_ed_chk.vlv_mismatched,
                vlv_bound_ed=vlv_ed_chk.vlv_bound_ed,
                vlv_live_ed=vlv_ed_chk.vlv_live_ed,
                vlv_owner_id=vlv_owner,
                vlv_actor_id=vlv_actor,
                vlv_auth_code=vlv_auth["auth_code"],
                vlv_authorization=vlv_auth["detail"],
            )

        return GasketReceiptCheck(
            vlv_receipt_id=vlv_receipt_id,
            vlv_valid=True,
            vlv_block_reason=VLV_RECEIPT_VALID_REASON,
            vlv_mismatched=(),
            vlv_bound_ed=vlv_ed_chk.vlv_bound_ed,
            vlv_live_ed=vlv_ed_chk.vlv_live_ed,
            vlv_owner_id=vlv_owner,
            vlv_actor_id=vlv_actor,
            vlv_auth_code=vlv_auth["auth_code"],
            vlv_authorization=vlv_auth["detail"],
        )

    def submit_vlv_feedback(
        self,
        vlv_receipt_id: str,
        vlv_note: str,
        vlv_at: str,
        vlv_actor_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        vlv_chk = self.verify_vlv_receipt(vlv_receipt_id, vlv_actor_user_id, vlv_at)
        if not vlv_chk.vlv_valid:
            if vlv_chk.vlv_block_reason in VLV_AUTHZ_BLOCK_REASONS:
                raise GasketReceiptAuthorizationError(vlv_chk)
            raise GasketStaleReceiptError(vlv_chk)
        with self._vlv_conn:
            self._vlv_conn.execute(
                "UPDATE vlv_issued_receipts SET vlv_feedback_cnt = vlv_feedback_cnt + 1 WHERE vlv_receipt_id = ?",
                (vlv_receipt_id,),
            )
            self._vlv_conn.execute(
                "INSERT INTO vlv_runtime_state (vlv_state_key, vlv_state_json, vlv_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(vlv_state_key) DO UPDATE SET vlv_state_json=excluded.vlv_state_json, vlv_updated_at=excluded.vlv_updated_at",
                (f"vlv_fb:{vlv_receipt_id}", json.dumps({"note": vlv_note, "at": vlv_at}, ensure_ascii=False), vlv_at),
            )
        vlv_upd = self.load_vlv_receipt(vlv_receipt_id)
        return {
            "receipt_id": vlv_receipt_id,
            "accepted": True,
            "feedback_count": vlv_upd.vlv_feedback_cnt if vlv_upd else 1,
            "live_editions": vlv_chk.vlv_live_ed,
            "owner_id": vlv_chk.vlv_owner_id,
            "user_id": vlv_chk.vlv_owner_id,
        }
