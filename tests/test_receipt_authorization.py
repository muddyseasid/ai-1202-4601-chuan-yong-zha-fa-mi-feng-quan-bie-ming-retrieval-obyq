"""M7 回执授权生命周期与持有人绑定测试（题设新增闸门）。

业务规则：
- 回执凭授权签发并绑定持有人；两人查到同一份清单必须各领各的回执号；
- 核验入口校验持有人一致：拿别人的回执核验 = 越权，拒绝放行（403）；
- 授权被撤销或越过 [start, end) 窗口后，核验入口拒绝放行（403）；
- 匿名旧链路回执保持既有版本核验语义；反馈提交走同一闸门。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, Tuple

from valvealias.db_store import MarineWalLedger
from valvealias.seed_loader import load_vlv_baseline_seed
from valvealias.pipeline import GasketLookupPipeline
from valvealias.http_app import create_vlv_http_server
from valvealias.requisition_audit.service import GasketReceiptAuthorizationError

AT = "2026-12-02T10:00:00Z"
QUERY_BODY = {"text": "DN80 大闸皮圈 耐油", "at": AT, "zone": "燃油管系"}


class TestReceiptOwnershipAndGrantGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth_receipt.sqlite3"
        self.store = MarineWalLedger(self.db_path)
        load_vlv_baseline_seed(self.store.connection)
        self.pipe = GasketLookupPipeline(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _issue(self, user_id: str, query: str = "DN80 大闸皮圈 耐油") -> str:
        res = self.pipe.execute_vlv_query(query, at=AT, zone="燃油管系", user_id=user_id)
        self.assertEqual(res["receipt"]["owner_id"], user_id)
        return res["receipt"]["receipt_id"]

    def test_two_clerks_same_list_get_distinct_receipts(self) -> None:
        rid_a = self._issue("clerk-a")
        rid_b = self._issue("clerk-b")
        self.assertTrue(rid_a.startswith("REQ-"))
        self.assertTrue(rid_b.startswith("REQ-"))
        self.assertNotEqual(rid_a, rid_b)
        # 各自核验自己的回执放行。
        chk_a = self.pipe.verify_vlv_receipt(rid_a, user_id="clerk-a", at=AT)
        chk_b = self.pipe.verify_vlv_receipt(rid_b, user_id="clerk-b", at=AT)
        self.assertTrue(chk_a["valid"], chk_a)
        self.assertTrue(chk_b["valid"], chk_b)
        self.assertEqual(chk_a["reason_code"], "VLV_RECEIPT_VALID")
        self.assertEqual(chk_a["auth_code"], "VLV_AUTH_GRANT_VALID")

    def test_cross_user_receipt_verification_is_denied(self) -> None:
        rid_a = self._issue("clerk-a")
        # clerk-b 拿 clerk-a 的回执核验 -> 越权。
        chk = self.pipe.verify_vlv_receipt(rid_a, user_id="clerk-b", at=AT)
        self.assertFalse(chk["valid"])
        self.assertEqual(chk["reason_code"], "VLV_RECEIPT_OWNER_MISMATCH")
        self.assertEqual(chk["owner_id"], "clerk-a")
        self.assertEqual(chk["actor_id"], "clerk-b")
        # 不提供身份同样拒绝（无法证明持有权）。
        chk_anon = self.pipe.verify_vlv_receipt(rid_a, at=AT)
        self.assertFalse(chk_anon["valid"])
        self.assertEqual(chk_anon["reason_code"], "VLV_RECEIPT_OWNER_MISMATCH")
        # 陌生人同样拒绝。
        chk_stranger = self.pipe.verify_vlv_receipt(rid_a, user_id="intruder", at=AT)
        self.assertEqual(chk_stranger["reason_code"], "VLV_RECEIPT_OWNER_MISMATCH")

    def test_revoked_grant_blocks_verification(self) -> None:
        rid = self._issue("clerk-b")
        self.pipe.upsert_vlv_grant(
            {
                "user_id": "clerk-b",
                "tenant": "shipyard-1",
                "role": "spare_clerk",
                "win_start": "2026-01-01T00:00:00Z",
                "win_end": "2027-01-01T00:00:00Z",
                "revoked": True,
            },
            "2026-12-03T09:00:00Z",
        )
        chk = self.pipe.verify_vlv_receipt(rid, user_id="clerk-b", at="2026-12-03T10:00:00Z")
        self.assertFalse(chk["valid"])
        self.assertEqual(chk["reason_code"], "VLV_GRANT_REVOKED")
        self.assertEqual(chk["auth_code"], "VLV_AUTH_GRANT_REVOKED")

    def test_expired_grant_blocks_verification_with_half_open_boundary(self) -> None:
        user = "boundary-clerk"
        self.pipe.upsert_vlv_grant(
            {
                "user_id": user,
                "tenant": "shipyard-1",
                "role": "spare_clerk",
                "win_start": "2026-12-02T10:00:00Z",
                "win_end": "2026-12-02T12:00:00Z",
                "revoked": False,
            },
            AT,
        )
        # 在窗口起点签发（左闭，授权有效）。
        res = self.pipe.execute_vlv_query("DN80 大闸皮圈 耐油", at="2026-12-02T10:00:00Z",
                                          zone="燃油管系", user_id=user)
        rid = res["receipt"]["receipt_id"]
        self.assertEqual(res["outcome_code"], "VLV_OK")
        # 起点边界放行。
        chk_start = self.pipe.verify_vlv_receipt(rid, user_id=user, at="2026-12-02T10:00:00Z")
        self.assertTrue(chk_start["valid"], chk_start)
        # 终点边界 [start, end)：恰好 end 即过期拒绝。
        chk_end = self.pipe.verify_vlv_receipt(rid, user_id=user, at="2026-12-02T12:00:00Z")
        self.assertFalse(chk_end["valid"])
        self.assertEqual(chk_end["reason_code"], "VLV_GRANT_EXPIRED")
        # 窗口之前未生效。
        chk_before = self.pipe.verify_vlv_receipt(rid, user_id=user, at="2026-12-02T09:59:59Z")
        self.assertEqual(chk_before["reason_code"], "VLV_GRANT_NOT_YET_ACTIVE")

    def test_feedback_uses_same_authorization_gate(self) -> None:
        rid_a = self._issue("clerk-a")
        # 本人反馈成功。
        ok = self.pipe.submit_vlv_feedback(rid_a, "picked", AT, user_id="clerk-a")
        self.assertTrue(ok["accepted"])
        self.assertEqual(ok["feedback_count"], 1)
        # 他人反馈越权 -> 专用授权异常。
        with self.assertRaises(GasketReceiptAuthorizationError) as ctx:
            self.pipe.submit_vlv_feedback(rid_a, "forged", AT, user_id="clerk-b")
        self.assertEqual(ctx.exception.vlv_check.vlv_block_reason, "VLV_RECEIPT_OWNER_MISMATCH")
        # 授权撤销后本人反馈也被拒。
        rid_b = self._issue("clerk-b")
        self.pipe.upsert_vlv_grant(
            {"user_id": "clerk-b", "win_start": "2026-01-01T00:00:00Z",
             "win_end": "2027-01-01T00:00:00Z", "revoked": True},
            "2026-12-03T09:00:00Z",
        )
        with self.assertRaises(GasketReceiptAuthorizationError):
            self.pipe.submit_vlv_feedback(rid_b, "late", "2026-12-03T10:00:00Z", user_id="clerk-b")

    def test_legacy_ownerless_receipt_keeps_edition_only_verification(self) -> None:
        res = self.pipe.execute_vlv_query("DN80 大闸皮圈 耐油", at=AT, zone="燃油管系")
        rid = res["receipt"]["receipt_id"]
        self.assertEqual(res["receipt"]["owner_id"], "")
        chk = self.pipe.verify_vlv_receipt(rid)
        self.assertTrue(chk["valid"])
        fb = self.pipe.submit_vlv_feedback(rid, "ok", AT)
        self.assertTrue(fb["accepted"])

    def test_missing_receipt_still_not_found(self) -> None:
        chk = self.pipe.verify_vlv_receipt("REQ-DOES-NOT-EXIST", user_id="clerk-a")
        self.assertFalse(chk["valid"])
        self.assertEqual(chk["reason_code"], "VLV_RECEIPT_NOT_FOUND")


class TestReceiptAuthorizationHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth_http.sqlite3"
        self.store = MarineWalLedger(self.db_path)
        load_vlv_baseline_seed(self.store.connection)
        self.pipe = GasketLookupPipeline(self.store)
        self.server = create_vlv_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None,
              headers: Dict[str, str] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        hdrs = {"Content-Type": "application/json"} if data is not None else {}
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def _grant(self, user_id: str, revoked: bool = False,
               win_end: str = "2027-01-01T00:00:00Z") -> None:
        st, body = self._http(
            "POST",
            "/api/v1/grants",
            {"user_id": user_id, "tenant": "yard", "role": "spare_clerk",
             "win_start": "2026-01-01T00:00:00Z", "win_end": win_end,
             "revoked": revoked, "at": AT},
        )
        self.assertEqual(st, 200, body)

    def test_http_two_clerks_each_own_receipt_and_cross_use_403(self) -> None:
        self._grant("http-clerk-1")
        self._grant("http-clerk-2")
        st1, q1 = self._http("POST", "/api/v1/gaskets", {**QUERY_BODY, "user_id": "http-clerk-1"})
        st2, q2 = self._http("POST", "/api/v1/gaskets", {**QUERY_BODY, "user_id": "http-clerk-2"})
        self.assertEqual((st1, st2), (200, 200))
        rid1, rid2 = q1["receipt"]["receipt_id"], q2["receipt"]["receipt_id"]
        self.assertNotEqual(rid1, rid2)
        self.assertEqual(q1["receipt"]["owner_id"], "http-clerk-1")
        self.assertEqual(q2["receipt"]["owner_id"], "http-clerk-2")

        st_ok, v1 = self._http("GET", f"/api/v1/receipts/{rid1}?user_id=http-clerk-1&at={AT}")
        self.assertEqual(st_ok, 200, v1)
        self.assertTrue(v1["valid"])

        # 拿别人的回执核验 -> 403 越权。
        st_cross, vc = self._http("GET", f"/api/v1/receipts/{rid1}?user_id=http-clerk-2&at={AT}")
        self.assertEqual(st_cross, 403, vc)
        self.assertEqual(vc["reason_code"], "VLV_RECEIPT_OWNER_MISMATCH")

        # 不带身份 -> 403。
        st_noactor, vn = self._http("GET", f"/api/v1/receipts/{rid1}")
        self.assertEqual(st_noactor, 403, vn)
        self.assertEqual(vn["reason_code"], "VLV_RECEIPT_OWNER_MISMATCH")

        # 身份头兜底。
        st_hdr, vh = self._http("GET", f"/api/v1/receipts/{rid2}?at={AT}",
                                headers={"X-User-Id": "http-clerk-2"})
        self.assertEqual(st_hdr, 200, vh)
        self.assertTrue(vh["valid"])

        # 不存在的回执 -> 404。
        st_404, v404 = self._http("GET", "/api/v1/receipts/REQ-NOPE000000?user_id=http-clerk-1")
        self.assertEqual(st_404, 404)
        self.assertEqual(v404["reason_code"], "VLV_RECEIPT_NOT_FOUND")

    def test_http_revoked_and_expired_grant_rejects_gate(self) -> None:
        self._grant("http-clerk-rev")
        _, qr = self._http("POST", "/api/v1/gaskets", {**QUERY_BODY, "user_id": "http-clerk-rev"})
        rid = qr["receipt"]["receipt_id"]
        # 撤销授权。
        self._grant("http-clerk-rev", revoked=True)
        st, body = self._http("GET", f"/api/v1/receipts/{rid}?user_id=http-clerk-rev&at=2026-12-03T10:00:00Z")
        self.assertEqual(st, 403, body)
        self.assertEqual(body["reason_code"], "VLV_GRANT_REVOKED")

        # 过期授权（窗口终点已过）。
        self._grant("http-clerk-exp", win_end="2026-12-01T00:00:00Z")
        _, q2 = self._http("POST", "/api/v1/gaskets", {**QUERY_BODY, "user_id": "http-clerk-exp"})
        rid2 = q2["receipt"]["receipt_id"]
        st_exp, bexp = self._http("GET", f"/api/v1/receipts/{rid2}?user_id=http-clerk-exp&at=2026-12-03T10:00:00Z")
        self.assertEqual(st_exp, 403, bexp)
        self.assertEqual(bexp["reason_code"], "VLV_GRANT_EXPIRED")

    def test_http_feedback_cross_user_returns_403_owner_returns_200(self) -> None:
        self._grant("http-fb-a")
        self._grant("http-fb-b")
        _, qa = self._http("POST", "/api/v1/gaskets", {**QUERY_BODY, "user_id": "http-fb-a"})
        rid = qa["receipt"]["receipt_id"]
        st_forbidden, fb = self._http(
            "POST", f"/api/v1/receipts/{rid}/feedback",
            {"note": "take-others-slip", "at": AT, "user_id": "http-fb-b"},
        )
        self.assertEqual(st_forbidden, 403, fb)
        self.assertEqual(fb["reason_code"], "VLV_RECEIPT_OWNER_MISMATCH")
        st_ok, ok = self._http(
            "POST", f"/api/v1/receipts/{rid}/feedback",
            {"note": "picked", "at": AT, "user_id": "http-fb-a"},
        )
        self.assertEqual(st_ok, 200, ok)
        self.assertTrue(ok["accepted"])

    def test_http_grants_list_endpoint(self) -> None:
        self._grant("http-list-clerk")
        st, body = self._http("GET", "/api/v1/grants?user_id=http-list-clerk")
        self.assertEqual(st, 200, body)
        self.assertEqual(len(body["grants"]), 1)
        self.assertEqual(body["grants"][0]["user_id"], "http-list-clerk")


if __name__ == "__main__":
    unittest.main()
