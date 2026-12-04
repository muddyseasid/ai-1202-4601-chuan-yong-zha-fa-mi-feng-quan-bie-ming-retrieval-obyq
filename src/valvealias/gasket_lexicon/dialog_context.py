"""多轮会话上下文合并（TRAP-56）。

业务场景：备件员刚查过燃油管系密封圈，下一轮可能：

1. 只补一个口径（如仅输入 ``DN80`` / ``DN100``）——上一轮仍适用的规格
   （口径 DN、压力 PN、经现行词典解析的密封件材料/类型）必须补入召回；
2. 改查压载水系——当前轮明确切换业务分区后，旧用途（燃油管系 / 耐油 /
   燃油级材料）只能作为被隔离的历史信号，绝不能变成硬过滤或高分权重把
   本次合用的压载水件挤出代用清单。

设计原则：

- 规格维度（DN/PN）按槽位继承：当前轮显式给出的值覆盖旧值，未给出的
  槽位才从历史补召回；
- 材料/类型规范词只在同一用途线程内继承（船用密封材料与管系用途强相关，
  如燃油耐油 FKM 与压载水耐海水 EPDM 不可混继承）；
- 用途/分区词在同线程内降权为软上下文，在换系时整组释放（quarantine）；
- 本模块只产出词项与轨迹，不直接访问数据库、不做硬过滤。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Sequence, Tuple

from valvealias.gasket_lexicon.alias_spans import (
    vlv_project_nfkc_offsets,
    vlv_rewrite_with_spans,
)
from valvealias.gasket_lexicon.contracts import GasketTermRule

# 口径：DN80 / DN 80 / ＤＮ８０（NFKC 归一后命中），兼容前导零。
_VLV_CALIBER_RE = re.compile(r"dn\s?0*(\d{2,4})")
# 公称压力：PN16 / PN 25。
_VLV_PRESSURE_RE = re.compile(r"pn\s?0*(\d{1,3})")

# 管系/用途关键词 -> 规范 hull_system 提示。顺序按长度优先，长词先匹配。
_VLV_ZONE_HINTS: Tuple[Tuple[str, str], ...] = (
    ("压载水系", "压载水系"),
    ("压载水", "压载水系"),
    ("压载", "压载水系"),
    ("燃油管系", "燃油管系"),
    ("燃油", "燃油管系"),
    ("燃料油", "燃油管系"),
    ("蒸汽管系", "蒸汽管系"),
    ("蒸汽", "蒸汽管系"),
    ("滑油管系", "滑油管系"),
    ("润滑油", "滑油管系"),
    ("滑油", "滑油管系"),
    ("消防管系", "消防管系"),
    ("消防", "消防管系"),
    ("海水", "压载水系"),
    ("淡水", "淡水管系"),
    ("污水", "污水管系"),
    ("舱底水", "舱底水管系"),
    ("舱底", "舱底水管系"),
    ("锅炉", "锅炉管系"),
    ("冷却水", "冷却水管系"),
    ("冷却", "冷却水管系"),
)

# 管系用途/工况属性词：属于“旧用途”信号，换系时必须隔离。
_VLV_USAGE_KEYWORDS: Tuple[str, ...] = (
    "耐油",
    "耐海水",
    "耐蚀",
    "耐腐蚀",
    "耐高温",
    "高温",
    "低摩擦",
    "重载",
    "耐磨",
    "耐温",
    "高压",
    "食品级",
    "海水",
)


def vlv_normalize_context_text(vlv_text: Any) -> str:
    """复用词典 NFKC 投影，把全角/组合字符归一为小写可匹配文本。"""
    _spans, vlv_norm, _chars = vlv_project_nfkc_offsets(str(vlv_text or ""))
    return vlv_norm


def vlv_extract_caliber_slots(vlv_text: str) -> Tuple[str, ...]:
    vlv_norm = vlv_normalize_context_text(vlv_text)
    return tuple(sorted({f"dn{vlv_m}" for vlv_m in _VLV_CALIBER_RE.findall(vlv_norm)}))


def vlv_extract_pressure_slots(vlv_text: str) -> Tuple[str, ...]:
    vlv_norm = vlv_normalize_context_text(vlv_text)
    return tuple(sorted({f"pn{vlv_m}" for vlv_m in _VLV_PRESSURE_RE.findall(vlv_norm)}))


def vlv_detect_zone_hint(
    vlv_text: Any,
    vlv_known_zones: Sequence[str] = (),
) -> Tuple[str, str]:
    """从文本中识别业务分区，返回 ``(规范分区名, 命中来源)``；未命中返回 ``("", "")``。

    优先匹配目录中真实存在的 hull_system 全名；其次使用领域关键词提示，
    且提示目标必须在当前目录分区集合内（目录为空时允许提示名透传）。
    """
    vlv_raw = str(vlv_text or "")
    vlv_norm = vlv_normalize_context_text(vlv_raw)
    vlv_zones = tuple(str(z).strip() for z in vlv_known_zones if str(z).strip())

    for vlv_zone in sorted(vlv_zones, key=len, reverse=True):
        if vlv_zone in vlv_raw or vlv_normalize_context_text(vlv_zone) in vlv_norm:
            return vlv_zone, "zone_name"

    for vlv_kw, vlv_target in _VLV_ZONE_HINTS:
        if vlv_kw in vlv_raw or vlv_normalize_context_text(vlv_kw) in vlv_norm:
            if not vlv_zones or vlv_target in vlv_zones:
                return vlv_target, f"keyword:{vlv_kw}"
    return "", ""


def vlv_detect_usage_keywords(vlv_text: Any) -> Tuple[str, ...]:
    """识别用途/工况属性词（保持出现顺序、去重）。"""
    vlv_raw = str(vlv_text or "")
    vlv_hits: List[str] = []
    for vlv_kw in _VLV_USAGE_KEYWORDS:
        if vlv_kw in vlv_raw and vlv_kw not in vlv_hits:
            vlv_hits.append(vlv_kw)
    return tuple(vlv_hits)


def vlv_history_hint_text(vlv_hint: Any) -> Tuple[str, str]:
    """把历史条目归一为 ``(查询文本, 显式分区)``；兼容字符串与结构化轮次。"""
    if isinstance(vlv_hint, dict):
        vlv_text = str(
            vlv_hint.get("text")
            or vlv_hint.get("query")
            or vlv_hint.get("utterance")
            or vlv_hint.get("query_text")
            or ""
        )
        vlv_zone = str(
            vlv_hint.get("zone")
            or vlv_hint.get("hull_system")
            or vlv_hint.get("system")
            or ""
        ).strip()
        return vlv_text, vlv_zone
    return str(vlv_hint or ""), ""


@dataclass(frozen=True)
class VlvDialogContext:
    """多轮上下文合并结果，供词典服务与召回通道消费并序列化观测。"""

    vlv_primary_extra_terms: Tuple[str, ...] = field(default_factory=tuple)
    vlv_soft_terms: Tuple[str, ...] = field(default_factory=tuple)
    vlv_carryover_hints: Tuple[str, ...] = field(default_factory=tuple)
    vlv_inherited_zone: str = ""
    vlv_effective_zone: str = ""
    vlv_switched_system: bool = False
    vlv_released_usage: Tuple[str, ...] = field(default_factory=tuple)
    vlv_history_turns: int = 0
    vlv_slots: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    vlv_trace: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_vlv_dialog(self) -> Dict[str, Any]:
        return {
            "history_turns": self.vlv_history_turns,
            "switched_system": self.vlv_switched_system,
            "inherited_zone": self.vlv_inherited_zone,
            "effective_zone": self.vlv_effective_zone,
            "inherited_spec_terms": list(self.vlv_primary_extra_terms),
            "carried_usage_terms": list(self.vlv_soft_terms),
            "released_usage": list(self.vlv_released_usage),
            "carryover_hints": list(self.vlv_carryover_hints),
            "slots": {k: list(v) for k, v in self.vlv_slots.items()},
            "trace": list(self.vlv_trace),
        }


def _vlv_append_unique(vlv_bucket: List[str], vlv_values: Sequence[str]) -> None:
    for vlv_val in vlv_values:
        vlv_clean = str(vlv_val).strip()
        if vlv_clean and vlv_clean not in vlv_bucket:
            vlv_bucket.append(vlv_clean)


def vlv_build_dialog_context(
    vlv_current_query: str,
    vlv_current_rule_terms: Sequence[str],
    vlv_history: Sequence[Any],
    vlv_active_map: Dict[str, GasketTermRule],
    vlv_known_zones: Sequence[str] = (),
    vlv_current_zone: str = "",
    vlv_zone_vocab: Optional[Dict[str, Sequence[str]]] = None,
) -> VlvDialogContext:
    """按槽位继承 + 用途隔离策略构造对话上下文。

    参数
    ----
    vlv_current_query:
        当前轮原始查询文本。
    vlv_current_rule_terms:
        当前轮经词典规则改写得到的规范词（span.rewritten），用于去重。
    vlv_history:
        历史轮次，元素为查询字符串或 ``{"text": ..., "zone": ...}`` 结构。
    vlv_active_map:
        评估时点生效的词典别名 -> 最优规则映射。
    vlv_known_zones:
        当前目录中实际存在的 hull_system 集合。
    vlv_current_zone:
        当前请求显式携带的业务分区（优先级最高）。
    vlv_zone_vocab:
        目录分区 -> 该分区件的标题/料号/标签等原文信号，用于数据驱动地
        识别“历史用途词与当前分区不相容”的换系情形。
    """
    vlv_hints = [vlv_h for vlv_h in (vlv_history or ()) if vlv_h is not None and str(vlv_h).strip() != ""]
    vlv_turns: List[Tuple[str, str]] = [vlv_history_hint_text(h) for h in vlv_hints]
    vlv_carry_hints: Tuple[str, ...] = tuple(t for t, _z in vlv_turns if t.strip())

    vlv_cur_cal = vlv_extract_caliber_slots(vlv_current_query)
    vlv_cur_pn = vlv_extract_pressure_slots(vlv_current_query)
    vlv_cur_zone_explicit = str(vlv_current_zone or "").strip()
    vlv_cur_zone_text, _vlv_cur_zone_src = vlv_detect_zone_hint(vlv_current_query, vlv_known_zones)
    vlv_cur_zone = vlv_cur_zone_explicit or vlv_cur_zone_text
    vlv_cur_usage = vlv_detect_usage_keywords(vlv_current_query)
    vlv_current_rule_set = {str(t).strip() for t in vlv_current_rule_terms if str(t).strip()}

    vlv_hist_cal: List[str] = []
    vlv_hist_pn: List[str] = []
    vlv_hist_usage: List[str] = []
    vlv_hist_material: List[str] = []
    vlv_hist_material_full: List[str] = []
    vlv_hist_zones: List[str] = []
    vlv_hist_zone_explicit: List[str] = []

    for vlv_turn_text, vlv_turn_zone in vlv_turns:
        _vlv_append_unique(vlv_hist_cal, vlv_extract_caliber_slots(vlv_turn_text))
        _vlv_append_unique(vlv_hist_pn, vlv_extract_pressure_slots(vlv_turn_text))
        _vlv_append_unique(vlv_hist_usage, vlv_detect_usage_keywords(vlv_turn_text))
        vlv_h_zone, _ = vlv_detect_zone_hint(vlv_turn_text, vlv_known_zones)
        if vlv_h_zone:
            _vlv_append_unique(vlv_hist_zones, [vlv_h_zone])
        if vlv_turn_zone:
            _vlv_append_unique(vlv_hist_zone_explicit, [vlv_turn_zone])
        # 历史文本同样走现行词典改写，把口语别名解析为规范材料/类型词。
        _n, _r, vlv_spans, _exp = vlv_rewrite_with_spans(vlv_turn_text, vlv_active_map)
        for vlv_sp in vlv_spans:
            if vlv_sp.vlv_rule_id and vlv_sp.vlv_rewritten:
                vlv_rw = vlv_sp.vlv_rewritten.strip()
                _vlv_append_unique(vlv_hist_material_full, [vlv_rw])
                _vlv_append_unique(vlv_hist_material, [vlv_rw])
                for vlv_word in vlv_rw.split():
                    _vlv_append_unique(vlv_hist_material, [vlv_word])

    # 最新一轮的分区代表历史用途线程（结构化显式分区优先于文本识别）。
    vlv_hist_zone = vlv_hist_zone_explicit[-1] if vlv_hist_zone_explicit else (
        vlv_hist_zones[-1] if vlv_hist_zones else ""
    )

    vlv_switched = bool(vlv_cur_zone and vlv_hist_zone and vlv_cur_zone != vlv_hist_zone)
    # 当前轮没有显式分区、但文本里出现了与历史不同的新管系关键词，也算换系。
    if not vlv_switched and not vlv_cur_zone_explicit:
        vlv_cur_text_zone = vlv_cur_zone_text
        if vlv_cur_text_zone and vlv_hist_zone and vlv_cur_text_zone != vlv_hist_zone:
            vlv_switched = True
            vlv_cur_zone = vlv_cur_text_zone

    # 数据驱动的用途冲突：历史用途/材料词只在“别的分区词表”中出现、却与
    # 当前分区词表无亲和时，说明用户已改查新管系（即使历史文本没写分区名）。
    vlv_vocab_switch = False
    vlv_conflict_signals: List[str] = []
    if not vlv_switched and vlv_cur_zone and vlv_zone_vocab:
        vlv_zone_blobs: Dict[str, str] = {
            str(z): vlv_normalize_context_text(" ".join(str(s) for s in sigs))
            for z, sigs in vlv_zone_vocab.items()
        }
        vlv_cur_blob = vlv_zone_blobs.get(vlv_cur_zone, "")
        for vlv_sig in [*vlv_hist_usage, *vlv_hist_material_full]:
            vlv_sig_norm = vlv_normalize_context_text(vlv_sig)
            if not vlv_sig_norm:
                continue
            vlv_affinity = [
                z for z, blob in vlv_zone_blobs.items() if vlv_sig_norm in blob
            ]
            if vlv_affinity and vlv_cur_zone not in vlv_affinity and any(z != vlv_cur_zone for z in vlv_affinity):
                vlv_vocab_switch = True
                _vlv_append_unique(vlv_conflict_signals, [vlv_sig])
        if vlv_vocab_switch:
            vlv_switched = True

    vlv_trace: List[str] = ["vlv:dialog_context_built"]
    vlv_primary_extra: List[str] = []
    vlv_soft: List[str] = []
    vlv_released: List[str] = []

    if vlv_switched:
        vlv_trace.append("vlv:usage_switch_quarantine_old_context")
        if vlv_vocab_switch:
            vlv_trace.append("vlv:usage_vocab_conflict_detected")
        # 换系：旧分区、旧用途词与旧系统绑定材料全部隔离，不进主召回、不做过滤。
        _vlv_append_unique(vlv_released, [vlv_hist_zone])
        _vlv_append_unique(vlv_released, vlv_hist_usage)
        _vlv_append_unique(vlv_released, [m for m in vlv_hist_material_full if m not in vlv_current_rule_set])
        _vlv_append_unique(vlv_released, vlv_conflict_signals)
        # 仅中性物理规格（DN/PN）在当前轮未显式给出时仍可补召回。
        if not vlv_cur_cal:
            _vlv_append_unique(vlv_primary_extra, vlv_hist_cal)
        if not vlv_cur_pn:
            _vlv_append_unique(vlv_primary_extra, vlv_hist_pn)
    else:
        vlv_trace.append("vlv:same_usage_thread_carry_specs")
        # 同线程：当前轮缺失的口径/压力槽位由历史补齐。
        if not vlv_cur_cal:
            _vlv_append_unique(vlv_primary_extra, vlv_hist_cal)
        if not vlv_cur_pn:
            _vlv_append_unique(vlv_primary_extra, vlv_hist_pn)
        # 同线程的材料/类型规范词仍适用，经词典解析后补入主召回。
        for vlv_mat in vlv_hist_material:
            if vlv_mat not in vlv_current_rule_set:
                _vlv_append_unique(vlv_primary_extra, [vlv_mat])
        # 旧用途/工况词降权为软上下文，只做加分，不参与硬过滤。
        _vlv_append_unique(vlv_soft, vlv_hist_usage)
        if vlv_hist_zone and vlv_hist_zone not in vlv_cur_zone:
            # 分区名本身也作为软词（其字二元组可能命中标签/描述），但过滤由
            # effective_zone 单独承载，避免词项渠道越权。
            _vlv_append_unique(vlv_soft, [vlv_hist_zone])

    vlv_effective_zone = vlv_cur_zone
    if not vlv_effective_zone and not vlv_switched and vlv_hist_zone:
        vlv_effective_zone = vlv_hist_zone
        vlv_trace.append("vlv:inherited_zone_as_current_filter")

    vlv_slots: Dict[str, Tuple[str, ...]] = {
        "current_caliber": vlv_cur_cal,
        "current_pressure": vlv_cur_pn,
        "current_system": (vlv_cur_zone,) if vlv_cur_zone else (),
        "history_caliber": tuple(vlv_hist_cal),
        "history_pressure": tuple(vlv_hist_pn),
        "history_system": tuple(dict.fromkeys([*vlv_hist_zones, *vlv_hist_zone_explicit])),
        "history_usage": tuple(vlv_hist_usage),
        "history_material": tuple(vlv_hist_material_full),
        "vocab_conflict_signals": tuple(vlv_conflict_signals),
    }

    return VlvDialogContext(
        vlv_primary_extra_terms=tuple(vlv_primary_extra),
        vlv_soft_terms=tuple(vlv_soft),
        vlv_carryover_hints=vlv_carry_hints,
        vlv_inherited_zone=vlv_hist_zone if (not vlv_cur_zone_explicit and not vlv_cur_zone_text) else "",
        vlv_effective_zone=vlv_effective_zone,
        vlv_switched_system=vlv_switched,
        vlv_released_usage=tuple(dict.fromkeys(vlv_released)),
        vlv_history_turns=len(vlv_turns),
        vlv_slots=vlv_slots,
        vlv_trace=tuple(vlv_trace),
    )
