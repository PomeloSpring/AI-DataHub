"""skills 工具组 — 技能作业细则的**按需加载口**（渐进披露 progressive disclosure）。

为什么要这个工具：技能正文（SKILL.md body，单份 5~7K 字符）过去由服务端按触发词打分
决定注入哪几份，模型自己没有拉取途径 —— 于是有两个后果：
① 触发词重叠的技能互相抢名额，纯业务问题会白付一份别域的 RUM/大屏细则；
② 名额外的技能只剩一句话 description 常驻，模型想用那份作业口径时**没有任何办法**，
   只能凭浓缩契约作答（口径细节丢失，且这种丢失不可诊断）。

业界口径（Anthropic Agent Skills / MS Agent Framework）是把披露分成三层：
metadata（name+description，常驻）→ instructions（正文，模型判断相关时调 `load_skill`
取回）→ resources（附件，正文里点名才读）。本工具就是第二层，与平台功能动作早已采用的
惰性壳（`list_platform_functions` / `run_platform_function`）同一范式：**按事实自动接入，
不新增第二套授权判断**。

职责边界：
- **只读方法细则，不返回数据行**：正文是"怎么做"的文字，不是查询结果；不经取数执行口，
  也不落任何数据（护栏 §1 约束的是返回数据行的路径）。
- **只回当前助手绑定的技能**：未绑定的剧本属于别的角色/助手，不对外可读；命中不到回
  **可加载清单**（技术名 + 显示名对照，模型照抄任一侧都能命中），不猜名字（与报告模板同一口径）。
  名字只做“同一名字的不同写法”归一（大小写/空白/尾部括号补充说明），**不做包含式模糊**；
  一个名字对应多份时显式报错列候选（宁缺勿错）。
- **正文已在上下文里就不重复下发**：pinned 指定、单职责角色仍走常驻展开，那些回合调本工具
  只会拿到"已在上下文"的说明，省掉整份正文的 token。
- **记账**：每次加载写 `skill_guide` span（加载了哪个、是否已在上下文、正文字数），并把
  实际取回的技能名落进回合上下文（`FETCHED_KEY` → `meta.skills_fetched`，与 compose 落下的
  `meta.skills_loaded`=常驻正文、`guide_block_for_tool` 落下的 `meta.skills_attached`=工具边界
  附带一道供会话侧栏显示）。span 只在观测开启时有，回合 meta 恒有：
  复盘"模型到底有没有读细则"两处都能看，不再依赖观测开关。

正文到达模型的三条通道（同一份细则，一个回合只走第一条命中的）：
1. **常驻**（`prompt_composer`）：只给用户 `/` 点名的技能、只绑 1 个技能的单职责角色 —— 这些场景不能拿产出口径冒险换字数；
   （无人值守链路自 2026-12-07 起不再 `force_all`：全量常驻实测 180,943 字节撞 argv 单参数上限，
   改为与 Chat 同一套渐进披露，固化技能靠 `PINNED_KEY` 必达）
2. **工具边界附带**（`guide_block_for_tool`，由 `compat.guarded` 在首次调用该域工具时挂进结果）：
   多技能角色的常规通道。**实测**（会话 1783069459335/336/337 与 340 的纠正轮）只给一句话契约、
   指望模型自己调 `load_skill_guide`，它一次都没调过 → 口径整轮丢失。工具边界是确定性的：
   用到该域动作就必到，用不到一个字节都不占，且不动系统提示词（提示词缓存也不破）；
3. **模型主动取回**（本工具）：还没动手、但需要先读口径时用（如规划阶段）。
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Annotated, Optional

from backend.modules.mind.execution.sdk_tools.catalog_tools import _text

logger = logging.getLogger(__name__)

# 单次下发的正文上限：技能正文实测 5~7K 字符，留足余量；超限必须**显式标注截断**，
# 不得静默砍尾（模型会以为那份细则就是全文，按残缺口径作业）。
SKILL_GUIDE_MAX_CHARS = 24000

# 与 prompt_composer 的回合决议对接的键（compose 把“本轮已常驻展开的技能名”写回这里）。
# 放在 ctx.extra 而不是 runtime 属性上：ExecutionContext 每回合新建，天然回合级、无跳回合泄漏。
RESIDENT_KEY = "resident_skill_bodies"
# 本回合**模型主动取回**过正文的技能名（与"常驻"是两件事，会话侧栏要分开显示）。
# 为什么另存一份而不是只记 span：观测未开启时 record_span 全链路 no-op（护栏 §9），
# 侧栏与排障就没有事实源；ctx.extra 这份由执行层写进回合 meta，与观测开关无关。
FETCHED_KEY = "fetched_skill_bodies"
# 本回合**随工具结果自动附带**过正文的技能名（工具边界披露：首次调用该域工具时把细则挂在结果里）。
# 这是"正文不常驻提示词"的配套通道：口径在用到那个域的那一刻到达模型，既没调用就不付费。
ATTACHED_KEY = "attached_skill_bodies"
# 本回合已通过工具边界送达的**互斥组**（一份组内细则就够，同组第二份不再附带）。
# 只在进程内使用，不进回合 meta（侧栏要的是"哪份细则到过模型"，组名是实现细节）。
ATTACHED_GROUP_KEY = "attached_skill_groups"
# 本回合**必达**的技能名（无人值守任务固化的既定过程点名）。与 attach_scope 的区别：
# 作用域闸是防“问错域”（业务问题不拿观测剧本），而固化任务点名的是属主真跑通过的域，
# 口径到不了模型就等于让定时任务拿不到口径去产出一份“以为按原过程”的报告 ——
# 所以必达名单直接绕闸（是否绑定仍由 _bound_skill_names 与 load_profile 裁决）。
PINNED_KEY = "pinned_skill_names"

# 本回合**已取回过**的参考剧本（`技能名::key`）。与正文的 FETCHED_KEY 分开记：
# 正文与 ref 是两层资源，正文是否已送达与 ref 该不该再发无关。
REF_FETCHED_KEY = "fetched_skill_refs"


def _ctx():
    from backend.modules.mind.execution.sdk_tools.context import get_execution_context
    return get_execution_context()


def _record_fetched(ctx, name: str, bucket: str | None = None) -> None:
    """把"本回合真取回过这份正文"记进回合上下文（供 secure_sdk 落 meta.skills_fetched）。"""
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict) or not name:
        return
    _append_bucketed(extra, FETCHED_KEY, _bucket_of(ctx, bucket), str(name).strip())


def _record_fetched_ref(ctx, skill: str, key: str, bucket: str | None = None) -> None:
    """把"本回合真取回过这份 ref"记进回合上下文（同回合同一份 ref 不重复下发）。"""
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict) or not skill or not key:
        return
    _append_bucketed(extra, REF_FETCHED_KEY, _bucket_of(ctx, bucket), f"{skill}::{key}")


def _delivered_refs(ctx, bucket: str | None = None) -> set[str]:
    extra = getattr(ctx, "extra", None) or {}
    names = _slot_list(extra, REF_FETCHED_KEY, _bucket_of(ctx, bucket))
    return {str(x) for x in (names or []) if str(x).strip()}


def _runtime(ctx):
    return (getattr(ctx, "extra", None) or {}).get("secure_runtime")


# ── 归属分桶（与子 agent 同源的身份维度）───────────────────────────────
# 三个“已送达”键（RESIDENT / FETCHED / ATTACHED）的身份从 `name` 变成
# `(agent 桶, name)`：子 agent 与主助手跑同一个进程内 MCP server，而正文到达是按线程
# 隔离的 —— 主线程常驻过的那份，子 agent **没看到**。裸名会把子 agent 的取回判成
# “已在上下文”只回一句说明，口径在它那里整轮丢失且全程静默。
# 落地形态沿用 `backend_sessions` 的“按维度分槽”手法：主线程继续用原键（meta.skills_*
# 与侧栏消费的是纯名单，改成 tuple 会把落库与展示格式一起打碎），子线程写 `<键>_by_agent`
# 下的分槽。身份构造口只有一个：`agent_skills_compat.scope_key`。
BY_AGENT_SUFFIX = "_by_agent"


def _bucket_of(ctx, bucket: str | None = None) -> str:
    """本次调用的归属桶：调用方显式给的 > handler 任务上下文 > 主线程。"""
    if bucket:
        return str(bucket)
    from backend.modules.mind.execution.sdk_tools.context import get_agent_scope
    return get_agent_scope()


def _slot_list(extra: dict, key: str, bucket: str) -> list:
    """取（必要时创建）该桶的名单；主线程沿用原键，子线程用 `_by_agent` 分槽。"""
    from backend.modules.mind.execution.agent_skills_compat import MAIN_AGENT_BUCKET
    if bucket == MAIN_AGENT_BUCKET:
        val = extra.get(key)
        if isinstance(val, dict):          # RESIDENT_KEY 的 {"loaded": [...], ...} 形态
            return val.setdefault("loaded", [])
        if isinstance(val, list):
            return val
        extra[key] = []
        return extra[key]
    slot = extra.get(key + BY_AGENT_SUFFIX)
    if not isinstance(slot, dict):
        slot = {}
        extra[key + BY_AGENT_SUFFIX] = slot
    bucket_list = slot.get(bucket)
    if not isinstance(bucket_list, list):
        bucket_list = []
        slot[bucket] = bucket_list
    return bucket_list


def _append_bucketed(extra: dict, key: str, bucket: str, value: str) -> None:
    if not value:
        return
    bucket_list = _slot_list(extra, key, bucket)
    if value not in bucket_list:
        bucket_list.append(value)


def _bound_skill_names(ctx) -> list[str]:
    """本会话生效 AS-BOT 绑定的技能名（唯一口径 = as_bots.collect_skill_names）。

    取的是 policy.as_bot 原文，不取 compose 时算出的装载列表 —— 后者是"本轮展开了哪几份
    正文"的决议结果，用它当可加载集合会把"因名额未展开"的技能误判成不可加载。
    """
    from backend.modules.mind.execution import as_bots
    runtime = _runtime(ctx)
    as_bot = getattr(getattr(runtime, "policy", None), "as_bot", None)
    if not isinstance(as_bot, dict):
        return []
    return [str(n) for n in as_bots.collect_skill_names([as_bot]) if str(n).strip()]


def _delivered_skill_names(ctx, bucket: str | None = None) -> list[str]:
    """该归属桶内正文已经到达模型的技能（常驻 ∪ 取回 ∪ 附带）—— 同一份不重复下发。

    跨桶**不**合并：子 agent 有自己独立的上下文，主线程常驻的那份对它不存在。
    """
    extra = getattr(ctx, "extra", None) or {}
    out: list[str] = []
    for key in (RESIDENT_KEY, FETCHED_KEY, ATTACHED_KEY):
        for n in (_slot_list(extra, key, _bucket_of(ctx, bucket)) or []):
            text = str(n).strip()
            if text and text not in out:
                out.append(text)
    return out


def _turn_question(ctx) -> str:
    """本回合用户问题（轮次起点由 ``secure_sdk`` 写进 ``ctx.extra["question"]``）。空串 = 不知道问什么。"""
    return str((getattr(ctx, "extra", None) or {}).get("question") or "").strip()


def _scope_hits(skill: dict, question: str) -> list[str]:
    """frontmatter `attach_scope` 的作用域词命中（与 triggers 同机制：子串、大小写不敏感）。"""
    q = str(question or "").strip().lower()
    if not q:
        return []
    return [w for w in (str(x).strip() for x in (skill.get("attach_scope") or []))
            if w and w.lower() in q]


#: 名字归一用：尾部括号补充说明（「数据分析（语义层）」→「数据分析」）。
_TRAILING_NOTE_RE = re.compile(r"\s*[\(（\[【][^)）\]】]*[\)）\]】]\s*$")


def _normalize_skill_name(text: str) -> str:
    """把「同一个名字的不同写法」归一：大小写、空白、尾部括号补充说明。

    只归一写法，**不做包含式模糊**（宁缺勿错）：「数据分析」能命中「数据分析（语义层）」，
    但「数据」不会命中任何技能 —— 那等于把模型随手写的半截词绑到某份剧本上。
    """
    s = _TRAILING_NOTE_RE.sub("", str(text or "").strip().lower())
    return re.sub(r"\s+", "", s)


def _skill_aliases(candidate: str) -> list[str]:
    """一个绑定技能可被接受的名字写法：技术名 / display_name / intent 标签。

    读文件事实源（``skill_loader.load_skill``），与 ``as_bots.load_skills`` 同源；``intent``
    只在 frontmatter 里，故从 ``skill_config`` 取。读不到就只剩技术名（错误文案里仍给对照清单）。
    """
    try:
        from backend.modules.mind.config.skill_loader import load_skill
        hit = load_skill(candidate) or {}
    except Exception:  # noqa: BLE001 — 读不到加载器不等于可以猜名字
        hit = {}
    meta = hit.get("skill_config") if isinstance(hit.get("skill_config"), dict) else {}
    raw = [candidate, hit.get("display_name"), hit.get("name"),
           hit.get("intent") or meta.get("intent")]
    return [str(x).strip() for x in raw if str(x or "").strip()]


def _skill_label(candidate: str) -> str:
    """清单里的可读写法 ``技术名（display_name）``—— 模型照抄任一侧都能命中。"""
    try:
        from backend.modules.mind.config.skill_loader import load_skill
        hit = load_skill(candidate) or {}
    except Exception:  # noqa: BLE001
        hit = {}
    name = str(candidate).strip()
    display = str(hit.get("display_name") or "").strip()
    return f"{name}（{display}）" if display and display != name else name


def _resolve_bound(name: str, bound: list[str]) -> tuple[str, list[str], str]:
    """在绑定清单里定位技能名，回 ``(命中技术名, 候选, 档位)``。

    档位：``exact``（技术名 / display_name / intent 逐字相等）→ ``normalized``（仅写法不同：
    大小写、空白、尾部括号补充说明）→ ``ambiguous``（某一档命中多份，不猜）→ ``not_bound``。

    为什么要有归一档：提示词给模型的是 display_name（「数据分析（语义层）」），模型照着写很容易
    去掉括号写成「数据分析」；旧实现只做逐字相等，于是把**写法差异**报成「未绑定到当前助手」，
    把排查方向引到 AS-BOT 绑定配置（实测缺陷，见 tests 里 ``test_handler_accepts_*``）。
    归一只覆盖"同一个名字"，多命中一律回候选由调用方显式报错，不做包含式模糊（宁缺勿错）。
    """
    want = str(name or "").strip()
    if not want:
        return "", [], "not_bound"
    want_low = want.lower()
    want_norm = _normalize_skill_name(want)
    exact: list[str] = []
    normalized: list[str] = []
    for candidate in bound:
        c = str(candidate).strip()
        if not c:
            continue
        aliases = _skill_aliases(c)
        if any(a.lower() == want_low for a in aliases):
            exact.append(c)
        elif any(_normalize_skill_name(a) == want_norm for a in aliases):
            normalized.append(c)
    for hits, reason in ((exact, "exact"), (normalized, "normalized")):
        if len(hits) == 1:
            return hits[0], hits, reason
        if len(hits) > 1:
            return "", hits, "ambiguous"
    return "", [], "not_bound"


def _match_bound(name: str, bound: list[str]) -> str:
    """按名字取绑定技能的技术名；未命中或某一档命中多份一律回空串（不猜）。"""
    hit, _candidates, _reason = _resolve_bound(name, bound)
    return hit


def _record_guide(ctx, *, skill: str, status: str, started_at: float, ref: str = "", **payload) -> None:
    """加载记账：观测未开启即 no-op、绝不抛出（护栏 §9），不影响作答主链路。"""
    try:
        from backend.observability.context import record_span
        record_span(kind="skill_guide", name=f"load_skill_guide:{skill}", status=status,
                    duration_ms=int((time.time() - started_at) * 1000),
                    input_text=json.dumps({"name": skill, **({"ref": ref} if ref else {})},
                                          ensure_ascii=False)[:500],
                    output_text=json.dumps(payload, ensure_ascii=False)[:2000])
    except Exception as e:  # noqa: BLE001
        logger.debug("[skill_tools] skill_guide 记账跳过: %s", e)


def _load_skill_ref(ctx, skill_name: str, ref_key: str, started: float,
                    bucket: str | None = None):
    """取回某份**参考剧本**（渐进披露第三层）。绑定校验已由调用方完成。

    四道硬门（缺一道就是“静默降级”）：
      ① key 必须在该技能 frontmatter 声明的 refs 里 —— 不猜、不按文件名模糊匹配，
         未命中显式列真实 key + when（模型照抄即可自纠）；
      ② 读文件走 `skill_loader.read_skill_ref`（resolve 后必须在技能目录内，防路径穿越）；
         读不到 = 显式报错，不得当空剧本下发；
      ③ 同回合同一份 ref 不重复下发（只回“已送达”说明）；
      ④ 超上限**显式标注截断**，不得静默砍尾（模型会以为那份剧本就是全文）。
    """
    from backend.modules.mind.execution import as_bots
    skill = (as_bots.load_skills([skill_name]) or [{}])[0]
    refs = [r for r in (skill.get("refs") or []) if isinstance(r, dict)]
    if not refs:
        _record_guide(ctx, skill=skill_name, status="rejected", started_at=started,
                      ref=ref_key, reason="no_refs")
        return _text({
            "error": f"技能「{skill_name}」没有声明任何参考剧本（SKILL.md frontmatter 无 refs）。"
                     "本轮只能按已下发的作业细则执行，不得凭空编造一份剧本。",
        }, is_error=True)

    hit = next((r for r in refs if str(r.get("key") or "") == ref_key), None)
    if hit is None:
        _record_guide(ctx, skill=skill_name, status="rejected", started_at=started,
                      ref=ref_key, reason="unknown_ref", available=[r.get("key") for r in refs])
        return _text({
            "error": f"技能「{skill_name}」没有名为「{ref_key}」的参考剧本，不猜。"
                     "可用参考剧本（key — 什么时候读它）："
                     + "；".join(f"{r.get('key')} — {r.get('when') or '（未写 when）'}" for r in refs),
        }, is_error=True)

    token = f"{skill_name}::{ref_key}"
    if token in _delivered_refs(ctx, bucket):
        _record_guide(ctx, skill=skill_name, status="success", started_at=started,
                      ref=ref_key, already_in_prompt=True)
        return _text({
            "name": skill_name,
            "ref": ref_key,
            "already_in_prompt": True,
            "note": "这份参考剧本本回合已取回过，无需重复加载；直接按已注入的口径执行即可。",
        })

    from backend.modules.mind.config.skill_loader import read_skill_ref
    body = read_skill_ref(skill_name, str(hit.get("file") or ""))
    if not body:
        _record_guide(ctx, skill=skill_name, status="error", started_at=started,
                      ref=ref_key, reason="ref_unreadable", file=hit.get("file"))
        return _text({
            "error": f"参考剧本「{ref_key}」已在技能里声明，但读不到文件（{hit.get('file')} 缺失或读取失败）。"
                     "本轮请按已下发的作业细则作答，并如实说明该参考剧本不可用；"
                     "需要它时请让管理员核对技能目录下的 references/ 文件。",
        }, is_error=True)

    truncated = len(body) > SKILL_GUIDE_MAX_CHARS
    if truncated:
        body = body[:SKILL_GUIDE_MAX_CHARS]

    _record_guide(ctx, skill=skill_name, status="success", started_at=started,
                  ref=ref_key, guide_chars=len(body), truncated=truncated,
                  agent_bucket=_bucket_of(ctx, bucket))
    _record_fetched_ref(ctx, skill_name, ref_key, bucket)
    payload = {
        "name": skill_name,
        "ref": ref_key,
        "when": hit.get("when") or "",
        "file": hit.get("file") or "",
        "guide": body,
        "guide_chars": len(body),
        "already_in_prompt": False,
        "note": "以上是参考剧本（口径与方法文字），**不是查询结果**：不得把它当数据引用，"
                "也不得在未真正取数时声称已按该剧本完成分析。",
    }
    if truncated:
        payload["truncated"] = (f"剧本超过 {SKILL_GUIDE_MAX_CHARS} 字符已截断，"
                                "截断部分未下发；如需完整口径请让管理员精简该剧本。")
    return _text(payload)


async def load_skill_guide(args):
    """按需取回本助手已绑定技能的作业细则正文（SKILL.md body）或其某份参考剧本（ref）。"""
    started = time.time()
    ctx = _ctx()
    # 本次调用的发起 agent（主线程 = "__main__"）：由 compat.guarded 从 PreToolUse 注入的
    # 归属字段登记成任务局部 contextvar。正文送达按线程隔离，所以“已送达”判定必须带这一维。
    bucket = _bucket_of(ctx)
    want = str(args.get("name") or "").strip()
    want_ref = str(args.get("ref") or "").strip()
    bound = _bound_skill_names(ctx)

    if not bound:
        _record_guide(ctx, skill=want or "(空)", status="rejected", started_at=started,
                      reason="no_bound_skill")
        return _text({
            "error": "当前助手没有绑定任何技能，没有可加载的作业细则。"
                     "需要该域的专业口径时，请到「AS-BOT 配置」为该助手绑定技能后重试。",
        }, is_error=True)

    if not want:
        _record_guide(ctx, skill="(空)", status="rejected", started_at=started,
                      reason="empty_name")
        return _text({"error": "需要指明技能名；本会话可加载："
                              + "、".join(_skill_label(c) for c in bound)},
                     is_error=True)
    hit, candidates, reason = _resolve_bound(want, bound)
    if not hit:
        if reason == "ambiguous":
            # 名字在绑定清单里对应多份：不猜，显式列候选（否则等于随机挑一份剧本）
            _record_guide(ctx, skill=want, status="rejected", started_at=started,
                          reason="ambiguous", candidates=candidates)
            return _text({
                "error": f"技能名「{want}」在本助手绑定的技能里对应多份"
                         f"（{'、'.join(_skill_label(c) for c in candidates)}），不猜。"
                         "请用「意图识别与技能分诊」表里反引号中的技能名，"
                         "或「已绑定技能」清单里方括号中的技能名重试。",
            }, is_error=True)
        # 真未绑定 = 属于别的助手/角色的剧本，不下发；给可加载清单而不是模糊猜一个。
        # 清单写成「技术名（显示名）」对照：模型照抄任一侧都能命中，不必再猜中文简称。
        _record_guide(ctx, skill=want, status="rejected", started_at=started,
                      reason="not_bound", bound=bound)
        return _text({
            "error": f"当前助手没有名为「{want}」的技能（未绑定到当前助手，不加载未绑定的作业细则）。"
                     f"可加载：{'、'.join(_skill_label(c) for c in bound)}",
        }, is_error=True)

    if want_ref:
        # 指定了 ref：只取那一份参考剧本，**不**走正文的“已送达就不重发”短路 ——
        # 正文与 ref 是两层资源，正文到没到与这份剧本该不该发无关。
        return _load_skill_ref(ctx, hit, want_ref, started, bucket)

    if hit in _delivered_skill_names(ctx, bucket):
        # 正文本轮已到达模型（提示词常驻，或已随某个工具结果附带，或此前已取回）：
        # 再下发一份纯属重复占位，直接告诉模型不必调
        _record_guide(ctx, skill=hit, status="success", started_at=started,
                      already_in_prompt=True)
        return _text({
            "name": hit,
            "already_in_prompt": True,
            "note": "该技能本轮的作业细则已随系统提示词或工具结果下发，无需重复加载；"
                    "直接按已注入的口径执行即可。",
        })

    from backend.modules.mind.execution import as_bots
    skill = (as_bots.load_skills([hit]) or [{}])[0]
    body = str(skill.get("system_prompt") or "").strip()
    if not body:
        _record_guide(ctx, skill=hit, status="error", started_at=started, reason="empty_body")
        return _text({
            "error": f"技能「{hit}」已绑定但读不到作业细则正文（文件缺失或 DB 覆盖为空）。"
                     "本轮请按通用分析口径作答，并在回答里如实说明该技能细则不可用。",
        }, is_error=True)

    truncated = len(body) > SKILL_GUIDE_MAX_CHARS
    if truncated:
        body = body[:SKILL_GUIDE_MAX_CHARS]

    # requires_any 未授权的工具要点名提醒：细则里写着的动作本会话调不到，不说明就是诱导。
    # 口径只读 policy.allowed（与逐工具授权同源），按最后一段工具名比（与 compat 的 ceiling 判定同口径），
    # 不列服务器白名单 —— 白名单会随新服务器漂移。
    allowed = set(getattr(getattr(_runtime(ctx), "policy", None), "allowed", ()) or ())
    needs = [str(x).strip() for x in (skill.get("requires_any") or []) if str(x).strip()]
    missing = [n for n in needs if not any(str(a).rsplit("__", 1)[-1] == n for a in allowed)] if allowed else []

    _record_guide(ctx, skill=hit, status="success", started_at=started,
                  guide_chars=len(body), truncated=truncated, missing_requires=missing,
                  agent_bucket=bucket)
    _record_fetched(ctx, hit, bucket)
    payload = {
        "name": hit,
        "display_name": skill.get("display_name") or hit,
        "description": skill.get("description") or "",
        "guide": body,
        "guide_chars": len(str(skill.get("system_prompt") or "").strip()),
        "already_in_prompt": False,
        "note": "以上是作业细则（方法文字），**不是查询结果**：不得把它当数据引用，"
                "也不得在未真正取数时声称已按该技能完成分析。",
    }
    scope = [str(x).strip() for x in (skill.get("attach_scope") or []) if str(x).strip()]
    question = _turn_question(ctx)
    if scope and question and not _scope_hits(skill, question):
        # 显式取回不拒绝（用户/模型可能确实要读全文），但必须点明“本轮问题不在该作用域”，
        # 否则这份细则会被当成这个业务问题的作业口径（历史缺陷：业务取数被观测剧本带偏）。
        payload["scope_note"] = (
            "⚠ 本轮问题未命中该技能的作用域（" + "、".join(scope[:8]) + " 等）："
            "它只管站点网页端的观测数据，案例/订单/客户等内容型业务取数不属于它。"
            "若这其实是业务取数问题，请改用业务数据分析技能，不要把观测数据当业务数字。")
    if truncated:
        payload["truncated"] = (f"正文超过 {SKILL_GUIDE_MAX_CHARS} 字符已截断，"
                                "截断部分未下发；如需完整口径请让管理员精简该技能。")
    if missing:
        payload["requires_missing"] = missing
        payload["requires_note"] = (f"该细则提到的工具 {'/'.join(missing)} 本会话未授权，"
                                    "照做会失败；请改用已授权通道并如实说明限制。")
    return _text(payload)


def _record_attached(ctx, name: str, group: str = "", bucket: str | None = None) -> None:
    """把"本回合已随工具结果附带过这份正文"记进回合上下文（供 secure_sdk 落 meta.skills_attached）。"""
    extra = getattr(ctx, "extra", None)
    if not isinstance(extra, dict) or not name:
        return
    _append_bucketed(extra, ATTACHED_KEY, _bucket_of(ctx, bucket), str(name).strip())
    if group:
        _append_bucketed(extra, ATTACHED_GROUP_KEY, _bucket_of(ctx, bucket), group)


def _delivered_groups(ctx, bucket: str | None = None) -> list[str]:
    """该归属桶已附带过细则的互斥组名（同组第二份不再下发，理由见 guide_block_for_tool）。"""
    extra = getattr(ctx, "extra", None) or {}
    return [str(g) for g in (_slot_list(extra, ATTACHED_GROUP_KEY, _bucket_of(ctx, bucket)) or [])
            if str(g).strip()]


def guide_block_for_tool(ctx, tool_suffix: str, bucket: str | None = None) -> str:
    """工具边界披露：本回合**首次**用到某域的工具时，返回该域技能的作业细则块（无匹配回空串）。

    为什么在这里给而不是写进系统提示词：提示词常驻是"每回合都为可能不发生的任务付费"，
    而实测（会话 1783069459335/336/337 与 340 的纠正轮）证明反过来——只给一句话契约、
    让模型自己调 `load_skill_guide`，它一次都没调过，口径整轮丢失。工具边界是**确定性**的
    第三方：用到该域的动作就必到，用不到就一个字节都不占，且不动系统提示词（提示词缓存也不破）。

    域→技能的绑定沿用 frontmatter `requires_any`（与 `_select_skill_bodies` 的能力门控、
    `load_skill_guide` 的缺工具提醒同一份口径），不另造第二套映射。

    作用域（frontmatter `attach_scope`，可选）是**同一个工具被多个域共用**时的隔离闸：
    声明了它且本轮问题一个词都没命中 → 不附带（如「案例有多少」不该拿到 ARMS 观测口径）。
    这是“问错域”的隔离，不是对失败的降级：正文可由模型显式取回，取回时会被提示作用域不符。
    固化任务点名的必达技能（`PINNED_KEY`）不受此闸限制 —— 它点名的是属主真跑通过的域。
    """
    if not tool_suffix:
        return ""
    bound = _bound_skill_names(ctx)
    if not bound:
        return ""
    bucket = _bucket_of(ctx, bucket)
    delivered = set(_delivered_skill_names(ctx, bucket))
    delivered_groups = set(_delivered_groups(ctx, bucket))
    pinned = {str(x).strip() for x in ((getattr(ctx, "extra", None) or {}).get(PINNED_KEY) or [])
              if str(x).strip()}
    from backend.modules.mind.execution import as_bots
    for name in bound:
        if name in delivered:
            continue
        skill = (as_bots.load_skills([name]) or [{}])[0]
        scope = [str(x).strip() for x in (skill.get("attach_scope") or []) if str(x).strip()]
        question = _turn_question(ctx)
        if scope and question and not _scope_hits(skill, question) and name not in pinned:
            # 作用域外不附带。典型场景：ARMS 可观测与业务数据分析共用 run_semantic_query，
            # 「案例有多少」这类业务取数问题不该拿到观测口径（历史缺陷：业务问题被 RUM 剧本带偏）。
            # 问题为空时不判（宁附带也不静默丢口径）；模型仍可显式 load_skill_guide 取回，
            # 那里会写明“本轮问题不在该技能作用域”，不会把两份口径混成一份。
            logger.debug("[skill_tools] 技能 %s 不在本轮问题作用域内，跳过附带", name)
            continue
        group = str(skill.get("exclusive_group") or "").strip()
        if group and group in delivered_groups:
            # 同域互斥剧本（如「知识问答」与「数据分析」）只发一份：两份口径同时进上下文
            # 就是让答案取决于模型先读到哪条（与 prompt_composer 规则 5 同一理由）。
            continue
        needs = {str(x).strip() for x in (skill.get("requires_any") or []) if str(x).strip()}
        if tool_suffix not in needs:
            continue
        body = str(skill.get("system_prompt") or "").strip()
        if not body:
            # 细则读不到 = 该技能配置有问题，模型有权知道（不静默当"没有这一域"）
            return (f"⚠ 技能「{name}」的作业细则未能随本次结果下发（SKILL.md 正文为空或读取失败）。"
                    "请让管理员核对该技能文件，本轮只能按概述执行。")
        truncated = len(body) > SKILL_GUIDE_MAX_CHARS
        if truncated:
            body = body[:SKILL_GUIDE_MAX_CHARS]
        _record_attached(ctx, name, group=group, bucket=bucket)
        _record_guide(ctx, skill=name, status="success", started_at=time.time(),
                      attached_via_tool=tool_suffix, guide_chars=len(body), truncated=truncated)
        title = str(skill.get("display_name") or name)
        note = ("以上是该域的作业细则（方法文字，**不是查询结果**，不得当数据引用）。"
                "本轮首次用到该域工具时自动附带，无需再调 load_skill_guide；"
                "请按细则核对刚才这一步的口径，不符合就先修正再答复用户。")
        if truncated:
            note += f"（正文超过 {SKILL_GUIDE_MAX_CHARS} 字符已截断，截断部分未下发）"
        return f"## 技能作业细则 · {title}\n{note}\n\n{body}"
    return ""


def named_guide_block(ctx, name: str, *, note: str = "", bucket: str | None = None) -> str:
    """按**技能名**取作业细则块（handler 自己在拒收时点名，不靠工具边界匹配）；不给回空串。

    与 ``guide_block_for_tool`` 的区别与理由：那份靠 frontmatter ``requires_any`` 与本次
    调用的工具名匹配，而**错误结果根本走不到那里** —— ``compat.guarded`` 对 ``isError``
    提前 return（只保留第一个文本块），``attach_to_result`` 不会被调用。所以"被拒收的
    那一刻必须拿到口径"这条只能由 handler 自己放进结果里。

    未绑定当前助手 → 回空串（与 ``load_skill_guide`` 同一口径：别的角色的剧本不外借）；
    名字对应多份时同样回空串（不猜）；本回合已送达过 → 也回空串（不重复付费）。调用方给的业务契约必须**自足**，
    不得依赖本函数一定送达。
    """
    hit = _match_bound(name, _bound_skill_names(ctx))
    bucket = _bucket_of(ctx, bucket)
    if not hit or hit in _delivered_skill_names(ctx, bucket):
        return ""
    from backend.modules.mind.execution import as_bots
    skill = (as_bots.load_skills([hit]) or [{}])[0]
    body = str(skill.get("system_prompt") or "").strip()
    if not body:
        return ""
    truncated = len(body) > SKILL_GUIDE_MAX_CHARS
    if truncated:
        body = body[:SKILL_GUIDE_MAX_CHARS]
    group = str(skill.get("exclusive_group") or "").strip()
    _record_attached(ctx, hit, group=group, bucket=bucket)
    _record_guide(ctx, skill=hit, status="success", started_at=time.time(),
                  attached_via="handler", guide_chars=len(body), truncated=truncated)
    title = str(skill.get("display_name") or hit)
    head = note or "以上是该技能的作业细则（方法文字，**不是查询结果**，不得当数据引用）。"
    if truncated:
        head += f"（正文超过 {SKILL_GUIDE_MAX_CHARS} 字符已截断，截断部分未下发）"
    return f"## 技能作业细则 · {title}\n{head}\n\n{body}"


def attach_to_result(ctx, tool_suffix: str, result, max_chars: int | None = None,
                     bucket: str | None = None):
    """工具边界披露的**接线点**：`compat.guarded` 在工具成功返回后调用，把该域细则挂到结果尾部。

    读细则失败**不掩藏**（no-silent-degradation §1）：不因此把成功的工具调用判成失败（那是拿
    口径问题掩盖业务结果），但在同一个结果里显式写明"细则没送达"，模型与复盘都能看到。
    ``max_chars`` 是业务结果与细则的总字符上限；细则放不下时显式截断并提示按需取回。
    """
    try:
        block = guide_block_for_tool(ctx, tool_suffix, bucket=bucket)
    except Exception:  # noqa: BLE001 — 附件失败不得改写字典外的业务结果
        logger.exception("[skill_tools] 作业细则附带失败: %s", tool_suffix)
        block = (f"⚠ 技能「{tool_suffix}」所属域的作业细则未能随本次结果下发（服务端读取异常，"
                 "已记录日志）。本轮只能按系统提示词里的一句话契约执行；"
                 "需要完整口径时调 `load_skill_guide` 取回，并在答复里如实说明细则不可用。")
    if not block or not isinstance(result, dict):
        return result
    content = result.get("content")
    if not isinstance(content, list):
        content = []
        result["content"] = content
    if max_chars is not None:
        used = sum(len(str(item.get("text") or "")) for item in content
                   if isinstance(item, dict))
        remaining = max_chars - used
        if remaining <= 0:
            return result
        if len(block) > remaining:
            marker = "…（技能细则因工具结果预算已截断；完整细则请按需 load_skill_guide）"
            block = (block[:max(0, remaining - len(marker))] + marker
                     if remaining >= len(marker) else "…" * remaining)
            result["guide_truncated"] = True
    content.append({"type": "text", "text": block})
    return result


TOOL_SPECS = [
    {"name": "load_skill_guide",
     "description": (
         "按需加载**技能作业细则**或它的**参考剧本**。系统提示词的「已绑定技能」清单每项只给一句话契约（正文不常驻）；"
         "本回合首次调用某域的工具时，该域细则会**自动附在工具结果里**，通常你不需要调本工具。"
         "只有在动手之前就想读完整口径（规划剧本、校验清单）时才调；"
         "参数 name 用「意图识别与技能分诊」表里反引号中的技能名，或「已绑定技能」清单里方括号中的技能名"
         "（如 `data-analysis`），**不要自己另起一个中文简称**（如把「数据分析（语义层）」写成「数据分析」）。"
         "可选参数 ref：只取该技能某一份**参考剧本**（key 见「已绑定技能」行里的「参考剧本」清单，如 "
         "`churn-retention`）；给了 ref 就只回那份剧本、不回正文，key 写错会显式列出真实 key。"
         "边界：返回的是方法细则文本，**不是数据**，不得当作查询结果引用；"
         "只回当前助手已绑定的技能，未绑定会被拒并回可加载清单（不猜名字）；"
         "本轮已送达过（常驻、随工具结果附带、或此前取回）的正文/剧本不必再调（重复下发只是占位）。"),
     "schema": {
         "name": Annotated[str, "技能名（分诊表反引号里或技能清单方括号里的那个名字，如 `data-analysis`；不是 id）"],
         "ref": Annotated[Optional[str], "可选：只取该技能的某一份参考剧本（key 取自「已绑定技能」行的「参考剧本」清单）"],
     },
     "handler": load_skill_guide},
]


def build_skill_server(backend: str = "qoder", tool_names=None):
    """构建 skills 进程内 MCP server（qoder / claude）。tool_names 给定时按逐工具粒度注册。"""
    from backend.modules.mind.execution.sdk_tools.compat import make_server, make_tool

    specs = list(TOOL_SPECS)
    if tool_names is not None:
        selected = set(tool_names)
        specs = [s for s in specs if s["name"] in selected]
    if not specs:
        return None
    tools = [make_tool(backend, s["name"], s["description"], s["schema"], s["handler"],
                       annotations={"readOnlyHint": True}) for s in specs]
    return make_server(backend, "datahub_skills", tools)
