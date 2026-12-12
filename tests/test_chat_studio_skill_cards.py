"""Studio 空态「技能卡片」的预制对话模板（`starter`）链路回归。

背景（用户 2026-12-12 口径）：Studio 主区空态不再铺「系统能力全景」——最左侧菜单已经承担
同一个入口，主区再铺一遍等于同一入口画两处；空态真正缺的是「我该从哪问起」，所以换成
**技能卡片**，点一张卡把该技能的预制对话模板填进输入框。

模板的事实源只有一处：`config/skills/{name}/SKILL.md` frontmatter 的 `starter`。
服务端只透出，前端不另写一份（两处各写一份必然与技能漂移）。

锁五件事：
1. `as_bots.load_skills` 把 frontmatter 的 `starter` 透出；没写该键 = 空串（不编造一句）；
2. `/chat/slash-options` 的 skills 行携带 `starter`（卡片的数据源就是它，不另发请求）；
3. 同一行还携带卡面短描述 `intent`（卡面只放业务名 + 一句短描述，长 description 不占版面）；
4. Studio 实际绑定的 4 个技能在仓库里**都配了模板** —— 卡片全置灰等于功能没上线；
5. `save_skill_folder`（技能管理页保存）不得把 `starter` 当未纳管键剥掉（剥掉 = 静默丢模板）。
"""
import pytest

from backend.modules.mind.config import skill_loader
from backend.modules.mind.execution import as_bots

# 活库核验（2026-12-12）：adh_as_bots.as_bot_key='studio' 绑定的技能就是这 4 个。
STUDIO_SKILLS = ("system-capability", "ontology-builder", "metadata-manager", "screen-builder")

SKILL_MD = """---
name: demo-skill
display_name: 演示技能
description: 用于回归的示例技能
category: analysis
intent: 订单建本体
starter: "帮我把「订单」建成本体"
---

正文：按此提示词执行分析。
"""

SKILL_MD_NO_STARTER = """---
name: plain-skill
display_name: 无模板技能
description: 没写 starter 的技能
category: analysis
---

正文：按此提示词执行分析。
"""


@pytest.fixture
def skills_dir(tmp_path, monkeypatch):
    """把 SKILLS_DIR 指向临时目录（不碰仓库里的真实技能，也不碰库）。"""
    root = tmp_path / "skills"
    for name, text in (("demo-skill", SKILL_MD), ("plain-skill", SKILL_MD_NO_STARTER)):
        (root / name).mkdir(parents=True)
        (root / name / "SKILL.md").write_text(text, encoding="utf-8")
    monkeypatch.setattr(skill_loader, "SKILLS_DIR", root)
    skill_loader.clear_skill_cache()
    yield root
    skill_loader.clear_skill_cache()


# ── 1. frontmatter → load_skills ────────────────────────────────────────

def test_load_skills_exposes_starter_from_frontmatter(skills_dir):
    rows = {r["name"]: r for r in as_bots.load_skills(["demo-skill", "plain-skill"])}
    assert rows["demo-skill"]["starter"] == "帮我把「订单」建成本体"
    # 没写该键 = 空串：前端据此把卡片置灰并写明原因，不编造一句
    assert rows["plain-skill"]["starter"] == ""
    # 卡面短描述复用 frontmatter 的 `intent`（不另造第二个短标签字段）
    assert rows["demo-skill"]["intent"] == "订单建本体"
    assert rows["plain-skill"]["intent"] == ""


def test_save_skill_folder_keeps_starter(skills_dir):
    """管理页保存只改展示字段，不得剥掉 `starter`（剥掉 = 模板静默消失、卡片变不可点）。"""
    skill_loader.save_skill_folder(
        "demo-skill", display_name="改过的名字", description="改过的描述",
        category="analysis", body="正文：改过。", custom=False)
    skill_loader.clear_skill_cache()
    assert as_bots.load_skills(["demo-skill"])[0]["starter"] == "帮我把「订单」建成本体"


# ── 2. load_skills → /chat/slash-options ────────────────────────────────

class _Policy:
    """能力候选块用的最小策略替身（真策略要查库，这里离线）。"""
    allowed: tuple = ()
    unavailable: dict = {}


def _stub_slash_options(monkeypatch, skills):
    """把 slash-options 的外部依赖换成离线替身（不碰活库），返回 chat_api 模块。"""
    from backend.common import db as db_mod
    from backend.core import scenario_access
    from backend.modules.mind.api import chat as chat_api
    from backend.modules.mind.execution import as_bots as as_bot_service
    from backend.modules.mind.execution import quick_paths, tool_policy

    # authorize_workspace 是 chat 模块级 import 的名字 → 必须打 chat_api 上的绑定
    monkeypatch.setattr(chat_api, "authorize_workspace", lambda user, ws: None)
    monkeypatch.setattr(db_mod, "execute_query", lambda *a, **k: [])
    monkeypatch.setattr(as_bot_service, "resolve_as_bots", lambda *a, **k: [{"as_bot_key": "studio"}])
    monkeypatch.setattr(as_bot_service, "collect_skill_names", lambda resolved: [s["name"] for s in skills])
    monkeypatch.setattr(as_bot_service, "load_skills", lambda names: skills)
    monkeypatch.setattr(scenario_access, "visible_subject_keys", lambda *a, **k: set())
    monkeypatch.setattr(scenario_access, "viewer_from_user", lambda *a, **k: None)
    monkeypatch.setattr(quick_paths, "list_visible_paths", lambda **k: ([], 0))
    monkeypatch.setattr(tool_policy, "resolve_policy", lambda ctx: _Policy())
    monkeypatch.setattr(tool_policy, "is_system_scope", lambda policy: False)
    return chat_api


def test_slash_options_carries_starter_and_intent(monkeypatch):
    chat_api = _stub_slash_options(monkeypatch, [
        {"name": "demo-skill", "display_name": "演示技能", "description": "d", "i18n": {},
         "intent": "  订单建本体  ", "starter": "  帮我把「订单」建成本体  "},
        {"name": "plain-skill", "display_name": "无模板技能", "description": "d", "i18n": {}},
    ])

    out = chat_api.list_chat_slash_options(
        workspace_id=5, datasource_id=0, site_code="", as_bot_key="studio",
        user={"user_id": 7, "username": "u", "role": "analyst"})

    by_name = {s["name"]: s for s in out["skills"]}
    # 两侧去空白：填进输入框的必须是一句干净的话
    assert by_name["demo-skill"]["starter"] == "帮我把「订单」建成本体"
    # 没配模板的技能照样列出，starter 如实为空串（不编造一句）
    assert by_name["plain-skill"]["starter"] == ""
    # 卡面短描述同样去空白；没写 = 空串（卡面只留业务名，不拿长 description 顶上）
    assert by_name["demo-skill"]["intent"] == "订单建本体"
    assert by_name["plain-skill"]["intent"] == ""


# ── 3. Studio 绑定的技能都配了模板 ──────────────────────────────────────

def test_studio_bound_skills_all_have_starter():
    """卡片全置灰 = 功能没上线：Studio 绑定的每个技能都必须有预制对话模板。"""
    skill_loader.clear_skill_cache()
    rows = {r["name"]: r for r in as_bots.load_skills(list(STUDIO_SKILLS))}
    missing = [n for n in STUDIO_SKILLS if not (rows.get(n) or {}).get("starter")]
    assert not missing, f"这些 Studio 技能没配预制对话模板（卡片会不可点）：{missing}"
