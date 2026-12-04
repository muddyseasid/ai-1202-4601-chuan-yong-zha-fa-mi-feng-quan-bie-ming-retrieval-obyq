"""多轮会话上下文续查测试（题设：燃油管系 → 补口径 / 改查压载水系）。

覆盖：
- 前文仍适用的规格（口径槽位、经词典解析的材料规范词）补召回；
- 同用途线程内旧用途词降权为软上下文；
- 切换业务分区时旧用途/旧材料整组隔离，不得把本次合用的压载水件挤出清单；
- HTTP POST 携带 history 的端到端链路。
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
from valvealias.gasket_lexicon.service import GasketLexiconService
from valvealias.pipeline import GasketLookupPipeline
from valvealias.http_app import create_vlv_http_server


AT = "2026-12-02T10:00:00Z"
FUEL_HISTORY = ["DN80 大闸皮圈 耐油 燃油管系"]
FUEL_HISTORY_NO_ZONE = ["DN80 大闸皮圈 耐油"]
BALLAST_QUERY = "DN100 海水阀衬圈"


class TestDialogContextUnit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = MarineWalLedger(Path(self._tmp.name) / "dialog.sqlite3")
        load_vlv_baseline_seed(self.store.connection)
        self.lex = GasketLexiconService(self.store.connection)
        items = self._catalog_items()
        self.zones = tuple(sorted({str(it.hull_system) for it in items if it.hull_system}))
        self.zone_vocab: Dict[str, list] = {}
        for it in items:
            self.zone_vocab.setdefault(str(it.hull_system), []).extend(
                [it.gasket_title, it.gasket_code, *it.vlv_tags]
            )

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _catalog_items(self):
        from valvealias.seal_catalog.service import GasketCatalogService

        return GasketCatalogService(self.store.connection).list_vlv_items()

    def test_history_alias_resolved_into_carry_spec_terms(self) -> None:
        """只补口径 DN80 时，历史里的口语别名经现行词典解析为材料规范词并补入召回。"""
        parsed = self.lex.parse_vlv_request(
            "DN80",
            AT,
            ["大闸皮圈 耐油"],
            vlv_known_zones=self.zones,
            vlv_current_zone="燃油管系",
            vlv_zone_vocab=self.zone_vocab,
        )
        self.assertIn("dn80", parsed.vlv_terms)
        # 历史中的“大闸皮圈”按优先级解析为 L-01 氟橡胶阀座密封圈。
        self.assertIn("氟橡胶阀座密封圈", parsed.vlv_terms)
        dc = parsed.vlv_dialog_context
        self.assertFalse(dc["switched_system"])
        self.assertEqual(dc["effective_zone"], "燃油管系")
        self.assertIn("耐油", parsed.vlv_context_soft_terms)

    def test_missing_caliber_slot_inherited_from_history(self) -> None:
        """当前轮不含口径时，历史口径槽位补齐；当前轮给出新口径时以当前为准。"""
        inherited = self.lex.parse_vlv_request(
            "大闸皮圈",
            AT,
            ["DN80 耐油 燃油管系"],
            vlv_known_zones=self.zones,
            vlv_zone_vocab=self.zone_vocab,
        )
        self.assertIn("dn80", inherited.vlv_terms)
        overridden = self.lex.parse_vlv_request(
            "DN100",
            AT,
            FUEL_HISTORY,
            vlv_known_zones=self.zones,
            vlv_current_zone="燃油管系",
            vlv_zone_vocab=self.zone_vocab,
        )
        self.assertIn("dn100", overridden.vlv_terms)
        self.assertNotIn("dn80", overridden.vlv_terms)

    def test_switch_to_ballast_quarantines_old_fuel_usage(self) -> None:
        """显式改查压载水系：历史燃油用途/材料被隔离，不进主召回词与软词。"""
        parsed = self.lex.parse_vlv_request(
            BALLAST_QUERY,
            AT,
            FUEL_HISTORY_NO_ZONE,
            vlv_known_zones=self.zones,
            vlv_current_zone="压载水系",
            vlv_zone_vocab=self.zone_vocab,
        )
        dc = parsed.vlv_dialog_context
        self.assertTrue(dc["switched_system"], dc)
        self.assertEqual(dc["effective_zone"], "压载水系")
        self.assertNotIn("氟橡胶阀座密封圈", parsed.vlv_terms)
        self.assertNotIn("耐油", parsed.vlv_context_soft_terms)
        self.assertIn("耐油", dc["released_usage"])
        self.assertIn("氟橡胶阀座密封圈", dc["released_usage"])
        # 当前轮自己的压载水规范词仍在。
        self.assertIn("三元乙丙耐海水密封圈", parsed.vlv_terms)

    def test_text_only_switch_detects_new_zone_and_releases_old(self) -> None:
        """当前轮只写压载水词、不带 zone，也能识别换系并释放历史燃油分区。"""
        parsed = self.lex.parse_vlv_request(
            BALLAST_QUERY,
            AT,
            FUEL_HISTORY,
            vlv_known_zones=self.zones,
            vlv_zone_vocab=self.zone_vocab,
        )
        dc = parsed.vlv_dialog_context
        self.assertTrue(dc["switched_system"])
        self.assertEqual(dc["effective_zone"], "压载水系")
        self.assertIn("燃油管系", dc["released_usage"])
        self.assertEqual(parsed.vlv_context_soft_terms, ())


class TestDialogContextPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dialog_pipe.sqlite3"
        self.store = MarineWalLedger(self.db_path)
        load_vlv_baseline_seed(self.store.connection)
        self.pipe = GasketLookupPipeline(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_caliber_only_followup_recalls_fuel_substitute(self) -> None:
        """同线程只补口径：凭历史规范材料补召回，命中燃油 DN80 合用件 VLV-101。"""
        res = self.pipe.execute_vlv_query(
            "DN80",
            at=AT,
            zone="燃油管系",
            history=FUEL_HISTORY,
            user_id="clerk-a",
        )
        ids = [m["gasket_id"] for m in res["gasket_matches"]]
        self.assertIn("VLV-101", ids)
        self.assertEqual(res["query_analysis"]["dialog_context"]["switched_system"], False)

    def test_switch_to_ballast_keeps_current_fit_in_short_list(self) -> None:
        """换查压载水且清单截断到 3 条时，本次合用的 VLV-103 仍居首，旧燃油件不挤入。"""
        res = self.pipe.execute_vlv_query(
            BALLAST_QUERY,
            at=AT,
            zone="",
            limit=3,
            history=FUEL_HISTORY,
            user_id="clerk-a",
        )
        ids = [m["gasket_id"] for m in res["gasket_matches"]]
        self.assertIn("VLV-103", ids)
        self.assertEqual(ids[0], "VLV-103")
        self.assertNotIn("VLV-101", ids)
        dc = res["query_analysis"]["dialog_context"]
        self.assertTrue(dc["switched_system"])
        self.assertIn("燃油管系", dc["released_usage"])

    def test_explicit_ballast_zone_returns_only_ballast_fit(self) -> None:
        res = self.pipe.execute_vlv_query(
            BALLAST_QUERY,
            at=AT,
            zone="压载水系",
            limit=5,
            history=FUEL_HISTORY_NO_ZONE,
            user_id="clerk-a",
        )
        ids = [m["gasket_id"] for m in res["gasket_matches"]]
        self.assertEqual(ids, ["VLV-103"])
        self.assertTrue(res["query_analysis"]["dialog_context"]["switched_system"])

    def test_structured_history_turns_accepted(self) -> None:
        res = self.pipe.execute_vlv_query(
            BALLAST_QUERY,
            at=AT,
            zone="压载水系",
            history=[{"text": "DN80 大闸皮圈 耐油", "zone": "燃油管系"}],
            user_id="clerk-b",
        )
        self.assertEqual([m["gasket_id"] for m in res["gasket_matches"]], ["VLV-103"])
        self.assertTrue(res["query_analysis"]["dialog_context"]["switched_system"])


class TestDialogContextHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "dialog_http.sqlite3"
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

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_http_post_history_switch_scenario(self) -> None:
        st, qr = self._http(
            "POST",
            "/api/v1/gaskets",
            {
                "query": BALLAST_QUERY,
                "at": AT,
                "zone": "",
                "limit": 3,
                "user_id": "clerk-a",
                "history": FUEL_HISTORY,
            },
        )
        self.assertEqual(st, 200)
        ids = [m["gasket_id"] for m in qr["gasket_matches"]]
        self.assertEqual(ids[0], "VLV-103")
        self.assertTrue(qr["query_analysis"]["dialog_context"]["switched_system"])
        self.assertEqual(qr["receipt"]["owner_id"], "clerk-a")


if __name__ == "__main__":
    unittest.main()
