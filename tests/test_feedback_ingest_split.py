"""负反馈分流：一条点踩只落**一个**目录（语义待办 or 知识待补），不许两边都塞。

口径来自 2026-12-04 用户拍板：点踩必须选类别 + 写内容，内容按类别分流——
缺指标/缺维度是"语义缺口"（进化中心「语义待办」），结果不对/没理解/数据不全
是"口径没讲清"（「知识待补」）。分流写错会让审核人在错的页签里翻不到东西，
所以这里按 action 锁死三种可能：candidate / proposal / ignored。
"""
from backend.modules.catalog.services import evolution_service
from backend.modules.catalog.services import knowledge_update_service


def _row(**kw):
    base = {
        "expected_ref": "", "dissatisfaction_reason": "", "reason": "",
        "question": "", "tags": None, "trace_datasource_id": 0,
        "conversation_id": 0, "message_uuid": "", "trace_id": "",
    }
    base.update(kw)
    return base


def _patch_candidate(monkeypatch, captured: dict):
    monkeypatch.setattr(evolution_service, "datasource_name_by_id", lambda _id: "prd-cn")
    monkeypatch.setattr(evolution_service, "classify_term", lambda term, **kw: {
        "kind": "new_metric", "target_ref": "", "target_type": "metric",
        "classify_reason": "用户点踩缺指标",
    })
    monkeypatch.setattr(evolution_service, "upsert_candidate",
                        lambda **kw: captured.update(kw) or 1)


def test_missing_metric_without_ref_uses_note_as_content(monkeypatch):
    captured: dict = {}
    _patch_candidate(monkeypatch, captured)

    action, label = evolution_service._ingest_feedback_row(_row(
        dissatisfaction_reason="missing_metric", reason="案例数量",
        question="上月案例数量", trace_datasource_id=7,
        conversation_id=88, message_uuid="u-1", trace_id="tr-1"))

    assert (action, label) == ("candidate", "案例数量")
    assert captured["term"] == "案例数量"
    assert captured["kind"] == "new_metric"
    assert captured["source"] == "feedback"
    assert captured["datasource_name"] == "prd-cn"
    # 证据里保留原问句/关联键，审核人才知道用户当时问的是什么
    assert captured["evidence"]["question"] == "上月案例数量"
    assert captured["evidence"]["user_note"] == "案例数量"
    assert captured["evidence"]["feedback_reason"] == "missing_metric"
    assert captured["origin_conversation_id"] == 88
    assert captured["origin_message_uuid"] == "u-1"


def test_missing_dimension_prefers_expected_business_ref(monkeypatch):
    captured: dict = {}
    _patch_candidate(monkeypatch, captured)

    action, label = evolution_service._ingest_feedback_row(_row(
        dissatisfaction_reason="missing_dimension", reason="想要按渠道拆",
        expected_ref="应用渠道"))

    assert (action, label) == ("candidate", "应用渠道")
    assert captured["term"] == "应用渠道"


def test_wrong_answer_becomes_knowledge_proposal(monkeypatch):
    seen: dict = {}
    monkeypatch.setattr(evolution_service, "datasource_name_by_id", lambda _id: "prd-cn")
    monkeypatch.setattr(knowledge_update_service, "create_proposal",
                        lambda **kw: seen.update(kw))

    action, label = evolution_service._ingest_feedback_row(_row(
        dissatisfaction_reason="wrong_answer", reason="退货要冲减当月返利",
        question="返利怎么算", conversation_id=12, message_uuid="u-2"))

    assert (action, label) == ("proposal", "返利怎么算")
    assert seen["target_type"] == "kb_doc"
    assert seen["source"] == "chat"
    assert seen["content"] == "退货要冲减当月返利"
    assert "结果不对" in seen["rationale"]
    assert seen["origin_conversation_id"] == 12
    assert seen["origin_message_uuid"] == "u-2"


def test_quality_feedback_without_content_is_ignored(monkeypatch):
    """回答质量类没有正文就没法补知识：宁可显式 ignored，也不造一条空提议。"""
    def _boom(**kw):
        raise AssertionError("没有正文不得创建知识提议")

    monkeypatch.setattr(evolution_service, "datasource_name_by_id", lambda _id: "prd-cn")
    monkeypatch.setattr(knowledge_update_service, "create_proposal", _boom)

    action, label = evolution_service._ingest_feedback_row(_row(
        dissatisfaction_reason="wrong_answer", question="返利怎么算"))

    assert (action, label) == ("ignored", "")
