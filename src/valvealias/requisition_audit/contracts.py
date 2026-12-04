from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


@dataclass(frozen=True)
class GasketEditionVector:
    vlv_lex_g: int
    vlv_cat_g: int
    vlv_res_g: int
    vlv_tel_g: int

    def serialize_vlv_editions(self) -> Dict[str, int]:
        return {
            "lexicon": self.vlv_lex_g,
            "catalog": self.vlv_cat_g,
            "restriction": self.vlv_res_g,
            "telemetry": self.vlv_tel_g,
        }


# 回执核验入口的授权类拦截原因（HTTP 层统一映射 403 Forbidden）。
VLV_RECEIPT_OWNER_MISMATCH = "VLV_RECEIPT_OWNER_MISMATCH"
VLV_GRANT_REVOKED = "VLV_GRANT_REVOKED"
VLV_GRANT_EXPIRED = "VLV_GRANT_EXPIRED"
VLV_GRANT_NOT_YET_ACTIVE = "VLV_GRANT_NOT_YET_ACTIVE"

VLV_AUTHZ_BLOCK_REASONS: Tuple[str, ...] = (
    VLV_RECEIPT_OWNER_MISMATCH,
    VLV_GRANT_REVOKED,
    VLV_GRANT_EXPIRED,
    VLV_GRANT_NOT_YET_ACTIVE,
)

VLV_RECEIPT_VALID_REASON = "VLV_RECEIPT_VALID"
VLV_RECEIPT_NOT_FOUND_REASON = "VLV_RECEIPT_NOT_FOUND"
VLV_STALE_EDITION_REASON = "VLV_STALE_EDITION_MISMATCH"


@dataclass(frozen=True)
class RequisitionSlip:
    vlv_receipt_id: str
    vlv_issued_at: str
    vlv_query_text: str
    vlv_outcome_code: str
    vlv_editions: GasketEditionVector
    vlv_edition_digest: str
    vlv_item_ids: Tuple[str, ...] = field(default_factory=tuple)
    vlv_feedback_cnt: int = 0
    vlv_owner_id: str = ""
    vlv_grant_snapshot: Dict[str, Any] = field(default_factory=dict)

    def serialize_vlv_receipt(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.vlv_receipt_id,
            "issued_at": self.vlv_issued_at,
            "query_text": self.vlv_query_text,
            "outcome_code": self.vlv_outcome_code,
            "editions": self.vlv_editions.serialize_vlv_editions(),
            "edition_digest": self.vlv_edition_digest,
            "item_ids": list(self.vlv_item_ids),
            "feedback_count": self.vlv_feedback_cnt,
            "owner_id": self.vlv_owner_id,
            "user_id": self.vlv_owner_id,
            "grant_snapshot": dict(self.vlv_grant_snapshot),
        }


@dataclass(frozen=True)
class GasketReceiptCheck:
    vlv_receipt_id: str
    vlv_valid: bool
    vlv_block_reason: str
    vlv_mismatched: Tuple[str, ...] = field(default_factory=tuple)
    vlv_bound_ed: Dict[str, int] = field(default_factory=dict)
    vlv_live_ed: Dict[str, int] = field(default_factory=dict)
    vlv_owner_id: str = ""
    vlv_actor_id: str = ""
    vlv_auth_code: str = "VLV_RECEIPT_AUTHORIZED"
    vlv_authorization: Dict[str, Any] = field(default_factory=dict)

    def serialize_vlv_check(self) -> Dict[str, Any]:
        return {
            "receipt_id": self.vlv_receipt_id,
            "valid": self.vlv_valid,
            "reason_code": self.vlv_block_reason,
            "mismatched_slots": list(self.vlv_mismatched),
            "bound_editions": dict(self.vlv_bound_ed),
            "live_editions": dict(self.vlv_live_ed),
            "owner_id": self.vlv_owner_id,
            "user_id": self.vlv_owner_id,
            "actor_id": self.vlv_actor_id,
            "actor_user_id": self.vlv_actor_id,
            "auth_code": self.vlv_auth_code,
            "authorization": dict(self.vlv_authorization),
        }
