"""Chat 点踩出口：类别+内容必填 → 提交即分流成待办（2026-12-04 用户口径）。

用户拍板：聊天里的词/指标/维度、口述纠正**不再自动采集**（否则什么"垃圾话"都会
进进化中心），改由用户点踩时主动提单。于是这个接口就是唯一提单口，本文件锁七件事：

1. 类别必填：缺类别 400（不落一行审核人无法行动的反馈）；
2. 内容必填：类别有了但内容/期望业务名都空 → 400；
3. 点赞不校验归因，也不把归因写进库（脏信号会被归纳作业读到）；
4. 缺指标/缺维度 → 语义待办候选，响应回 ticket 让用户知道去哪看；
5. 结果不对/没理解/数据不全 → 知识待补提议；
6. 待办生成失败不吞：反馈仍落库，响应带 warning（不许静默成"已受理"）；
7. 同一消息重复提交（内容未变）→ duplicate，不再重复生成待办。
"""
import pytest
from fastapi import HTTPException

from backend.modules.catalog.services import evolution_service
from backend.modules.mind.api.chat import (
    FeedbackRequest, save_message_feedback, withdraw_message_feedback,
)


class _Db:
    """内存桩：只记录"落没落库、落了几行、SQL 长什么样"。"""

    def __init__(self):
        self.writes: list[tuple[str, tuple]] = []
        self.row: dict | None = None

    def execute_write(self, sql, params=None):
        self.writes.append((sql, tuple(params or ())))
        return 1

    def execute_query(self, sql, params=None, fetchone=False):
        return self.row


@pytest.fixture
def db(monkeypatch):
    stub = _Db()
    monkeypatch.setattr("backend.common.db.execute_write", stub.execute_write)
    monkeypatch.setattr("backend.common.db.execute_query", stub.execute_query)
    return stub


def _feed(**kw):
    return save_message_feedback(FeedbackRequest(**kw), {"user_id": 23})


# ── 1/2/3：入参门槛 ──────────────────────────────────────────────


def test_category_is_required_and_rejects_before_write(db):
    with pytest.raises(HTTPException) as exc:
        _feed(satisfied=False, reason="金额算错了")
    assert exc.value.status_code == 400
    assert "类别" in exc.value.detail
    # 校验必须发生在落库之前：否则库里留一行没人能处置的反馈
    assert db.writes == []


def test_content_is_required(db):
    with pytest.raises(HTTPException) as exc:
        _feed(satisfied=False, dissatisfaction_reason="wrong_answer", reason="   ")
    assert exc.value.status_code == 400
    assert "内容" in exc.value.detail
    assert db.writes == []


def test_expected_business_ref_alone_satisfies_content(db, monkeypatch):
    """缺指标时"期望的业务名"本身就是可行动的内容（不必再写字）。"""
    db.row = {"id": 5, "digest_status": "new"}
    monkeypatch.setattr(evolution_service, "ingest_feedback",
                        lambda fid: {"action": "candidate", "label": "案例数量"})

    out = _feed(satisfied=False, dissatisfaction_reason="missing_metric",
                expected_ref="案例数量")
    assert len(db.writes) == 1
    assert out["ticket"]["action"] == "candidate"


def test_upvote_needs_no_category_and_drops_attribution(db):
    out = _feed(satisfied=True, dissatisfaction_reason="wrong_answer", reason="随便写写")
    assert out["ok"] is True
    assert out["ticket"]["action"] == "none"
    sql, params = db.writes[0]
    # 参数顺序：(trace, conv, uuid, user, ws, satisfied, expected_table, ref, reason, content, tags)
    assert params[5] == 1
    assert params[7] == "" and params[8] == "" and params[9] == "", "点赞不得携带脏归因"


# ── 4/5：按类别分流 ─────────────────────────────────────────────


def test_missing_metric_becomes_semantic_ticket(db, monkeypatch):
    db.row = {"id": 5, "digest_status": "new"}
    seen = {}

    def fake_ingest(fid):
        seen["fid"] = fid
        return {"action": "candidate", "label": "案例数量"}

    monkeypatch.setattr(evolution_service, "ingest_feedback", fake_ingest)

    out = _feed(satisfied=False, dissatisfaction_reason="missing_metric",
                expected_ref="案例数量", reason="想要案例数量")
    assert seen["fid"] == 5
    assert out["ticket"] == {"action": "candidate", "label": "案例数量"}
    assert "warning" not in out


def test_wrong_answer_becomes_knowledge_ticket(db, monkeypatch):
    db.row = {"id": 9, "digest_status": "new"}
    monkeypatch.setattr(evolution_service, "ingest_feedback",
                        lambda fid: {"action": "proposal", "label": "返利口径说明"})

    out = _feed(satisfied=False, dissatisfaction_reason="wrong_answer",
                reason="退货应冲减当月返利")
    assert out["ticket"]["action"] == "proposal"
    assert out["ticket"]["label"] == "返利口径说明"


# ── 6/7：失败与重复都要显式 ────────────────────────────────────


def test_ticket_failure_is_surfaced_not_swallowed(db, monkeypatch):
    db.row = {"id": 11, "digest_status": "new"}

    def boom(fid):
        raise RuntimeError("候选表写入超时")

    monkeypatch.setattr(evolution_service, "ingest_feedback", boom)

    out = _feed(satisfied=False, dissatisfaction_reason="missing_dimension",
                reason="缺渠道维度")
    assert out["ok"] is True
    assert len(db.writes) == 1, "反馈本身必须已保存（可经补录作业补上待办）"
    assert "生成待办失败" in out["warning"]
    assert "候选表写入超时" in out["warning"]


def test_repeat_submit_does_not_create_second_ticket(db, monkeypatch):
    # digest_status 已是 consumed → 同一消息再次提交（内容未变）不再建待办
    db.row = {"id": 5, "digest_status": "consumed"}
    called = []
    monkeypatch.setattr(evolution_service, "ingest_feedback",
                        lambda fid: called.append(fid) or {"action": "candidate", "label": ""})

    out = _feed(satisfied=False, dissatisfaction_reason="missing_metric",
                reason="想要案例数量")
    assert called == []
    assert out["ticket"]["action"] == "duplicate"


def test_upsert_keeps_digest_status_when_content_unchanged(db, monkeypatch):
    """幂等真源在 SQL：内容三列未变时保留原 digest_status（否则重试会重复建待办）。"""
    db.row = {"id": 5, "digest_status": "consumed"}
    monkeypatch.setattr(evolution_service, "ingest_feedback",
                        lambda fid: {"action": "duplicate", "label": ""})

    _feed(satisfied=False, dissatisfaction_reason="missing_metric", reason="案例数量")
    sql = db.writes[0][0]
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "IF(VALUES(reason) <=> reason" in sql
    assert "digest_status, 'new')," in sql


# ── 8 ／9：赞踩可撤回、可改判（不是一次性死标注）─────────────────


def _patch_old_row(db, monkeypatch, row):
    """旧行查询与 ingest 水位查询共用 execute_query：按 SQL 分发返回值。"""
    def execute_query(sql, params=None, fetchone=False):
        if "SELECT id, satisfied, dissatisfaction_reason" in sql:
            return row
        return db.row
    monkeypatch.setattr("backend.common.db.execute_query", execute_query)


def test_withdraw_deletes_row_and_voids_pending_tickets(db, monkeypatch):
    calls = []
    monkeypatch.setattr(evolution_service, "withdraw_feedback_signals",
                        lambda mid, note="": calls.append(mid) or {
                            "proposals_withdrawn": 1, "candidates_removed": 1,
                            "candidates_decayed": 0, "already_handled": 0})
    db.row = {"id": 9, "user_id": 23, "satisfied": 0}

    out = withdraw_message_feedback("m-1", {"user_id": 23})
    assert calls == ["m-1"], "点踩撤回必须同步作废派生待办"
    assert out["removed"] == 1
    assert any(s.startswith("DELETE FROM adh_message_feedback") for s, _ in db.writes)
    assert "warning" not in out


def test_withdraw_only_removes_own_feedback(db):
    db.row = {"id": 9, "user_id": 7, "satisfied": 0}
    with pytest.raises(HTTPException) as exc:
        withdraw_message_feedback("m-1", {"user_id": 23})
    assert exc.value.status_code == 403
    assert db.writes == [], "越权不得删行"


def test_withdraw_unknown_message_is_404(db):
    db.row = None
    with pytest.raises(HTTPException) as exc:
        withdraw_message_feedback("nope", {"user_id": 23})
    assert exc.value.status_code == 404


def test_withdraw_warns_when_tickets_already_handled(db, monkeypatch):
    """已处置的待办不回滚：必须如实告知，不得让用户以为“全撤了”。"""
    monkeypatch.setattr(evolution_service, "withdraw_feedback_signals",
                        lambda mid, note="": {"proposals_withdrawn": 0,
                                              "candidates_removed": 0,
                                              "candidates_decayed": 0,
                                              "already_handled": 2})
    db.row = {"id": 9, "user_id": 23, "satisfied": 0}
    out = withdraw_message_feedback("m-1", {"user_id": 23})
    assert "不会随撤回回滚" in out["warning"]


def test_switch_to_up_voids_previous_negative_signal(db, monkeypatch):
    _patch_old_row(db, monkeypatch, {
        "id": 5, "satisfied": 0, "dissatisfaction_reason": "missing_metric",
        "expected_ref": "案例数量", "reason": "想要案例数量"})
    calls = []
    monkeypatch.setattr(evolution_service, "withdraw_feedback_signals",
                        lambda mid, note="": calls.append(mid) or {})

    out = _feed(satisfied=True, message_uuid="m-9")
    assert calls == ["m-9"], "旧点踩改成点赞，旧待办必须作废"
    assert out["ticket"]["action"] == "none"


def test_repeat_submit_same_content_does_not_void_signal(db, monkeypatch):
    """内容未变的重复提交是幂等重试，不是改判：不得作废已有待办。"""
    _patch_old_row(db, monkeypatch, {
        "id": 5, "satisfied": 0, "dissatisfaction_reason": "missing_metric",
        "expected_ref": "案例数量", "reason": "想要案例数量"})
    db.row = {"id": 5, "digest_status": "consumed"}
    calls = []
    monkeypatch.setattr(evolution_service, "withdraw_feedback_signals",
                        lambda mid, note="": calls.append(mid) or {})
    monkeypatch.setattr(evolution_service, "ingest_feedback",
                        lambda fid: {"action": "duplicate", "label": ""})

    _feed(satisfied=False, dissatisfaction_reason="missing_metric",
          expected_ref="案例数量", reason="想要案例数量", message_uuid="m-9")
    assert calls == []


def test_withdraw_signals_decays_aggregated_candidate(monkeypatch):
    """候选按词聚合：只撤本消息的贡献（-1），只剩它时才删行。"""
    writes = []

    def fake_q(sql, params=()):
        if "COUNT(*) AS n FROM adh_knowledge_update_proposals" in sql:
            return [{"n": 1}]
        if "COUNT(*) AS n FROM adh_evolution_candidates" in sql:
            return [{"n": 0}]
        if "SELECT id, hit_count FROM adh_evolution_candidates" in sql:
            assert "origin_message_uuid = %s" in sql and "last_origin.message_uuid" in sql
            return [{"id": 1, "hit_count": 1}, {"id": 2, "hit_count": 3}]
        raise AssertionError(f"unexpected sql: {sql}")

    def fake_w(sql, params=()):
        writes.append((sql, tuple(params)))
        return 1

    monkeypatch.setattr(evolution_service, "_q", fake_q)
    monkeypatch.setattr(evolution_service, "_w", fake_w)

    out = evolution_service.withdraw_feedback_signals("m-1")
    assert out["proposals_withdrawn"] == 1
    assert out["candidates_removed"] == 1 and out["candidates_decayed"] == 1
    assert out["already_handled"] == 1
    assert any(s.startswith("DELETE FROM adh_evolution_candidates") and p == (1,)
               for s, p in writes)
    assert any("hit_count=hit_count-1" in s and p == (2,) for s, p in writes)
    assert any("status='superseded'" in s for s, _ in writes)
