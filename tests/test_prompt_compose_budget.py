"""执行层 system_prompt 体积契约：常驻指令不得重复下发、技能正文按需展开且失效可见。

背景（实测）：一个 agent 回合平均 ~6 次 LLM 调用，system_prompt 每次都重发；
改造前典型业务用户 24,735 字符、admin 45,548 字符，其中工具清单把 schema 里
已有的描述重抄一遍（9,064/11,511 字符）、多技能角色把 7 个剧本正文全量展开
（25,531 字符，且 data-analysis「不写 SQL」与 pro-analysis「用 execute_sql」并存
= 给模型的矛盾指令）。

本文件锁定两刀的契约与"不得回退"的尺寸护栏：
- 工具清单只裁决可用性，不重复工具描述；
- 技能正文按「能力门控 + 触发词命中」展开，未展开的必须带原因可见（禁止静默消失）；
- 安全强约束段与语义层权威划分不得被瘦身砍掉。
"""
from __future__ import annotations

import pytest

from backend.modules.mind.execution.prompt_composer import (
    MAX_SKILL_BODIES,
    _datasource_topology_lines,
    _select_skill_bodies,
    compose_system_prompt,
)


# 常驻 system_prompt 的体积闸门（**唯一数值真源**）。
#
# 为什么统一抬到 20,000（2026-12-16 用户拍板）：原先五档各自钉在 15,690 / 16,600 /
# 17,300 / 17,520 / 18,570，历次常驻增强把余量吃到只剩个位数（实测 18,565 / 18,570），
# 结果“加一句常驻纪律”必然顶破护栏，护栏从防回退退化成了每次都要重谈的拉锯。
# 本批新增常驻「正文不得输出自造的结构化 JSON」97 字符（换来模型不再把
# `[{"label":…,"question":…}]` 画成用户眼前的裸 JSON），按拍板统一抬到 20,000。
# 护栏职责不变：越过 20,000 仍须再来一次显式拍板，不得静默改数字；
# 各档历史实测值保留在下面注释里作为审计线索。
PROMPT_CEILING = 20_000


def _caps(*tool_names, descriptions=None):
    """capabilities 载荷（与 ToolPolicy.manifest() 同形：name 为 mcp__<server>__<tool>）。"""
    descriptions = descriptions or {}
    return {"tools": [{"name": n, "description": descriptions.get(n, "")} for n in tool_names],
            "unavailable_tools": []}


def _skill(name, *, display=None, desc="只做演示用", body=None, triggers=None, requires=None):
    return {
        "name": name,
        "display_name": display or name,
        "description": desc,
        "system_prompt": body if body is not None else f"{name} 的作业细则正文",
        "requires_any": requires or [],
        "triggers": triggers or [],
    }


# ── 工具清单段：只裁决可用性 ────────────────────────────────────────

def test_tool_manifest_keeps_names_and_drops_descriptions():
    """工具名必须逐个可见（可用性唯一权威），但描述不再重抄一遍。

    用功能壳工具作样本（它是可直接调的 datahub_functions 工具；具体动作不列在
    本清单，由 list_platform_functions 按需下发，见 test_function_ai_access.py 第 9 节）。
    """
    desc = "拉取【当前用户角色】可用的平台功能清单，含每个功能的参数与不可用原因。"
    caps = _caps("mcp__datahub_functions__list_platform_functions",
                 descriptions={"mcp__datahub_functions__list_platform_functions": desc})
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", capabilities=caps)
    assert "mcp__datahub_functions__list_platform_functions" in prompt
    assert desc not in prompt
    assert "只裁决可用性" in prompt


def test_tool_manifest_groups_by_server_but_lists_every_tool():
    caps = _caps("mcp__datahub_semantic__get_metrics", "mcp__datahub_semantic__run_semantic_query",
                 "mcp__datahub_query__execute_sql")
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", capabilities=caps)
    for name in ("mcp__datahub_semantic__get_metrics", "mcp__datahub_semantic__run_semantic_query",
                 "mcp__datahub_query__execute_sql"):
        assert name in prompt
    assert "datahub_semantic" in prompt and "datahub_query" in prompt


def test_tool_manifest_empty_still_declares_no_tools():
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", capabilities=_caps())
    assert "当前未授权任何工具" in prompt


def test_unavailable_tool_reason_is_visible():
    caps = {"tools": [], "unavailable_tools": [
        {"name": "mcp__datahub_workspace__task", "reason": "子代理隔离契约尚未验证"}]}
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", capabilities=caps)
    assert "mcp__datahub_workspace__task" in prompt
    assert "子代理隔离契约尚未验证" in prompt


# ── 技能正文装载：能力门控 + 触发词命中 ────────────────────────────

def test_single_skill_role_always_expands_body():
    """只绑一个技能（analyst/viewer 形态）与改造前一致，不看问题命中。"""
    skills = [_skill("data-analysis", display="数据分析（语义层）",
                     body="分析剧本正文XYZ", triggers=["趋势"])]
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   skills=skills, capabilities=_caps(), question="今天天气")
    assert "分析剧本正文XYZ" in prompt
    assert "本轮未展开作业细则" not in prompt


def test_multi_skill_prompt_never_residents_bodies():
    """多技能角色的常规回合：**没有一份正文进提示词**（正文改由工具边界附带）。

    名称 + description 仍常驻可见，命中信息留在原因里当相关性提示。
    """
    skills = [
        _skill("data-analysis", display="数据分析（语义层）", body="语义层剧本AAA", triggers=["趋势", "环比"]),
        _skill("screen-builder", display="可视化大屏生成", body="大屏剧本BBB", triggers=["大屏"]),
    ]
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   skills=skills, capabilities=_caps(), question="看下环比趋势")
    assert "语义层剧本AAA" not in prompt and "大屏剧本BBB" not in prompt, "正文常驻 = 每回合白付费"
    # 不静默消失：两份都在清单里（名称+描述），并带可读原因
    assert "可视化大屏生成" in prompt and "本轮未展开作业细则" in prompt
    assert "命中 2 个触发词" in prompt, "命中信息要留着（相关性提示，也防误诊成没绑技能）"
    assert "未命中该技能的触发词" in prompt
    assert "随结果自动附带" in prompt, "必须告诉模型口径从哪来，否则它会以为只能凭契约作答"


def test_no_trigger_hit_expands_no_body_but_lists_skills():
    skills = [_skill("data-analysis", body="语义层剧本AAA", triggers=["趋势"]),
              _skill("screen-builder", body="大屏剧本BBB", triggers=["大屏"])]
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   skills=skills, capabilities=_caps(), question="")
    assert "语义层剧本AAA" not in prompt and "大屏剧本BBB" not in prompt
    assert "## 已绑定技能" in prompt          # 清单 + description 常驻
    assert "只做演示用" in prompt


def test_body_count_is_capped():
    """`MAX_SKILL_BODIES` 现在只约束用户 `/` 点名的那份；常规回合上限是 0。"""
    skills = [_skill(f"s{i}", body=f"剧本正文{i}", triggers=["命中"]) for i in range(4)]
    loaded, _reasons, _missing = _select_skill_bodies(skills, _caps(), "命中一下")
    assert loaded == [], "多技能未点名 = 一份都不常驻"
    pinned, _r, _m = _select_skill_bodies(skills, _caps(), "命中一下", pinned=["s0"])
    # 点名的那份先占位，剩余名额仍按命中补位（既有设计：不拿"多选一个"换掉用户点名的那个）
    assert [s["name"] for s in pinned] == ["s0", "s1"]
    many, _r, _m = _select_skill_bodies(skills, _caps(), "命中一下",
                                        pinned=["s0", "s1", "s2", "s3"])
    assert len(many) == MAX_SKILL_BODIES, "点名超额仍受上限约束（不拿「多选」堆爆提示词）"


def test_capability_gate_blocks_body_for_unauthorized_tools():
    """requires_any 全未注册 → 不展开正文（不承诺没有的能力），且原因可见。"""
    skills = [
        _skill("data-analysis", body="语义层剧本AAA", triggers=["分析"],
               requires=["run_semantic_query"]),
        _skill("pro-analysis", body="SQL剧本CCC", triggers=["分析"], requires=["execute_sql"]),
    ]
    caps = _caps("mcp__datahub_semantic__run_semantic_query")
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   skills=skills, capabilities=caps, question="SQL剧本 分析")
    assert "语义层剧本AAA" not in prompt and "SQL剧本CCC" not in prompt, "正文一律不常驻"
    assert "本会话未授权 execute_sql 工具" in prompt, \
        "未授权域的原因不得写成「随结果附带」（那是在广告一个永远不会到的通道）"
    assert "随结果自动附带" in prompt, "已授权域要写明附带通道"


def test_capability_gate_passes_when_tool_authorized():
    skills = [_skill("pro-analysis", body="SQL剧本CCC", requires=["execute_sql"])]
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", skills=skills,
                                  capabilities=_caps("mcp__datahub_query__execute_sql"),
                                  question="任意问题")
    assert "SQL剧本CCC" in prompt


def test_unattended_run_expands_all_capable_bodies():
    """无人值守链路（定时分析/评测）跳过触发词收窄，不因省字数拿产出口径冒险。"""
    skills = [_skill("data-analysis", body="剧本AAA", triggers=["趋势"]),
              _skill("screen-builder", body="剧本BBB", triggers=["大屏"])]
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", skills=skills,
                                   capabilities=_caps(), question="今天天气",
                                   force_all_skill_bodies=True)
    assert "剧本AAA" in prompt and "剧本BBB" in prompt
    # 但能力门控仍生效
    blocked = [_skill("pro-analysis", body="剧本CCC", requires=["execute_sql"])]
    prompt2 = compose_system_prompt(None, [], username="u", user_role="viewer", skills=blocked,
                                     capabilities=_caps(), question="", force_all_skill_bodies=True)
    assert "剧本CCC" not in prompt2


def test_malformed_frontmatter_list_is_reported_not_silently_dropped(caplog):
    from backend.modules.mind.execution.as_bots import _name_list

    assert _name_list(["趋势", "环比"], "x", "triggers") == ["趋势", "环比"]
    assert _name_list("趋势,环比", "x", "triggers") == ["趋势", "环比"]
    assert _name_list(None, "x", "triggers") == []
    assert _name_list({"a": 1}, "x", "triggers") == []
    assert "不是名单" in caplog.text


# ── 尺寸护栏：不得再悄悄长回去 ─────────────────────────────────────

def _fat_case():
    """7 技能（含 2 个互斥分析剧本）+ 58 工具，问题只命中一个剧本。"""
    skills = [
        _skill("data-analysis", display="数据分析", body="剧本" * 1200,
               triggers=["趋势"], requires=["run_semantic_query"]),
        _skill("pro-analysis", display="专业分析师", body="SQL剧本" * 1300,
               triggers=["复杂查询"], requires=["execute_sql"]),
        _skill("screen-builder", display="大屏", body="大屏剧本" * 800,
               triggers=["大屏"], requires=["create_data_screen"]),
        _skill("report-delivery", display="报告交付", body="交付剧本" * 700, triggers=["报告"]),
        _skill("arms-observability", display="ARMS", body="观测剧本" * 1200,
               triggers=["首屏"], requires=["run_semantic_query"]),
        _skill("ontology-builder", display="本体构建", body="建模剧本" * 600,
               triggers=["本体"], requires=["generate_ontology_draft"]),
        _skill("metadata-manager", display="元数据管理", body="元数据剧本" * 150,
               triggers=["表结构"], requires=["search_metadata"]),
    ]
    caps = _caps(*[f"mcp__datahub_semantic__t{i}" for i in range(30)]
                 + [f"mcp__datahub_functions__f{i}" for i in range(28)]
                 + ["mcp__datahub_semantic__run_semantic_query"])
    return skills, caps


def test_prompt_size_guardrail_multi_skill_role():
    skills, caps = _fat_case()

    empty = compose_system_prompt(None, [], username="u", user_role="admin",
                                 skills=skills, capabilities=caps, question="")
    # 改造前同等配置实测 45,548 字符；旧形态 20,000。2026-11-20 常驻「数据查询规范」按
    # “约束/权威划分/工具返回契约”去重后实测 14,152，上限收到 16,000（~13% 余量）。
    # 2026-12-07 拍板：新增常驻「平台请求与反馈渠道（不得编造入口）」513 字符，换来“不再为
    # “提工单/报缺陷”编造系统内不存在的入口”（实测缺陷：系统配置/个人设置根本没有反馈入口），
    # 按精确增量 16,000→16,700（实测 16,472，余量 ~230）。不是瘦身失败。
    # 2026-12-14 拍板：新增常驻「分析案例入口」338 字符（+2 分隔符 = 精确增量 340），换来“回答末尾的
    # 「继续深挖」方向变成可点击入口（点一下把完整问句填进输入框）”——此前模型只能把下一步写成正文里
    # 的一句话，用户得自己重打一遍；图上下钻也因取值 bug 只能输出 `0=[object Object]`。按精确增量
    # 16,700→17,040（实测 16,910，余量与改前一致）。不是瘦身失败。
    # 2026-12-15 拍板（线上会话 1783069459386 根因）：常驻「取数前语义确认」补两条（+228）：
    # ①时间敏感问题未给区间必须回时间档候选，②量级靠 probe_object_scale 而不是元数据快照。
    # 2026-12-15 同批第二次拍板（平台硬约束层落地，净增 1,294）：新增「## 平台硬约束」段
    # （真源 `mind/config/rules/*.md`，由 loader.load_platform_rules() **无条件**注入，不看模式 /
    # AS-BOT / 有没有取数工具），同时把常驻段里重复的时间参数枚举与只读条款裁掉（-600 左右）。
    # 换来的行为：统计区间 / 量级确认 / 只读与统一执行口 / 空结果红线**每轮必然在场**——
    # 此前它们散在常驻段 + 技能正文 + 模式让路段三处，探索档一句“本段优先于取数前语义确认”
    # 就把时间窗要求一起让掉了（实测缺陷），而正文在多数回合根本不常驻。
    # 17,270→18,570（实测 18,432 / 分析回合 18,406，余量与改前同档）。
    assert len(empty) < PROMPT_CEILING, f"空输入 system_prompt 回涨到 {len(empty)} 字符"

    analysis = compose_system_prompt(None, [], username="u", user_role="admin",
                                     skills=skills, capabilities=caps, question="看下趋势")
    assert "剧本剧本" not in analysis and "SQL剧本" not in analysis, "正文常驻 = 护栏白做"
    # 正文退出提示词后的实测基线：25,973（全量正文）→ 15,146（本轮之前）→ 14,126（去重后）。
    # 上限按 ~17% 余量取 16,500；再涨说明往常驻指令里堆料，必须显式拍板。
    # 2026-12-07 同上一条拍板（+513 后实测 16,446）：16,500→16,700。
    # 2026-12-14 同上一条拍板（+340 后实测 16,884）：16,700→17,040。
    # 2026-12-15 同上一条拍板（+228 后实测 17,112）：17,040→17,270。
    # 2026-12-15 同平台硬约束层拍板（+1,294 后实测 18,406）：17,270→18,570。
    assert len(analysis) < PROMPT_CEILING, f"分析回合 system_prompt 回涨到 {len(analysis)} 字符"


def test_safety_sections_never_dropped_by_slimming():
    """瘦身不得动安全强约束与语义层名称来源口径（no-silent-degradation / 护栏 §7）。

    2026-11-25 口径迁移：名称从「get_metrics 实时目录唯一权威」改为双源（知识库语义层文档
    + 实时目录），目录降为「最终裁决者但非必经步骤」。历史缺陷：硬口径导致模型每轮先调目录，
    在知识库已给出 dict_candidates 时白花一次工具往返；知识库是检索主路（不建向量索引）。
    """
    skills, caps = _fat_case()
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   skills=skills, capabilities=caps, question="趋势")
    for must in ("## 数据源黑盒（强约束）", "## 敏感数据合规（强约束，不可协商）",
                 "## 数据查询规范", "名称来源（知识库语料 + 服务端解析裁决）",
                 "## 平台请求与反馈渠道（不得编造入口）", "# 数据可视化输出约定",
                 # 2026-12-15：平台硬约束段（真源 mind/config/rules/）不得被任何瘦身裁掉
                 "## 平台硬约束（不随思考模式 / AS-BOT / 模型切换放宽）"):
        assert must in prompt, f"强约束段缺失: {must}"
    # 旧硬口径不得回归：名称来源已改为「知识库语料 + 服务端解析裁决」
    # 2026-11-27 口径迁移（服务端解析裁决），本用例此前仍断言旧标题「名称来源（两处，不必都查）」
    # 与「实时目录是最终裁决者」，已随 2026-12-07 对齐现状措辞（不是放宽：仍在锁名称来源
    # 必须在常驻段、且不得回退成「实时目录为唯一权威」）。
    assert "实时目录为唯一权威" not in prompt
    assert "知识库语料" in prompt and "服务端解析裁决" in prompt


def test_shipped_skills_declare_loading_contract():
    """内置技能的 frontmatter 必须带真实的装载元数据（锁住配置，不让“改了丢键”逸出）。

    两个分析剧本的取数口径互斥（data-analysis 不写 SQL / pro-analysis 走受治理 SQL），
    `requires_any` 就是让它们不在同一会话里并存的手段，丢了键会退回矛盾指令同现。
    """
    from backend.modules.mind.execution.as_bots import load_skills

    loaded = {s["name"]: s for s in load_skills([
        "data-analysis", "pro-analysis", "screen-builder", "ontology-builder", "metadata-manager"])}
    assert loaded["data-analysis"]["requires_any"] == ["run_semantic_query"]
    assert loaded["pro-analysis"]["requires_any"] == ["execute_sql"]
    for name, skill in loaded.items():
        assert skill["description"], f"{name} 缺 description（未展开正文时的浓缩契约）"
        assert skill["triggers"], f"{name} 缺 triggers（多技能时无法判定是否展开）"


def test_real_skill_triggers_cover_traffic_and_url_questions():
    """内置技能 triggers 必须命中一线运营的流量/URL 类高频问法，且正文带空结果纪律。

    历史缺陷（会话 1783069459140，2026-10-29）：用户问“某条带 ?channel= 参数的 URL 的
    访问量”，三个绑定技能一个触发词都没命中 → 本轮零分析剧本正文，模型在没有 URL 拆解
    剧本、没有空结果裁决纪律的情况下取数，把一次 0 行快照断言成“渠道参数没进统计口径”（实测
    同一条 URL 后续查到 20 PV/2 UV）。用户第二轮补了个“rum”才命中技能，同一问题立刻答对
    ——差的就是触发词覆盖面。本用例把“流量类问句必须拿到剧本”锁住。
    """
    from backend.modules.mind.execution.as_bots import load_skills

    loaded = list(load_skills(["data-analysis", "arms-observability", "report-delivery"]))
    caps = _caps("mcp__datahub_semantic__run_semantic_query",
                 "mcp__datahub_semantic__knowledge_search", "mcp__datahub_semantic__get_metrics")
    for q in (
        "我想知道https://example.com/en/direct-ip?channel=EDMCA的访问量",
        "帮我看下官网昨天的 PV 和 UV",
        "这个页面的访问量和上周比怎么样",
        "direct-ip 落地页 EDM 投放带来多少访问",
    ):
        _bodies, reasons, _missing = _select_skill_bodies(loaded, caps, q)
        # 正文不再常驻，命中信息只留在原因里当相关性提示 —— 但它仍然是"该问句被认领"的凭据：
        # 谁都不命中就等于触发词表失效（本用例锁的就是当初答错那批问句的覆盖面）。
        hit = {k for k, v in reasons.items() if v.startswith("命中 ")}
        assert hit & {"data-analysis", "arms-observability"}, f"流量/URL 类问句没有任何分析剧本命中: {q}"

    # 零结果裁决纪律与 URL 拆解剧本必须在正文里（本次答错就错在这两条缺席）
    bodies = {s["name"]: (s.get("system_prompt") or "") for s in loaded}
    for name in ("data-analysis", "arms-observability"):
        assert ("空结果" in bodies[name] or "零结果" in bodies[name]), f"{name} 缺空结果裁决纪律"
    url_body = bodies["arms-observability"]
    assert "两个数一起给" in url_body and "完整键值" in url_body, "观测域缺 URL 拆解剧本"


def test_shipped_skill_bodies_keep_traffic_prompt_within_guardrail():
    """真实内置技能正文尺寸不得失控：流量类问句会同时展开两个分析剧本。

    上一个用例锁“能命中”，本用例锁“命中后不超支”。三档实测基线（2026-10-29，本次
    补触发词后）必须分清，否则护栏会校准到一个比生产小的形状上、给出假安全感：
    - 窄载荷（2 个工具、无知识库/站点拓扑）：~23,300 字符；
    - 生产同形静态载荷（13 个工具 + 1 个绑定知识库 + 5 站含聚合态）：~24,845 字符；
    - 真实 Operations Manager（含 persona/system_prompt、用户记忆、真实工具描述）：
      ~26,600 字符。最后者与前者之间的 ~4,600 不在本用例可控范围（persona 尺寸由
      tests/test_as_bot_operations_prompt.py 的内容断言 + 迁移里的正文长度兼顾）。
    再涨就是往常驻指令里堆料，必须显式拍板而不是随手加两句。
    2026-10-29 第一次拍板：新增常驻「工具自主编排 + 歧义闸门」段与三个剧本的「入口分诊」段，
    22,000/20,400 -> 24,040/22,500，上限 25,000（理由是「让模型自主编排 + 歧义不猜」）。
    同日第二次拍板（实测缺陷：问「官网地址是什么」被答成站点对照表 + 三条推销 + 37.3s）：
    常驻段补「回答体量必须匹配问题」，三个剧本的「六、输出规范」补适用前提，
    24,040/22,500 -> 24,845/23,300，上限取 26,000。两次抬的都是行为收益换字数，
    不是瘦身失败——后续再涨必须先说明换来了什么行为。

    基线漂移提醒（2026-11-05 实测，写在这里是为了不让下一个人误判归因）：上面 24,845/23,300
    两个数字与当前实测（prod 同形 25,973 / 窄载荷 24,415）之间约 1,100 字符**不是**多源知识检索
    这批吃掉的 —— 本批在 prod 同形上的净增只有 ~29 字符（知识库标签换成 provider 派生的归属词 +
    「双路权威划分」补一句外部语料的裁决），其余通道语义写在工具描述里、不占本用例口径。
    那 1,100 属未提交的「数据源黑盒 / 平台功能操作 / 技能互斥展开」三处常驻改写，需另一次拍板
    核对其行为收益；在它被核对之前，本用例的上限保持 26,000，不得为了变绿而抬。

    2026-11-20 拍板（口径变化，不是瘦身失败）：意图识别写进提示词（技能自述 intent → 分诊表），
    技能正文按意图按需取回；常驻「数据查询规范」只留**约束 / 权威划分 / 工具返回字段契约**，
    作业手法（名称重试、枚举与模板参数、分站编排剧本、分析剧本）归 SKILL.md 正文。
    实测 11,560 / 13,086，上限**收到** 13,000 / 15,000——本次是收紧，不是抬；后续再涨仍需说明换来了什么行为。

    2026-11-20 同批（技能作用域）：ARMS 正文只服务站点观测域，裸词「页面 / 访问量」不再算它命中
    （否则「案例有多少」这类业务取数问题会拿到观测剧本，见 `test_skill_scope_gate.py`）。
    本用例要的“两个分析剧本同时命中”的最坏形状改用「官网流量的趋势和占比」（官网属观测域、
    趋势/占比属业务分析域），字数基线与上限不变。
    """
    from backend.modules.mind.execution.as_bots import load_skills

    skills = list(load_skills(["data-analysis", "arms-observability", "report-delivery"]))
    caps = _caps("mcp__datahub_semantic__run_semantic_query", "mcp__datahub_semantic__get_metrics")
    # 观测域（官网）+ 分析域（趋势/占比）同时命中：这才是“两份剧本都到手”的最坏 字数形状。
    question = "官网流量的趋势和占比"
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   skills=skills, capabilities=caps, question=question)
    loaded, reasons, _ = _select_skill_bodies(skills, caps, question)
    assert loaded == [], "正文常驻回来了（本用例的护栏前提被破坏）"
    assert {k for k, v in reasons.items() if v.startswith("命中 ")} == {"data-analysis", "arms-observability"}
    # 实测基线：25,000+（两剧本常驻）→ 12,415（正文退出）→ 11,560（常驻段去重后）。
    # 2026-12-07 拍板：+513（平台请求与反馈渠道常驻段）后实测 13,280，13,000→13,400。
    # 2026-12-14 拍板（+340 后实测 13,728）：13,400→13,740（余量仍只有 12 字符，再涨必须再拍板）。
    # 2026-12-15 拍板：ref advertise 行（5 份参考剧本的 key+when 索引，实测净增 263 字符）是
    # ref 机制的必需入口 —— 不付这笔字数，5 份剧本对模型不可达（正文不常驻，模型也不会主动
    # 调 load_skill_guide）。实测 13,991：13,740→14,050（余量 59，再涨必须再拍板）。
    # 2026-12-15 拍板（常驻段补探量/区间必问两条，+228）：实测 14,219，14,050→14,280。
    # 2026-12-15 同平台硬约束层拍板（+1,294，理由见 test_safety_sections 与本文件首条）：
    # 实测 15,513，14,280→15,580。
    # 2026-12-15 用户固定偏好层拍板（+116）：「平台硬约束·统计区间」新增一条取用顺序
    # （本轮明示 > 固定偏好 > 确认/自选），换来“设了偏好就不再每轮重问、也没设时不拿全表充数”。
    # 实测 15,629，15,580→15,690（余量 61，再涨必须再拍板）。
    assert len(prompt) < PROMPT_CEILING, f"两个分析剧本命中的 system_prompt 回涨到 {len(prompt)} 字符"



    # 生产同形：加上知识库段与站点拓扑段（聚合态的逐站规则 ③ 是最长的一条注入项），护栏必须跟着抬
    rich_caps = _caps(*[f"mcp__datahub_semantic__{n}" for n in (
        "run_semantic_query", "get_metrics", "knowledge_search", "get_glossary", "list_datasources",
        "search_business_knowledge", "get_business_semantics", "ask_user", "create_report",
        "search_metadata", "get_table_schema", "system_usage", "system_overview")])
    sites = [{"site_code": f"s{i}", "display_name": f"站点{i}", "datasources": [{"name": f"src{i}"}],
              "is_aggregate": 0} for i in range(1, 6)] + [
        {"site_code": "global", "display_name": "全球", "datasources": [], "is_aggregate": 1}]
    prod_shape = compose_system_prompt(None, [], username="u", user_role="operator",
                                       knowledge_bases=[{"name": "运营知识库", "kb_type": "qmind"}],
                                       skills=skills, capabilities=rich_caps, quick_paths=[],
                                       site_code="global", authorized_sites=sites, question=question)
    assert "## 数据源拓扑" in prod_shape and "运营知识库" in prod_shape, "生产同形载荷未注入拓扑/知识库段"
    # 2026-12-14 拍板（+340 后实测 15,556）：15,300→15,640。
    # 2026-12-15 拍板（同上 ref advertise 净增）：实测 15,819，15,640→15,880（余量 61）。
    # 2026-12-15 拍板（同上探量/区间必问 +228）：实测 16,047，15,880→16,110。
    # 2026-12-15 同平台硬约束层拍板（+1,294）：实测 17,341，16,110→17,410。
    # 2026-12-15 用户固定偏好层拍板（+116，同「统计区间」取用顺序）：实测 17,457，17,410→17,520。
    assert len(prod_shape) < PROMPT_CEILING, f"生产同形载荷（含拓扑与知识库）回涨到 {len(prod_shape)} 字符"

    # 多源知识检索注入段必须真的在载荷里（写了但被条件分支吞掉 = 白付字数也白拍板）
    assert "（平台同步语料）" in prod_shape, "知识库归属标注未按 provider 派生（措辞回潮或注入被吞）"
    assert "标「外部只读语料」的库只作背景与资料事实" in prod_shape, "双路权威划分缺外部语料裁决"
    # 机制语义归工具描述（每回合随工具定义下发），提示词不得重抄同一句
    assert "并行检索全部已绑定" not in prod_shape, "知识库段重抄了工具描述里的扇出机制（同一文本每回合付两遍）"


def test_memory_granted_role_fits_within_guardrail(monkeypatch):
    """授权了 save_memory 的角色必须单独量一档（此前没有任何预算用例覆盖它 = 没人管膨胀）。

    2026-12-15 偏好层改造：固定偏好段从“背景清单”改成“本轮未指定时的取值依据 + 空值时问要不要存”，
    MEMORY_RULES 544→787（+243）、段上限 800→1000，且本体每轮注入。
    最长形状是「槽位全满 + 浮动条目顶到上限」（空槽位只会让段更短：没值可列），
    实测段体 712 / 整份 17,229，上限 17,300（余量 71）。另证一次“空槽位→存偏好引导”真的进了载荷。
    """
    from backend.core import memory_service as ms
    from backend.modules.mind.execution import prompt_composer as pc
    from backend.modules.mind.execution.as_bots import load_skills

    full = ([{'id': i, 'slot_key': k, 'entry_no': 1, 'content': '近 3 个月/按天/柱状图/两张图',
              'source': 'auto'} for i, k in enumerate(ms.FIXED_SLOTS)]
            + [{'id': 100 + i, 'slot_key': 'correction', 'entry_no': i + 1,
                'content': f'第{i}条口径纠错' + 'x' * 280, 'source': 'manual'} for i in range(5)])
    skills = list(load_skills(["data-analysis", "arms-observability", "report-delivery"]))
    caps = _caps("mcp__datahub_semantic__run_semantic_query", "mcp__datahub_semantic__get_metrics",
                 "mcp__datahub_memory__save_memory", "mcp__datahub_ask__ask_user")

    def compose(table):
        monkeypatch.setattr(ms, 'list_entries', lambda uid: table)
        return pc.compose_system_prompt(None, [], username="u", user_role="viewer", user_id=7,
                                        skills=skills, capabilities=caps,
                                        question="官网流量的趋势和占比")

    heaviest = compose(full)
    # 先证打桩真的注入了（没注入 = 字数假低，拍板作废）
    assert "用户固定偏好" in heaviest and "用户记忆读写规范" in heaviest
    assert len(heaviest) < PROMPT_CEILING, f"带固定偏好的分析回合 system_prompt 回涨到 {len(heaviest)} 字符"
    # 空槽位档：「问用户要不要存为偏好」必须出现（它只在能取数 + 真装了 save_memory 时注入）
    assert "存为" in compose([])


def test_multi_kb_prompt_shape_stays_within_guardrail():
    """同时绑定多库（qmind + 百炼外部语料）的生产同形不得把知识库段写成作文。

    知识库说明行**按绑定库数量重复**，所以每行只给归属名（“平台同步语料”/“外部只读语料”），
    裁决判据写在「双路权威划分」里说一遍并按标签名引用 —— 否则每多绑一个库就多付一段解释。
    未接入检索通道的类型也必须照列并写明原因（隐藏它会让提示词宣称可用而检索永远拿不到），
    它按 ~40 字符/库计价：多绑未接入库前先想清楚是否真该绑。
    """
    from backend.modules.mind.execution.as_bots import load_skills

    skills = list(load_skills(["data-analysis", "arms-observability", "report-delivery"]))
    rich_caps = _caps(*[f"mcp__datahub_semantic__{n}" for n in (
        "run_semantic_query", "get_metrics", "knowledge_search", "get_glossary", "list_datasources",
        "search_business_knowledge", "get_business_semantics", "ask_user", "create_report",
        "search_metadata", "get_table_schema", "system_usage", "system_overview")])
    question = "这个页面的访问量和上周比怎么样"
    kbs = [{"name": "运营知识库", "kb_type": "qmind"}, {"name": "产品手册", "kb_type": "cloud_rag"}]
    shape = compose_system_prompt(None, [], username="u", user_role="operator",
                                  knowledge_bases=kbs, skills=skills, capabilities=rich_caps,
                                  quick_paths=[], site_code="", question=question)
    assert "（外部只读语料）" in shape, "外部语料没被标注归属（模型会拿它当口径权威）"
    # 2026-12-14 拍板（+340 后实测 14,640）：14,500→14,840。
    # 2026-12-15 拍板（同上 ref advertise）：实测 14,903，14,840→14,960。
    # 2026-12-15 拍板（同上探量/区间必问 +228）：实测 15,131，14,960→15,190。
    # 2026-12-15 同平台硬约束层拍板（+1,294）：实测 16,425，15,190→16,490。
    # 2026-12-15 用户固定偏好层拍板（+116，同上「统计区间」取用顺序）：实测 16,541，16,490→16,600。
    assert len(shape) < PROMPT_CEILING, f"两库同绑的生产同形回涨到 {len(shape)} 字符"
    # 每多一个已接入库的增量必须是个位数级（标签写法漂移会先在这里暴露）
    single = compose_system_prompt(None, [], username="u", user_role="operator",
                                   knowledge_bases=kbs[:1], skills=skills, capabilities=rich_caps,
                                   quick_paths=[], site_code="", question=question)
    assert len(shape) - len(single) <= 20, f"第二个库多付 {len(shape) - len(single)} 字符（标签被写成了句子）"
    # 未接入类型不得被静默摘掉（否则用户以为库没了）
    with_local = compose_system_prompt(None, [], username="u", user_role="operator",
                                       knowledge_bases=kbs + [{"name": "本地库", "kb_type": "local"}],
                                       skills=skills, capabilities=rich_caps, quick_paths=[],
                                       site_code="", question=question)
    assert "本地库" in with_local and "本批未接入" in with_local, "未接入检索通道的库被从提示词里抹掉了"


def test_shipped_time_window_directive_matches_implementation():
    """技能里关于时间窗口的指令必须与实现一致（防止把模型往静默丢参数的方向带）。

    历史缺陷（arms-observability 旧正文）：“不要用 time_window（会被忽略并告警），
    改传 params{"days": …}”——实测正好相反：`time_window` 与 `time_start`/`time_end` 都会
    写进时间谓词，而未声明的 `params` 键会被**静默丢弃**，时间过滤整个消失（全量扫描）。
    错的常驻指令比没有指令更危害：模型会稳定地重复它，而失败形式是“数字看起来对但窗口没人知道”。
    """
    from backend.modules.mind.execution.as_bots import load_skills

    bodies = {s["name"]: (s.get("system_prompt") or "") for s in load_skills([
        "data-analysis", "arms-observability", "pro-analysis"])}
    for name, body in bodies.items():
        assert "不要用 `time_window`" not in body, f"{name} 仍在教模型避开真实生效的 time_window"
        assert "改传 params" not in body, f"{name} 仍在推荐用 params 控时间窗口（会被静默丢弃）"
    arms = bodies["arms-observability"]
    assert "time_window" in arms and "静默丢掉" in arms, "观测域缺窗口口径与静默丢参告警"

def test_platform_request_rules_forbid_fabricated_entries():
    """平台缺陷/工单类请求不得编造入口（2026-12-07 实测缺陷）。

    用户问"能提交工单吗"，模型答"请走人工反馈渠道（系统配置/我的页面的反馈入口）"——
    这两处从来没有反馈入口（SystemLayout 菜单、Profile 页、全仓后端都无此能力），
    属典型的空承诺。本节必须**常驻**（不看角色能力叠加）：未授权平台功能的角色同样会被问，
    也最容易编入口。锁三件事：禁令在、真实渠道写对、旧幻觉措辞不得回潮。
    """
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   capabilities=_caps())
    assert "## 平台请求与反馈渠道（不得编造入口）" in prompt
    assert "不得编造入口" in prompt and "只回答\"系统内没有该入口\"" in prompt
    # 现状如实：两处被幻觉点名的页面确实都没有
    assert "系统配置、个人设置里都没有" in prompt
    # 真实渠道：点踩 → 进化中心两个目录；平台需求 → 联系管理员
    assert "点踩必填「类别 + 具体内容」" in prompt
    assert "语义待办" in prompt and "知识待补" in prompt
    assert "联系平台管理员" in prompt
    # 不得承诺它没有的提交/转达能力（no-silent-degradation 的空承诺形态）
    assert "不得声称\"已提交 / 已转达 / 已排队\"" in prompt
    # 业务工单与平台请求分开：不得拿取数工具冒充提单，也不得反过来拒查业务工单
    assert "业务工单不是平台请求" in prompt and "当前语义层未建模" in prompt
    # 旧幻觉措辞不得作为可用路径出现在提示词里
    assert "「系统配置/我的」页面的反馈入口" not in prompt


# ── 工具自主编排 + 取数前语义确认（常驻段）与三个剧本的「入口分诊」────────
# 取向：工具选择权归模型，提示词只给判断依据与预算；关键语义缺失/多义必须先问。

def test_orchestration_and_semantic_confirmation_rules_are_always_injected():
    """工具选择权归模型；目录命中不算确认，缺项/多义先问且不拿默认值跑数。"""
    caps = _caps("mcp__datahub_semantic__get_metrics", "mcp__datahub_semantic__run_semantic_query")
    prompt = compose_system_prompt(None, [], username="u", user_role="viewer", capabilities=caps)
    assert "## 工具自主编排" in prompt and "## 取数前语义确认" in prompt
    assert "不规定你必须调用哪几个工具" in prompt          # 反白名单：由模型自己判断查哪件
    assert "先 `ask_user` 再取数" in prompt                 # 缺项/多义 → 不许猜
    assert "不要先按某个默认值跑出结果再解释" in prompt
    assert "目录命中不等于用户确认" in prompt            # 目录命中 → 仍需语义确认（现行措辞）
    assert "`dimensions=[]`" in prompt and "不得自己补一个“最贴近”的维度" in prompt
    assert "个人记忆不得自动补时间、维度或范围" in prompt
    assert "建议补知识、补建模或联系管理员" in prompt
    # 回答体量必须匹配问题（实测缺陷：问「官网地址是什么」被答成对照表 + 三条推销 + 37s）
    assert "## 回答体量必须匹配问题" in prompt
    assert "**事实型**" in prompt and "1~2 句把答案给完" in prompt
    assert "你可能还想看" in prompt and "判不准时按**更轻**的那档答" in prompt
    assert "回显所用口径" in prompt                         # 已执行口径必须让用户能纠偏
    assert "不管该做的消歧" in prompt                       # 预算只管无目的重复
    assert "## 取数执行最后检查（收尾复述）" in prompt
    # 历史缺陷回潮检测：旧措辞把纯口径问题挡在检索之外，或允许模型自行补近似口径
    assert "两种情况才" not in prompt
    assert "选最贴近的重试" not in prompt


def test_semantic_rules_open_knowledge_questions_to_retrieval():
    """口径/定义类问题必须在检索场景清单里（(c) 档），否则等于默许凭记忆答口径。"""
    caps = _caps("mcp__datahub_semantic__get_metrics", "mcp__datahub_semantic__knowledge_search",
                 "mcp__datahub_semantic__run_semantic_query")
    prompt = compose_system_prompt(None, [], username="u", user_role="analyst", capabilities=caps)
    assert "三类问题" in prompt or "先查再答" in prompt
    assert "(c) 问题**只要解释、不要数字**" in prompt


def test_shipped_skills_open_with_triage_before_exploration():
    """三个分析剧本都以「入口分诊」开宗明义：先判要什么、关键语义是否缺失/多义。"""
    from backend.modules.mind.execution.as_bots import load_skills

    bodies = {r["name"]: (r.get("system_prompt") or "")
              for r in load_skills(["data-analysis", "arms-observability", "pro-analysis"])}
    assert len(bodies) == 3
    for name, body in bodies.items():
        assert "## 〇、入口分诊" in body, f"{name} 缺入口分诊"
        assert body.index("## 〇、入口分诊") < body.index("## 一、"), f"{name} 分诊段位置不对"
        assert "关键语义是否缺失或多义" in body and "ask_user" in body, f"{name} 缺语义确认闸门"
        assert "个人记忆不得自动补时间、维度或范围" in body, f"{name} 缺禁止默认补参"
        assert "`dimensions=[]`" in body, f"{name} 缺总量不自动补维度口径"
        assert "回显所用口径" in body, f"{name} 缺口径回显"
        assert "无目的重复" in body, f"{name} 缺「消歧不算浪费」的预算口径"
        # 输出规范只服务分析型交付：事实型/解释型不得被套上「结论+图+下一步」模板
        assert "## 六、输出规范" in body and "适用前提" in body, f"{name} 缺输出规范的适用前提"
        assert body.index("适用前提") > body.index("## 六、输出规范"), f"{name} 适用前提位置不对"
        assert "至多 2 个值得继续深挖" in body or "主动提出下一步" not in body, \
            f"{name} 的下一步推销未限定在分析型交付"


def test_pinned_scene_missing_inputs_ask_before_partial_query():
    """场景输入缺失时先问，禁止先取方案的一部分再暴露歧义。"""
    quick_paths = [{"title": "订单分析", "content": "按订单对象分析", "pinned": True}]
    prompt = compose_system_prompt(None, [], username="u", user_role="analyst",
                                   capabilities=_caps("mcp__datahub_semantic__run_semantic_query"),
                                   quick_paths=quick_paths)
    assert "先 `ask_user` 一次问清" in prompt
    assert "不得先按方案取能取的一部分" in prompt
    assert "先按方案取能取的部分" not in prompt


def test_query_execution_tail_only_when_query_tool_available():
    """收尾复述只给有真实取数/取图能力的会话，避免纯目录角色白付指令。"""
    with_query = compose_system_prompt(
        None, [], username="u", user_role="analyst",
        capabilities=_caps("mcp__datahub_semantic__run_semantic_query"))
    without_query = compose_system_prompt(
        None, [], username="u", user_role="viewer",
        capabilities=_caps("mcp__datahub_semantic__get_metrics"))
    assert "## 取数执行最后检查（收尾复述）" in with_query
    assert "## 取数执行最后检查（收尾复述）" not in without_query


def test_multi_site_topology_probes_before_fanout():
    """聚合态与显式跨站都必须先试取一站，通过后才自动扩散。"""
    sites = [
        {"site_code": "cn", "display_name": "中国站", "datasources": [{"name": "src-cn"}], "is_aggregate": 0},
        {"site_code": "intl", "display_name": "国际站", "datasources": [{"name": "src-intl"}], "is_aggregate": 0},
        {"site_code": "global", "display_name": "全球", "datasources": [], "is_aggregate": 1},
    ]
    for current in ("global", "cn"):
        text = "\n".join(_datasource_topology_lines(current, sites))
        assert "先取一个目标站点试取" in text
        assert "校验结果契约通过后自动续取其余目标站点" in text or "自动续取其余目标站点" in text
        assert "试取不通过立即停止扩散" in text
        assert "对每个可查站点各调一次" not in text


def test_multi_site_skills_probe_before_fanout():
    """多站技能不得再教模型直接把每个站点都查/建一遍。"""
    from backend.modules.mind.execution.as_bots import load_skills

    bodies = {r["name"]: (r.get("system_prompt") or "")
              for r in load_skills(["data-analysis", "platform-request-log", "screen-builder"])}
    assert "先选一个目标站点试取" in bodies["data-analysis"]
    assert "每个站点各调一次" not in bodies["data-analysis"]
    assert "先取一个目标站点试取" in bodies["platform-request-log"]
    assert "逐站各取一次（中国站 + 国际站）" not in bodies["platform-request-log"]
    assert "先用一个目标站点试取" in bodies["screen-builder"]
    for name in ("data-analysis", "platform-request-log", "screen-builder"):
        assert "试取不通过" in bodies[name] and "停止扩散" in bodies[name]


def test_cases_contract_is_resident_and_matches_frontend_shape():
    """分析案例入口必须**常驻**（不看角色与能力叠加），且块形状与前端解析口径一致。

    2026-12-14 拍板新增（+338 字符，护栏同步抬升）：回答末尾的「继续深挖」方向做成可点击入口，
    用户点一下就把完整问句填进输入框；不常驻注入 = 模型永远不会输出它（前端渲染面已就位）。
    锁四件事：段在、```cases 形状与 `splitChartBlocks` 的 `items[].question` 一致、
    不与 ask_user 混用（那是缺口径时问人）、条数不在常驻段另立一套（剧本正文已有口径，
    同一事实双写会变成互斥指令）。
    """
    from backend.modules.mind.execution.chart_contract import CASES_CONTRACT

    prompt = compose_system_prompt(None, [], username="u", user_role="viewer",
                                   capabilities=_caps())
    assert "# 分析案例入口" in prompt, "分析案例入口必须常驻（不看角色与能力叠加）"
    assert "```cases" in prompt and '"items"' in prompt and '"question"' in prompt
    # 块形状与前端 `splitChartBlocks` 的 `parseCasesBody` 一致：items[].question 必须是可独立发问的完整问句
    assert '"label"' in CASES_CONTRACT and "能独立发问的完整问句" in CASES_CONTRACT
    # 不得与 ask_user 混用（那是缺口径/多义时问人）
    assert "缺口径或多义用 ask_user 问人" in CASES_CONTRACT
    # 不得把「事实型/解释型」也拉进来塞推销入口（与常驻「回答体量必须匹配问题」同向）
    assert "事实型/解释型回答、已答完的问题一律不输出" in CASES_CONTRACT
    # 条数不得在常驻段另立一套：剧本正文已有「至多 2 个值得继续深挖的方向」，
    # 常驻段只给外层上限并让路给剧本口径（同一事实两处各写一个数 = 互斥指令）
    assert "至多 2 个" not in CASES_CONTRACT
    assert "剧本有口径按剧本" in CASES_CONTRACT


if __name__ == "__main__":
    pytest.main([__file__, "-q"])


# ── 纯知识/口径问答：最短路径规则（不建旁路通道，只让 agent 少走弯路）───────

if __name__ == "__main__":
    pytest.main([__file__, "-q"])


# ── 子智能体段与原生装载措辞（阶段 C/D 新增的常驻体积）─────────────────
def test_delegate_section_is_omitted_when_there_is_nothing_to_delegate():
    """空生效集**整段不渲染**：给模型一段"可以协调但一个名字都没有"就是空气承诺。"""
    from backend.modules.mind.execution.prompt_composer import _delegate_lines

    assert _delegate_lines([]) == [] and _delegate_lines(None) == []
    lines = _delegate_lines([{"as_bot_key": "chatbi", "display_name": "ChatBI 问数",
                             "description": "业务问数"}])
    text = "\n".join(lines)
    assert "## 可协调的智能体" in text and "ChatBI 问数" in text
    # 委派定位（管家不变、子 agent 只回结论）必须写死在段里，否则模型会把摘要直接抄给用户
    assert "主助手与最终负责人" in text and "子集" in text


def test_delegate_section_stays_within_a_small_footprint():
    """最多 3 个 delegate，整段体积必须远小于一条技能正文（E2BIG 复发的乘法因子）。"""
    from backend.modules.mind.execution.prompt_composer import _delegate_lines

    rows = [{"as_bot_key": f"bot-{i}", "display_name": f"助手{i}",
             "description": "面向特定领域的专项助手" * 6} for i in range(3)]
    text = "\n".join(_delegate_lines(rows))
    assert len(text) < 2000, f"可协调智能体段 {len(text)} 字符，超出预算需重新拍板"


def test_native_skill_wording_points_at_the_cli_skill_tool():
    """阶段 C 双轨：可见集非空时措辞指向 CLI `Skill`，且**不得同时**广告自建取回口。

    两个入口并存 = 模型先读到哪个就调哪个，另一个变死配置（与"正文不常驻"的实测教训同源）。
    """
    from backend.modules.mind.execution.prompt_composer import _routing_lines, _skill_lines

    caps = {"tools": [{"name": "mcp__datahub_skills__load_skill_guide"},
                      {"name": "mcp__datahub_semantic__run_semantic_query"}]}
    skills = [{"name": "data-analysis", "display_name": "数据分析", "intent": "查数分析",
               "description": "契约", "system_prompt": "正文", "requires_any": ["run_semantic_query"]},
              {"name": "screen-builder", "display_name": "大屏", "intent": "做看板",
               "description": "契约", "system_prompt": "正文", "requires_any": ["create_data_screen"]}]
    native = "\n".join(_skill_lines(skills, [], {}, native=True) + _routing_lines(skills, caps, native=True))
    legacy = "\n".join(_skill_lines(skills, [], {}) + _routing_lines(skills, caps))
    assert "`Skill(" in native and "load_skill_guide" not in native
    assert "load_skill_guide" in legacy and "`Skill(" not in legacy


def test_agent_turn_directive_is_empty_when_nothing_pinned():
    """没点名不拼空段（与场景/Studio 目标作业行同一口径）。"""
    from backend.modules.mind.execution.prompt_composer import agent_turn_directive

    assert agent_turn_directive("") == "" and agent_turn_directive("   ") == ""
    text = agent_turn_directive("ChatBI 问数")
    assert "必须" in text and "ChatBI 问数" in text


def test_subagent_prompt_reuses_the_resident_redline_without_duplication():
    """红线段在子 agent prompt 里只出现**一次**：compose 侧已常驻一份，子线程各自一份。

    锁两点：① 子 agent prompt 拼的是同一份常量（不是另写文案，防双写漂移）；
    ② 主提示词不会因为注册了 N 个 agent 而把红线段按 N 倍计入本轮体积
    （AgentDefinition 走 initialize 载荷，不进 --system-prompt 文件）。
    """
    from backend.modules.mind.execution import agent_skills_compat as asc
    from backend.modules.mind.execution.prompt_composer import DATA_SOURCE_BLACKBOX_RULES

    redline = asc.redline_section()
    assert DATA_SOURCE_BLACKBOX_RULES in redline and "## 敏感数据合规" in redline
    prompt = asc.subagent_prompt({"as_bot_key": "chatbi", "display_name": "ChatBI",
                                  "persona": {}, "system_prompt": ""}, redline)
    assert prompt.count(DATA_SOURCE_BLACKBOX_RULES) == 1

    caps = {"tools": [{"name": "mcp__datahub_semantic__run_semantic_query"}]}
    prompt_main = compose_system_prompt(
        {"as_bot_key": "quest", "display_name": "问数", "persona": {}, "system_prompt": "",
         "tools": {}, "skills": [], "chart_enabled": True},
        [{"as_bot_key": "quest", "chart_enabled": True, "tools": {}}],
        "tester", "analyst", skills=[], capabilities=caps, question="本月订单量",
        delegates=[{"as_bot_key": "chatbi", "display_name": "ChatBI 问数", "description": "问数"}])
    assert prompt_main.count(DATA_SOURCE_BLACKBOX_RULES) == 1, "红线段被按 agent 数重复计入主提示词"
    assert len(prompt_main) < PROMPT_CEILING, f"加入可协调段后主提示词超闸门: {len(prompt_main)}"
