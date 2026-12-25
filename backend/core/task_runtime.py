"""L1 任务运行时 — 可中止等待守卫 + 任务壳回调表（分层白名单②）。

- :func:`guarded_call` / :class:`RunInterrupted`：后台任务的可中止等待，
  逻辑取消不等待阻塞驱动，也不发布迟到结果。
- 回调表：L2 领域能力以 ``"backend.modules.<域>.<模块>:<属性>"`` 字符串登记，
  任务壳（flow）与跨域消费方按名解析调用。backend.core 不静态 import
  backend.modules；解析发生在调用时（fail-loud，未登记/未实现即抛），
  取属性亦在调用时，保持对提供方 monkeypatch 的测试语义。
- :func:`send_task`：按名派发 Celery 任务，生产方不见任务对象；
  Celery app 同样以 ``module:attr`` 绑定解析。
"""
import contextvars
import queue
import threading
import time
from importlib import import_module
from typing import Any, Callable


class RunInterrupted(Exception):
    def __init__(self, status="cancelled"):
        self.status = status
        super().__init__(status)


def guarded_call(operation, *args, check=None, deadline=None, stop_event=None, **kwargs):
    """每次进入阻塞操作前后检查租约；线程只计算结果，持久化由调用者负责。

    无法强杀第三方驱动中已经发送的只读查询；取消后丢弃结果并禁止下一操作。
    守护线程不会阻止宿主关闭，真实数据源仍受统一执行器的查询超时约束。
    """
    stop_event = stop_event or threading.Event()
    def verify():
        if stop_event.is_set():
            raise RunInterrupted("cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise RunInterrupted("timeout")
        if check:
            check()
    verify()
    result = queue.Queue(maxsize=1)
    context = contextvars.copy_context()
    def run():
        try:
            verify()
            result.put((True, operation(*args, **kwargs)))
        except BaseException as error:
            result.put((False, error))
    threading.Thread(target=context.run, args=(run,), daemon=True).start()
    try:
        while True:
            verify()
            try:
                ok, value = result.get(timeout=0.1)
            except queue.Empty:
                continue
            verify()
            if not ok:
                raise value
            return value
    except (RunInterrupted, KeyboardInterrupt):
        stop_event.set()
        raise


# ── 任务壳回调表（白名单②：core/task_runtime 对 modules 的注册式调用）──
# 登记格式 "backend.modules.<域>.<模块>:<属性>"；消费方按名取回调，禁止直接 import 领域模块。
_CALLBACKS: dict[str, str | Callable[..., Any]] = {
    # 报表域（viz）
    "report.create": "backend.modules.viz.services.report_service:create_report",
    "report.get": "backend.modules.viz.services.report_service:get_report",
    "report.list": "backend.modules.viz.services.report_service:list_reports",
    "report.run": "backend.modules.viz.services.report_service:run_report",
    "report.render_fact": "backend.modules.viz.services.report_service:render_fact_report",
    "report.evidence_verdict": "backend.modules.viz.services.report_service:evidence_verdict",
    # 报告模板→版式契约：flow 执行器与 viz 共用一份解析/校验口径（不新增 L2 横向 import）
    "report.resolve_template": "backend.modules.viz.services.report_service:resolve_report_template",
    # 按**业务名**解析模板（分析场景绑定、AI 工具侧都只能给名字，拿不到字模 id）
    "report.resolve_template_by_name":
        "backend.modules.viz.services.report_service:resolve_report_template_by_name",
    "report.layout_contract": "backend.modules.viz.services.report_service:report_layout_contract",
    # 模板候选清单（分析场景管理页的选择框）：同样走本表，不开 auth → viz 的 L2 横向边
    "report.list_templates": "backend.modules.viz.services.report_service:list_report_templates",
    "report.render_template": "backend.modules.viz.services.report_service:render_template_report",
    "report.security_snapshot": "backend.modules.viz.services.report_service:_snapshot",
    "report.verify_snapshot": "backend.modules.viz.services.report_service:_verify_snapshot",
    "report.cleanup_stale": "backend.modules.viz.services.report_service:cleanup_stale_reports",
    "report.policy_snapshot": "backend.modules.viz.services.report_access:policy_snapshot",
    "report.load": "backend.modules.viz.services.report_service:load_report",
    "report.submit": "backend.modules.viz.services.report_service:submit_report",
    "report.submission_model": "backend.modules.viz.services.report_service:ReportSubmission",
    # 看板刷新域（viz）：Beat/监控跨模块只经回调表，不新增 flow → viz 静态依赖。
    "dashboard_refresh.configs": "backend.modules.viz.services.dashboard_refresh_service:list_configs_for_monitor",
    "dashboard_refresh.claim": "backend.modules.viz.services.dashboard_refresh_service:claim_scheduled_run",
    "dashboard_refresh.execute": "backend.modules.viz.services.dashboard_refresh_service:execute_run",
    "dashboard_refresh.runs": "backend.modules.viz.services.dashboard_refresh_service:list_runs",
    "dashboard_refresh.cancel": "backend.modules.viz.services.dashboard_refresh_service:cancel_run",
    "dashboard_refresh.fail_dispatch": "backend.modules.viz.services.dashboard_refresh_service:fail_dispatch",
    "dashboard_refresh.stop": "backend.modules.viz.services.dashboard_refresh_service:stop_config",
    "dashboard_refresh.toggle": "backend.modules.viz.services.dashboard_refresh_service:toggle_config",
    "dashboard_refresh.trigger": "backend.modules.viz.services.dashboard_refresh_service:request_refresh",
    "dashboard_refresh.cleanup": "backend.modules.viz.services.dashboard_refresh_service:cleanup_stale",
    # 无人值守分析域（mind）
    "mind.analyze_question": "backend.modules.mind.execution.scheduled_analysis:analyze_question",
    "mind.validate_task_as_bot": "backend.modules.mind.execution.scheduled_analysis:validate_task_as_bot",
    # 任务表单编辑「既定执行过程」时的技能候选（与执行时 SKILL_NOT_BOUND 判定同源）
    "mind.skill_options": "backend.modules.mind.execution.scheduled_analysis:skill_options",
    # 任务表单「执行智能体」候选（与保存/执行的角色可达性、Studio 排除同判据）
    "mind.as_bot_options": "backend.modules.mind.execution.scheduled_analysis:as_bot_options",
    # 治理域（gov）
    "gov.persist_sql_lineage": "backend.modules.gov.services.lineage_service:persist_sql_lineage",
    "gov.execute_quality_rule": "backend.modules.gov.services.quality_engine:execute_single_rule",
    # 数据产品域（catalog）：目标传**模块**而不是包属性。
    # 包属性依赖“有人先 import 过该子模块”才存在，独立进程（脚本/单节点运行）下
    # getattr(package, ...) 会 AttributeError，表现为“数据产品登记失败”的稳定失效。
    "catalog.data_product_service": "backend.modules.catalog.services.data_product_service",
    # 自进化域（catalog）：flow 的执行器要调它，走本表登记而不是 import，
    # 否则新增一条 L2 横向边（分层契约 §0 禁）
    "evolution.run_digest": "backend.modules.catalog.services.evolution_service:run_digest",
    # 前置意图漏斗（mind）：判定流水滚动清理由 flow 的执行器触发，同样走本表白名单
    "intent_gate.purge_intercepts": "backend.modules.mind.execution.intent_gate:purge_intercepts",
    # 会话与观测流水保留策略（mind）：内置任务壳跨模块调用，依旧走本表不新增 L2 横向 import
    "conversation_retention.run": "backend.modules.mind.services.conversation_retention:run_retention",
    # 任务调度域（flow）：报表中心「从报表快捷创建同款定时任务」要建任务与校 Cron，
    # 走本表而不是 modules.viz → modules.flow 直接 import（分层契约 §0 禁 L2 横向边）。
    "task.parse_cron": "backend.modules.flow.tasks.beat_schedule:parse_cron_expression",
    "task.scheduled_service": "backend.modules.flow.services.scheduled_task_service:scheduled_task_service",
    # 通知发送（flow）：决策建议的定时预警复用同一个发送口（渠道/模板/脱敏口径
    # 只一份），decision → flow 同样走本表而不新增 L2 横向 import。
    "task.send_notification": "backend.modules.flow.tasks.executor:_send_notification",
    # 决策建议域（decision）：Beat 第五个调度源与任务壳在 flow，业务编排在
    # decision，两侧都走本表对接（同 evolution.run_digest 的先例）。
    "decision.scheduled_trees": "backend.modules.decision.scheduler:scheduled_trees",
    "decision.scheduled_run": "backend.modules.decision.scheduler:run_scheduled",
    "decision.dispatched": "backend.modules.decision.scheduler:dispatched",
    # 报表归档要随正文插「决策建议」区块（viz → decision 同样走本表，不开 L2 横向边）；
    # 只读已落实例，不重算（与 Chat 回放同一条例外与同一份来源）。
    "decision.report_block": "backend.modules.decision.outlet:report_block_markdown",
}

# Celery app 绑定：任务派发与任务对象解耦（同一白名单②通道）。
_CELERY_APP_REF = "backend.modules.flow.tasks.celery_app:app"


def _resolve(ref: str | Callable[..., Any]) -> Any:
    if callable(ref):
        return ref
    module_path, _, attr = ref.partition(":")
    mod = import_module(module_path)
    # 无 ":attr" 时返回模块本身（消费方按模块取属性，如 dps.register_product）
    return getattr(mod, attr) if attr else mod


def register_callback(name: str, target: str | Callable[..., Any]) -> None:
    """运行期注册/覆盖回调绑定（装配处扩展用）；未知名字的消费方直接 fail-loud。"""
    _CALLBACKS[name] = target


def get_callback(name: str) -> Callable[..., Any]:
    """按名解析回调；未登记即 KeyError，登记的属性不存在即 AttributeError，均不降级。"""
    if name not in _CALLBACKS:
        raise KeyError(f"任务壳回调未登记: {name}")
    return _resolve(_CALLBACKS[name])


def call(name: str, *args, **kwargs):
    return get_callback(name)(*args, **kwargs)


def send_task(name: str, args: tuple = (), task_id: str | None = None, **options):
    """按名派发 Celery 任务（白名单②）；broker 不可达等异常原样抛给调用方。"""
    app = _resolve(_CELERY_APP_REF)
    return app.send_task(name, args=args, task_id=task_id, **options)
