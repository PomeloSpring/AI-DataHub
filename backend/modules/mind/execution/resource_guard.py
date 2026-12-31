"""工具资源的服务端身份边界；工具授权不等于数据源或工作空间授权。"""
from backend.common.role_names import is_admin_role
import json
import logging

from backend.common.db import execute_query

logger = logging.getLogger(__name__)

IDENTITY_FIELDS = {"user_id", "username", "workspace_id", "decided_by", "proposed_by", "user_role"}


def reject_identity(value):
    if isinstance(value, dict):
        if IDENTITY_FIELDS & value.keys():
            raise PermissionError("工具不能指定执行身份或工作空间")
        for v in value.values():
            reject_identity(v)
    elif isinstance(value, list):
        for v in value:
            reject_identity(v)


class ResourceScopeError(PermissionError):
    """可直接提示用户的资源选择错误；不得包含物理标识或原始异常。"""


# 逐图自解析数据源的直建大屏工具（业务名定源，聚合会话下不要求先选会话源）
_SCREEN_SOURCE_TOOLS = ("create_data_screen", "update_data_screen_chart", "update_data_screen")
# 需要「先定位到某块看板，再按内容级权限裁决」的工具；list_data_screens 不在此列（无目标）
_DASHBOARD_TARGET_TOOLS = ("get_data_screen", "update_data_screen_chart",
                           "update_data_screen", "delete_data_screen")
_DASHBOARD_WRITE_TOOLS = tuple(n for n in _DASHBOARD_TARGET_TOOLS if n != "get_data_screen")


def bind_resources(ctx, policy):
    """每次从共享库解析范围：AS-BOT 不持有数据源边界，范围=用户角色授权（唯一裁决层）。

    AS-BOT 必须依托用户或工作空间使用，数据源权限始终跟随用户角色（RLS/列级按真实用户施加）。
    工作空间不再绑定数据源（adh_workspace_datasources 已退役为冻结表，不被消费）。
    无唯一候选不猜源，已选源失效不静默切换；空角色授权 fail-closed（admin 同样纯角色）。
    system 工具组授权是**能力叠加**（admin 专属的系统能力面，域规则更新）：
    不屏蔽业务数据源继承，只额外提供系统资源（系统本体/系统工具/系统源 0）的访问权。
    """
    from backend.core.role_service import role_service
    # fail-closed(护城河 RBAC): 空角色授权不解释为全量; admin 不 bypass, 同样纯角色裁决。
    allowed = set(role_service.get_user_allowed_datasources(ctx.user_id, ctx.workspace_id))
    # 无数据源本体生成任务（目标数据源可选，如桌面端软件业务本体）：绑定里 no_datasource=True，
    # 会话源必须保持 0（无业务源的纯业务描述本体），不得被“唯一授权源自动选定”或站点重算改写：
    # 否则工具侧会拿被改写的源去办同绑定 datasource_id=0 不符而拒，草案也会错挂到某个业务源。
    task_binding = (ctx.extra or {}).get("task_binding") or {}
    no_source_task = (task_binding.get("kind") == "ontology_generate"
                      and bool(task_binding.get("no_datasource")))
    if ctx.datasource_id and ctx.datasource_id not in allowed:
        raise ResourceScopeError("当前用户无权使用该数据源，请选择已授权数据源")
    if not no_source_task and not ctx.datasource_id and len(allowed) == 1:
        ctx.datasource_id = next(iter(allowed))
    # 会话站点是作用域的**权威**（与 chat_service._apply_session_site 同口径）：选定站点后
    # 重算生效源，陈旧/默认的 datasource_id 不得静默胜出（历史缺陷：选英国站点却因前端
    # 带着自动选中的 prd-cn 而查了中国库，提示词又说“会话站点=英国”，中数据被答成英国）。
    # 候选仍局限 allowed 内，不新增越权可能；站点内多源/聚合态时归 0，由工具侧参数逐查询解析。
    if not no_source_task and ctx.extra.get("site_code"):
        try:
            from backend.core.site_service import session_source_for_site
            ctx.datasource_id = int(session_source_for_site(
                ctx.extra["site_code"], sorted(allowed)) or 0)
        except Exception as e:  # noqa: BLE001 — 拓扑不可用时不阻断主链路，由下游 fail-loud
            logger.debug("[resource_guard] session site source derivation skipped: %s", e)
    ctx.extra["bound_knowledge_base_ids"] = list(policy.as_bot.get("knowledge_base_ids") or [])
    # 可查站点 = 上述授权集的**派生视图**（不是第二套「谁能查什么」判断），
    # 供提示词注入与工具侧 site 参数解析共用，避免两处各自查库产生口径分叉。
    if "authorized_sites" not in ctx.extra:
        try:
            from backend.core.site_service import authorized_sites
            ctx.extra["authorized_sites"] = authorized_sites(
                ctx.user_id, ctx.workspace_id)
        except Exception as e:  # noqa: BLE001 — 站点拓扑不可用时不阻断取数主链路（旁路 no-op）
            logger.debug("[resource_guard] authorized sites unavailable: %s", e)
            ctx.extra["authorized_sites"] = []
    return allowed


def assert_ontology_draft_scope(ctx) -> int:
    """『生成本体模型』草案工具(generate/save_ontology_draft)的域约束，返回目标源 id（0=系统域）。

    系统域（ctx.datasource_id<=0）维持 AS-BOT 自主可用（as-bot-system-waker §4）；
    业务源仅限**任务绑定会话**（ctx.extra["task_binding"] == {"kind": "ontology_generate",
    "datasource_id": target}，由 datacatalog /generate 端点服务端注入，LLM 不可见不可伪造），
    且目标源必须在用户角色授权集内（fail-closed：空授权集不放行）。
    其余任何情形一律拒绝，不静默回退到系统域。
    """
    from backend.core.role_service import role_service
    target = int(getattr(ctx, "datasource_id", 0) or 0)
    if target <= 0:
        return 0
    binding = (getattr(ctx, "extra", None) or {}).get("task_binding") or {}
    if (binding.get("kind") != "ontology_generate"
            or int(binding.get("datasource_id") or 0) != target):
        raise ResourceScopeError(
            "业务数据源的本体草案生成仅限『生成本体模型』任务会话，请在本体建模页发起生成任务")
    allowed = set(role_service.get_user_allowed_datasources(ctx.user_id, ctx.workspace_id))
    if target not in allowed:
        raise ResourceScopeError("当前用户无权使用该数据源，请选择已授权数据源")
    return target


def validate_knowledge_binding(ids):
    """知识库权限只来自 AS-BOT；状态与接入通道仍实时校验，空绑定明确拒绝。

    为何要同时校 `kb_type`：旧实现只看 status，于是绑一个未接入检索通道的库（如 local）
    能绑成功、配置页看着正常，而检索时 `WHERE kb_type='qmind'` 把它静默过滤 ——
    “配了没用”的空承诺（与 menu-permission-sync 同一类漂移）。现在绑定即拒并说清原因。
    类型清单唯一真值源 = `rag.providers.supported_kb_types()`，不得在这里另写一份。
    """
    if not ids:
        raise ResourceScopeError("当前 AS-BOT 未绑定知识库")
    from backend.modules.mind.rag.providers import provider_for, supported_kb_types

    marks = ','.join(['%s'] * len(ids))
    rows = execute_query(f"SELECT id, name, kb_type FROM adh_knowledge_bases WHERE id IN ({marks}) "
                         "AND status='active'", tuple(ids))
    found = {r['id'] for r in rows}
    missing, extra = set(ids) - found, found - set(ids)
    # 严格相等：缺失=绑定漂移；越界返回=IN 过滤失效(越权读)，均 fail-loud 不静默
    if missing or extra:
        raise ResourceScopeError(
            f"AS-BOT 绑定的知识库校验失败: 缺失/未启用 {sorted(missing)}，越界返回 {sorted(extra)}，请检查 AS-BOT 知识库绑定")
    unreadable = [str(r.get("name") or r["id"]) for r in rows
                  if provider_for(r) is None or not provider_for(r).capabilities.read]
    if unreadable:
        raise ResourceScopeError(
            f"绑定的知识库没有已接入的检索通道：{'、'.join(unreadable)}。"
            f"本批支持：{', '.join(supported_kb_types())}；请在系统配置里改用已接入类型的知识库，"
            "或由管理员解除该绑定（绑了也不会被检索，不能假装可用）")


def validate_tool_resources(ctx, qualified_name, args):
    if not isinstance(args, dict):
        raise ValueError("工具参数必须是对象")
    runtime = ctx.extra["secure_runtime"]
    # 文件与自定义工具参数是内容数据，不能把文件正文解析成权限参数。
    name = qualified_name.rsplit("__", 1)[-1]
    if qualified_name.startswith("mcp__datahub_workspace__"):
        return dict(args)
    reject_identity(args)
    if qualified_name.startswith("mcp__external_"):
        return dict(args)
    # 提问工具（ask_user）不是数据工具：不读数据源、不返回数据行、不做任何写动作，
    # 因此不绑定会话资源、不要求先选定数据源、不触发 _check_source。若走通用路径，
    # “没选会话源”会被报成资源错误，而提问本身与数据源无关（它在澄清取数口径）。
    if qualified_name.startswith("mcp__datahub_ask__"):
        return dict(args)
    available_sources = bind_resources(ctx, runtime.policy)
    from backend.modules.mind.execution.tool_policy import is_system_scope
    system_scope = is_system_scope(runtime.policy)  # 能力叠加：附加系统资源面，不屏蔽业务域
    # 供 list_datasources 业务投影返回授权集内全部候选（仅名称，不含 id，守 §7）。
    ctx.extra["available_datasource_ids"] = sorted(available_sources or [])
    # 数据源作用域：角色授权集 ∪ 系统源(0，仅 system 能力时)。
    source_scope = set(available_sources or [])
    if system_scope:
        source_scope.add(0)
    if ctx.datasource_id:
        source_scope.add(int(ctx.datasource_id))
    # 查询工具：LLM 用业务名（站点名或源名）在授权集内选源（不持有 id）。解析后作为
    # 生效源；丢弃任何模型传入/历史残留的 datasource_id，一律以服务端解析/会话源为准注入。
    batch_self_resolved = False
    if qualified_name.startswith("mcp__datahub_query__") and name in ("execute_sql", "check_sql"):
        chosen_name = args.get("datasource")
        chosen_site = args.get("site")
        batch_sites = _norm_name_list(args.get("sites"))
        batch_sources = _norm_name_list(args.get("datasources"))
        args = {k: v for k, v in args.items()
                if k not in ("datasource", "datasource_id", "site")}
        if isinstance(chosen_site, str) and chosen_site.strip():
            ctx.datasource_id = _resolve_site_arg(
                chosen_site.strip(), available_sources, ctx.model_id,
                object_key=str(args.get("object") or ""))
            source_scope.add(int(ctx.datasource_id))
        elif isinstance(chosen_name, str) and chosen_name.strip():
            ctx.datasource_id = _resolve_authorized_source(chosen_name.strip(), available_sources)
            source_scope.add(int(ctx.datasource_id))
        if batch_sites or batch_sources:
            # 服务端扇出（多站一次调用内并发）：每个业务名都在**角色授权集内**预演解析，
            # 越权/无名即拒（错因含候选名，引导 ask_user，不猜）；不回写会话生效源——
            # 一次批量查询不应改变会话范围，具体 id 由 handler 在各子任务内再解一次。
            for value in batch_sites:
                _resolve_site_arg(value, available_sources, ctx.model_id)
            for value in batch_sources:
                _resolve_authorized_source(value, available_sources)
            batch_self_resolved = True
        if ctx.datasource_id:
            args = {**args, "datasource_id": ctx.datasource_id}
    elif name == "run_semantic_query":
        # 语义批量 `intents_json` 逐项显式带 site/datasource 时，预演解析合法性（越权即拒）
        # 且不回写会话 ctx.datasource_id；全部自解析才标记 batch_self_resolved。
        raw_intents = args.get("intents_json")
        if raw_intents is not None and not (
                isinstance(raw_intents, str) and not raw_intents.strip()):
            try:
                parsed_items = json.loads(raw_intents) if isinstance(raw_intents, str) else raw_intents
            except ValueError:
                parsed_items = None
            if isinstance(parsed_items, dict):
                parsed_items = [parsed_items]
            if isinstance(parsed_items, list) and parsed_items:
                all_explicit = True
                for item in parsed_items:
                    if not isinstance(item, dict):
                        all_explicit = False
                        continue
                    s_ref = str(item.get("site") or "").strip()
                    d_ref = str(item.get("datasource") or "").strip()
                    if s_ref:
                        _resolve_site_arg(s_ref, available_sources, ctx.model_id,
                                          object_key=str(item.get("object") or ""))
                    elif d_ref:
                        _resolve_authorized_source(d_ref, available_sources)
                    else:
                        all_explicit = False
                if all_explicit:
                    batch_self_resolved = True
        else:
            raw_intent = args.get("intent_json")
            intent_dict = None
            if isinstance(raw_intent, dict):
                intent_dict = raw_intent
            elif isinstance(raw_intent, str) and raw_intent.lstrip().startswith("{"):
                try:
                    intent_dict = json.loads(raw_intent)
                except ValueError:
                    intent_dict = None
            top_s = str(args.get("site") or "").strip()
            top_d = str(args.get("datasource") or "").strip()
            in_s = str((intent_dict or {}).get("site") or "").strip() if isinstance(intent_dict, dict) else ""
            in_d = str((intent_dict or {}).get("datasource") or "").strip() if isinstance(intent_dict, dict) else ""
            if top_s or in_s:
                _obj_ref = str(args.get("object") or (intent_dict or {}).get("object") or "")
                _resolve_site_arg(top_s or in_s, available_sources, ctx.model_id,
                                  object_key=_obj_ref)
                batch_self_resolved = True
            elif top_d or in_d:
                _resolve_authorized_source(top_d or in_d, available_sources)
                batch_self_resolved = True
    elif name == "query_dataset":
        # 数据集自带可用数据源范围（adh_datasets.available_datasources）：生效源由
        # dataset_service 在「可用范围 ∩ 角色授权集」内按 site/datasource 业务名解析，
        # 因此**不回写会话源**（选一个数据集不应顺带改会话的取数范围），并丢弃任何
        # 模型传入/历史残留的 datasource_id（§7 黑盒：LLM 拿不到真实值，传了只会越权）。
        args = {k: v for k, v in args.items() if k != "datasource_id"}
    for value in args.values():
        if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except ValueError:
                continue
            reject_identity(parsed)
            _check_source(parsed, source_scope)
    _check_source(args, source_scope)
    if system_scope:
        if name in ("system_usage", "system_overview") and not is_admin_role(ctx.user_role):
            raise PermissionError("系统工具仅允许管理员")
    # 直建大屏逐图定源（`site`/`datasource` 业务名，只在角色授权集内解析，越权即拒）。
    # 会话没有单一源（授权集含多个源且未选定站点、或站点内多源）时不得一刀切拦死：
    # 否则 Chat 里建屏永远卡在“请先在会话中选择”，而文案看着像权限问题
    # （历史缺陷 2026-11-17：analyst 角色授权 2 个源 → 建屏 100% 被本闸门退回）。
    # 放行不放宽：上面已把每个显式引用预演解析一次（越权/无名即拒、文案含候选名），
    # handler 的 `resolve_screen_source` 无显式源时 **fail-loud** 要求指定，绝不猜源。
    screen_self_resolved = False
    if name in _SCREEN_SOURCE_TOOLS:
        for kind, ref in _screen_explicit_refs(args):
            if kind == "site":
                _resolve_site_arg(ref, available_sources, ctx.model_id)
            else:
                _resolve_authorized_source(ref, available_sources)
        screen_self_resolved = True
    if not system_scope and name in ("get_metrics", "knowledge_search", "run_semantic_query",
                                     *_SCREEN_SOURCE_TOOLS, "execute_sql", "check_sql"):
        if not ctx.datasource_id:
            if not available_sources:
                raise ResourceScopeError("当前用户角色没有已授权数据源，请检查角色数据源授权")
            # 会话站点是聚合态（全球）时 ctx.datasource_id 合法地为 0（=逐站编排 /
            # 读全局共享字典），不是"未选会话源"。历史缺陷：此闸门先于 handler 把带
            # site 的 run_semantic_query 退回"请先在会话中选择"，使全部站点（聚合态）的逐站编排能力
            # 形同虚设（只有 execute_sql/check_sql 在上方 131-143 提前解析了 site）。
            from backend.core.site_service import is_aggregate_site
            aggregate = is_aggregate_site((ctx.extra or {}).get("site_code") or "")
            # 逐查询自解析源的工具在聚合态放行，交各自 handler 逐查询裁决：
            #   run_semantic_query 自带 intent.site/datasource 解析（授权集内）+ validate_binding
            #   兜底鉴权；get_metrics/knowledge_search 读全局共享字典（datasource_id=0）；
            #   list_datasets/query_dataset 按数据集可用范围∩授权集自解析（不依赖会话源）。
            # 授权仍 fail-closed：_resolve_datasource_arg 只在 available 内解析，不放宽越权。
            if batch_self_resolved:
                # 扇出调用的每个源名已在授权集内预演解析（见上），不要求会话先选定单一源。
                pass
            elif screen_self_resolved:
                # 大屏工具逐图定源：显式引用已在上方预演解析（无显式源时 handler 自己报可操作错误）。
                pass
            elif aggregate and name in ("run_semantic_query", "get_metrics", "knowledge_search",
                                      "list_datasets", "query_dataset"):
                # 大屏工具不走这里：上面的 screen_self_resolved 已按逐图显式引用放行
                pass
            else:
                hint = ""
                if qualified_name.startswith("mcp__datahub_query__"):
                    hint = ("，或在工具中用 site/datasource 指定站点" if aggregate
                            else "，或在工具中用 datasource 指定其一")
                raise ResourceScopeError(f"当前范围内有多个已授权数据源，请先在会话中选择{hint}")
    if name in _DASHBOARD_TARGET_TOOLS:
        args = _assert_dashboard_access(ctx, name, args, system_scope)
    if name == "query_by_tags":
        # 注入授权数据源域(用户角色授权集)供 handler 做资源域隔离; 不进 LLM 视野。
        ctx.extra["tag_authorized_datasource_ids"] = sorted(int(s) for s in (available_sources or set()))
    if name == "knowledge_search":
        validate_knowledge_binding(ctx.extra["bound_knowledge_base_ids"])
    if name in ("generate_ontology_draft", "save_ontology_draft", "save_ontology_model",
                "activate_ontology_model", "import_ontology_yaml"):
        # 本体写操作的执行前护栏；域约束（系统本体不可编辑）与动作权限均由 handler 内
        # 把关（_assert_model_editable + 菜单与功能权限码 ontology:*，fail-closed）。
        # 本层只守住数据源黑盒：LLM 拿不到真实 datasource_id，传了必猜错，一律拒。
        if name in ("generate_ontology_draft", "save_ontology_draft"):
            # 草案生成/提交：目标源=会话绑定源（系统域=0）；业务源仅限『生成本体模型』
            # 任务绑定会话（服务端注入 task_binding），fail-closed（见 assert_ontology_draft_scope）。
            if args.get("model_id") or args.get("datasource_id") not in (None, "", 0, "0"):
                raise PermissionError("该工具不接受模型/数据源标识参数；目标源由服务端按会话绑定源注入")
            assert_ontology_draft_scope(ctx)
        else:
            # save_ontology_model / activate / import：不接受 LLM 传 datasource_id（目标由 model_id 寻址）。
            if args.get("datasource_id") not in (None, "", 0, "0"):
                raise PermissionError("本体写操作不接受业务数据源标识；目标由 model_id 寻址、服务端注入")
    return dict(args)


def validate_binding(ctx, binding, effective_datasource_id=0):
    """对象绑定是否落在当前 AS-BOT 资源域内。

    effective_datasource_id = 本次调用的生效源（跨站编排时由 LLM 传业务名、服务端在
    角色授权集内解析，见 semantic_query._execute_single / GLOBAL_SEMANTIC_LAYER_DESIGN §7/§8），
    0 表示沿用会话绑定源。非会话源同样必须 ∈ 角色授权集（fail-closed），
    不因"调用方声明了源"就放行。

    **会话源为 0 不等于“没有源”**：聚合态（全部站点）与站点内多源时，0 是“由本次查询
    按对象部署事实定源”的合法态。此时裁决依据换成**绑定事实**——该绑定落在角色授权集内
    即放行（与 handler 侧 `resolve_binding(obj, 0)` 的探针结论一致），否则同样 fail-closed。
    历史缺陷（会话 1783069459339）：旧写法把 0 直接判成“对象属于别的源”，使不归属任何
    站点的跨站聚合仓（如云平台 ES，site_code 为空）在聚合态会话下永远查不了，且与本函数
    上游“按事实 probe”的结论自相矛盾。歧义（同对象多个授权部署源）由工具层回抛候选，
    不在本层猜源。
    """
    runtime = (getattr(ctx, "extra", None) or {}).get("secure_runtime") if ctx else None
    if runtime is None:
        return
    if binding is None:
        raise PermissionError("对象未绑定到当前 AS-BOT 资源域")
    from backend.modules.mind.execution.tool_policy import is_system_scope
    # 能力叠加：system 能力额外放行系统本体(kind='system')；业务绑定按生效源裁决。
    if is_system_scope(runtime.policy):
        row = execute_query("SELECT kind FROM adh_ontology_models WHERE id=%s",
                            (binding.model_id,), fetchone=True)
        if row is not None and str(row.get("kind") or "") == "system":
            return
    session_source = int(getattr(ctx, "datasource_id", 0) or 0)
    source = int(effective_datasource_id or 0) or session_source
    binding_source = int(getattr(binding, "datasource_id", 0) or 0)
    if not source:
        allowed = bind_resources(ctx, runtime.policy)
        if not binding_source or binding_source not in allowed:
            raise ResourceScopeError("对象不属于当前会话选择的数据源")
        return
    if binding_source != source:
        raise ResourceScopeError("对象不属于当前会话选择的数据源")
    allowed = bind_resources(ctx, runtime.policy)
    if source != session_source and source not in allowed:
        raise ResourceScopeError("本次查询指定的数据源不在当前用户已授权范围内，请选择已授权数据源")


def _check_source(value, allowed_sources):
    if isinstance(value, dict):
        if "datasource_id" in value and value["datasource_id"] is not None:
            try:
                source = value["datasource_id"]
                if isinstance(source, bool) or not isinstance(source, (int, str)):
                    raise ValueError("无效标识")
                source = int(source)
            except (TypeError, ValueError) as exc:
                raise ResourceScopeError("工具数据源参数无效，请使用当前会话的数据源") from exc
            if source not in allowed_sources:
                raise ResourceScopeError("工具指定的数据源不在当前会话已授权范围内，请选择已授权数据源")
        for v in value.values():
            _check_source(v, allowed_sources)
    elif isinstance(value, list):
        for v in value:
            _check_source(v, allowed_sources)


def _assert_dashboard_access(ctx, name: str, args: dict, system_scope: bool) -> dict:
    """看板类工具的目标定位 + 内容级把关 —— 与人侧 REST 同一个裁决点，不另造第二套。

    定位：显式 dashboard_id 优先；只给看板业务名时按业务名解析（唯一命中才继续，
    歧义回候选清单，绝不猜）。**不按工作空间裁** —— 看板已不按工作空间归属
    （`role_service.list_dashboard_catalog` 口径），遗留的 workspace 相等门会让清单里
    列得出的看板在 AI 通道上「改不了」（历史缺陷：面板列 68 块、工具只认 1 块）。
    写类工具（改板/改图/删板）按 `check_dashboard_editable` 裁决 = admin 或看板属主；
    角色授权只授予「可看」，不含改写与删除。
    读工具 `get_data_screen` 按「角色可见集（admin 全可见）或属主」裁决，与查看链路
    唯一入口 `check_dashboard_visible` 同源。
    """
    writable = name in _DASHBOARD_WRITE_TOOLS
    row = _resolve_dashboard_target(ctx, args, writable=writable)
    dashboard_id = int(row["id"])
    if name == "get_data_screen":
        from backend.modules.viz.services.dashboard_service import check_dashboard_visible
        if not (int(row.get("owner_id") or 0) == int(ctx.user_id or 0)
                or check_dashboard_visible(dashboard_id, int(ctx.user_id or 0),
                                           ctx.user_role or "")):
            raise PermissionError("未授权访问该大屏（不在当前账号的可见清单里）")
    elif writable:
        from backend.modules.viz.services.dashboard_service import check_dashboard_editable
        if not check_dashboard_editable(dashboard_id, int(ctx.user_id or 0), ctx.user_role or ""):
            raise PermissionError("仅看板属主或管理员可修改或删除该看板（角色授予的可见权不含写）")
    _assert_screen_charts_in_scope(ctx, dashboard_id, system_scope)
    return {**args, "dashboard_id": dashboard_id}


def _resolve_dashboard_target(ctx, args: dict, *, writable: bool = False) -> dict:
    cols = "id, name, owner_id, is_public"
    did = int(args.get("dashboard_id") or 0)
    if did:
        row = execute_query(f"SELECT {cols} FROM adh_dashboards WHERE id=%s", (did,), fetchone=True)
        if not row:
            raise ResourceScopeError("要操作的看板不存在（可能已被删除），请用 list_data_screens 核对清单")
    else:
        row = _find_dashboard_by_name(ctx, str(args.get("name") or "").strip(), writable=writable)
    return row


def _find_dashboard_by_name(ctx, ref: str, *, writable: bool = False) -> dict:
    """按业务名定位看板：精确名唯一命中才继续，否则回候选清单（不猜、不静默取首个）。

    候选范围与该工具的裁决**同源**（不按工作空间裁 —— 看板已不按工作空间归属）：
    写类工具 = admin 全量 / 本人属主（`operable_dashboard_owner`，与 Studio 面板同一裁决）；
    读工具 = 角色可见集 ∪ 本人属主。范围外的看板名字不得进候选文案（不向模型泄露他人看板名）。
    """
    if not ref:
        raise ResourceScopeError("请提供看板名称（name）或 dashboard_id 其一；不知道是哪块板时先用 list_data_screens 查清单")
    escaped = ref.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    conds = ["(name=%s OR name LIKE %s)"]
    params: list = [ref, f"%{escaped}%"]
    uid = int(ctx.user_id or 0)
    if writable:
        from backend.modules.viz.services.dashboard_service import operable_dashboard_owner
        owner = operable_dashboard_owner(uid, ctx.user_role or "")
        if owner is not None:
            conds.append("owner_id=%s")
            params.append(owner)
    else:
        from backend.modules.viz.services.dashboard_service import visible_dashboard_ids
        visible = visible_dashboard_ids(uid, ctx.user_role or "")
        if visible is not None:
            if visible:
                marks = ",".join(["%s"] * len(visible))
                conds.append(f"(id IN ({marks}) OR owner_id=%s)")
                params.extend(sorted(int(i) for i in visible))
                params.append(uid)
            else:
                conds.append("owner_id=%s")          # 空授权：只剩本人属主（fail-closed）
                params.append(uid)
    rows = execute_query(
        "SELECT id, name, owner_id, is_public FROM adh_dashboards WHERE " + " AND ".join(conds)
        + " ORDER BY name LIMIT 11", tuple(params)) or []
    hits = [r for r in rows if (r.get("name") or "") == ref] or rows
    if not hits:
        raise ResourceScopeError(
            f"没有名为「{ref}」的{'可修改' if writable else '可查看'}看板；"
            "请先用 list_data_screens 查看清单")
    if len(hits) > 1:
        shown = "、".join(f"「{r.get('name') or r['id']}」" for r in hits[:10])
        more = "…（另有更多同名/近似看板）" if len(hits) > 10 else ""
        raise ResourceScopeError(
            f"看板名称「{ref}」命中多块看板：{shown}{more}；请与用户确认要修改哪一块后重试")
    return hits[0]


def _assert_screen_charts_in_scope(ctx, dashboard_id: int, system_scope: bool) -> None:
    """板内既有图表的数据源范围校验（数据集图除外，其口径由数据集闸门裁决）。"""
    # 数据集图（source_type='dataset'）的 source_id 是**数据集 id**，不是数据源 id：
    # 拿它与会话源比对只会误判“未授权数据源”。其取数口径由 assert_chart_data_source
    # （角色数据集清单）与 dataset_service.query_dataset（可用范围∩授权集）裁决。
    charts = execute_query(
        "SELECT source_id,semantic_query,source_type FROM adh_charts WHERE dashboard_id=%s",
        (int(dashboard_id),)) or []
    for chart in charts:
        if str(chart.get("source_type") or "") == "dataset":
            continue
        if not chart.get("source_id"):
            continue
        if int(chart["source_id"]) == int(ctx.datasource_id or 0):
            continue  # 会话业务源内，放行
        # 系统能力附加面：系统域图表(源 0)要求对象为系统本体（kind='system'）
        if system_scope and int(chart["source_id"]) == 0:
            intent = chart.get("semantic_query")
            if isinstance(intent, str):
                intent = json.loads(intent)
            if not isinstance(intent, dict) or not intent.get("object"):
                raise PermissionError("系统大屏图表缺少本体对象意图")
            from backend.semantics.binding_resolver import resolve_binding
            binding, _ = resolve_binding(intent["object"], datasource_id=0)
            validate_binding(ctx, binding)
            continue
        raise PermissionError("大屏包含当前 AS-BOT 未授权的数据源")


def _screen_explicit_refs(args: dict) -> list:
    """收集直建大屏入参里的 site/datasource **业务名**（顶层 + 每个 widget / 每张新增图）。

    只用于在授权集内预演解析（越权即拒）；不消费任何数值 id（§7 黑盒）。
    widgets/add_charts 可能是数组或 JSON 字符串（模型常见写法），两种都归一。
    """
    refs: list = []

    def add(site, datasource):
        if isinstance(site, str) and site.strip():
            refs.append(("site", site.strip()))
        if isinstance(datasource, str) and datasource.strip():
            refs.append(("datasource", datasource.strip()))

    add(args.get("site"), args.get("datasource"))
    for key in ("widgets", "add_charts"):
        items = args.get(key)
        if isinstance(items, str):
            try:
                items = json.loads(items)
            except ValueError:
                items = None
        if isinstance(items, dict):
            items = [items]
        for widget in (items or []):
            if isinstance(widget, dict):
                add(widget.get("site"), widget.get("datasource"))
    return refs


def _norm_name_list(value) -> list:
    """批量选源入参归一：只收业务名字符串，去重保序，上限 8 个。

    扇出上限是护栏而非偏好：一调 20 站会把单回合墙钟与远端并发量同时打满，
    真需要更多站点时应分批调用（每批仍是一次调用内并发）。
    """
    if value is None:
        return []
    if isinstance(value, str):
        raw = value.strip()
        if raw.startswith("["):
            try:
                value = json.loads(raw)
            except ValueError:
                value = [raw]
        else:
            value = [raw]
    if not isinstance(value, (list, tuple)):
        raise ResourceScopeError("批量选源参数必须是站点/数据源业务名的清单")
    names = [str(v or "").strip() for v in value]
    names = [n for n in names if n]
    unique = list(dict.fromkeys(names))
    if len(unique) > 8:
        raise ResourceScopeError("单次扇出最多 8 个站点/数据源，请分批查询")
    return unique


def _resolve_authorized_source(name, available_sources):
    """在角色授权集内按业务名解析 datasource_id。

    数据源 name 全局唯一(uk_datasource_name)，至多一命中；未命中抛可操作错误(附候选名)供 LLM 问用户。
    """
    ids = [int(i) for i in (available_sources or [])]
    if not ids:
        raise ResourceScopeError("当前会话没有已授权数据源，请检查用户角色授权")
    marks = ",".join(["%s"] * len(ids))
    rows = execute_query(f"SELECT id, name FROM adh_datasources WHERE id IN ({marks})", tuple(ids))
    for r in rows:
        if (r.get("name") or "") == name:
            return int(r["id"])
    available_names = "、".join(sorted({(r.get("name") or "") for r in rows if r.get("name")}))
    raise ResourceScopeError(
        f"未找到已授权数据源「{name}」；可用数据源：{available_names or '无'}。若不确定用哪个，请询问用户。")


def _resolve_site_arg(site_ref, available_sources, model_id=0, object_key: str = "") -> int:
    """站点业务名/代码 → 生效 datasource_id（只在角色授权集内解析）。

    SiteError 换装为 ResourceScopeError：保留可操作文案（只含站点/数据源业务名），
    并与其他资源越权错误保持同一类型口径，让调用方能统一外显给用户。
    """
    from backend.core.site_service import SiteError, resolve_site_to_source

    try:
        return resolve_site_to_source(site_ref, available_sources, model_id=int(model_id or 0),
                                      object_key=str(object_key or ""))
    except SiteError as exc:
        raise ResourceScopeError(str(exc)) from exc
