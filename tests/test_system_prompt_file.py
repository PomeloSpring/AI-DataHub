"""系统提示词的传输形态回归：落文件 + ``--system-prompt-file`` + 长度护栏 + 独立错码。

事故背景（2026-12-07，报表「用最新数据重新生成」整轮失败、UI 只说“分析模型未完成本轮运行”）：
无人值守链路的系统提示词 180,943 字节，作为**单个 argv 参数** ``--system-prompt <全文>``
传给 CLI，撞 Linux 单参数上限 ``MAX_ARG_STRLEN = 32 × PAGE_SIZE = 131072`` 字节 →
``execve`` E2BIG，**CLI 进程根本没起来**，而兜底 ``except`` 把它归成 LLM_UNAVAILABLE。

这里锁三件事：
1. 两条链路（无人值守 / Chat）都不再把提示词正文放进 argv；
2. 提示词超平台上限时**显式失败**（不截断、不降级、不静默少发一段）；
3. 确定性失败有**自己的错码与文案**，不再说成“可点重新生成重试”。
"""
import errno
import inspect
from pathlib import Path

import pytest

from backend.modules.mind.execution import secure_sdk
from backend.modules.mind.execution import scheduled_analysis as sa
from backend.modules.mind.execution import system_prompt_file as spf


# ── ① 文件形态 ────────────────────────────────────────────────────────────

def test_prompt_is_written_to_the_run_directory_and_returned_as_file_option(tmp_path):
    option = spf.as_file_option("系统提示词正文", tmp_path)
    assert option["type"] == "file"
    path = Path(option["path"])
    assert path.is_absolute() and path.parent == tmp_path.resolve()
    assert path.read_text(encoding="utf-8") == "系统提示词正文"


def test_missing_run_directory_is_created(tmp_path):
    """运行目录缺一层时自建（真实链路由会话/无人值守布局建好，异常恢复路径可能缺）。"""
    target = tmp_path / "runtime"
    option = spf.as_file_option("x", target)
    assert Path(option["path"]).read_text(encoding="utf-8") == "x"


def test_prompt_is_not_written_into_the_model_visible_workspace(tmp_path):
    """提示词不能落在模型能列目录的 workspace/ 里（会话工作区文件对模型可见）。"""
    (tmp_path / "workspace").mkdir()
    option = spf.as_file_option("x", tmp_path)
    assert Path(option["path"]).parent == tmp_path.resolve()
    assert not list((tmp_path / "workspace").iterdir())


# ── ② 长度护栏：超限显式失败，不截断不降级 ────────────────────────────────

def test_oversized_prompt_fails_loud_with_its_own_code(tmp_path, monkeypatch):
    monkeypatch.setenv("ADH_MAX_SYSTEM_PROMPT_BYTES", "16")
    with pytest.raises(spf.SystemPromptTooLargeError) as exc:
        spf.as_file_option("x" * 64, tmp_path)
    assert exc.value.code == "PROMPT_TOO_LARGE"
    assert "不截断" in str(exc.value)          # 文案要说明为什么不降级
    assert not list(tmp_path.iterdir())        # 超限就什么都不写，不留半截提示词


def test_limit_is_configurable_and_invalid_values_fall_back(monkeypatch):
    monkeypatch.setenv("ADH_MAX_SYSTEM_PROMPT_BYTES", "2048")
    assert spf.max_system_prompt_bytes() == 2048
    for bad in ("abc", "0", "-1"):
        monkeypatch.setenv("ADH_MAX_SYSTEM_PROMPT_BYTES", bad)
        assert spf.max_system_prompt_bytes() == spf.DEFAULT_MAX_SYSTEM_PROMPT_BYTES


def test_default_limit_is_far_above_the_incident_size():
    """默认上限不是贴着事故值卡的：它是“涨到离谱时炸掉”，不是精细预算。"""
    import os
    assert spf.DEFAULT_MAX_SYSTEM_PROMPT_BYTES >= 1024 * 1024
    # 事故真凶：单个 argv 参数上限 = 32 × PAGE_SIZE（本机 4096 → 131072 字节）
    assert spf.ARGV_SINGLE_ARG_LIMIT_BYTES == 32 * os.sysconf("SC_PAGE_SIZE")


# ── ③ E2BIG 归因：确定性失败不得说成“模型没跑完” ───────────────────────────

def test_argv_overflow_is_detected_through_the_exception_chain():
    inner = OSError(errno.E2BIG, "Argument list too long")
    outer = RuntimeError("Failed to start Claude Code")
    outer.__cause__ = inner
    assert spf.argv_overflow_code(outer) == spf.ARGV_OVERFLOW_CODE


def test_argv_overflow_is_detected_by_kernel_text_when_errno_is_lost():
    """SDK 把原始异常包成自己的类型后 errno 可能丢，只剩内核原文——仍要认出来。"""
    assert spf.argv_overflow_code(RuntimeError("Argument list too long: 'claude'")) \
        == spf.ARGV_OVERFLOW_CODE


def test_unrelated_failures_keep_the_old_classification():
    assert spf.argv_overflow_code(TimeoutError("timed out")) == ""
    assert spf.argv_overflow_code(OSError(errno.ENOENT, "No such file or directory")) == ""


def test_exception_chain_cycle_does_not_hang():
    a = RuntimeError("a")
    b = RuntimeError("b")
    a.__cause__, b.__cause__ = b, a
    assert spf.argv_overflow_code(a) == ""


# ── ④ 源码护栏：两条链路都不许把正文塞回 argv ──────────────────────────────

def test_huge_prompt_never_reaches_argv_on_either_backend(tmp_path):
    """事故复现护栏：180KB 提示词下，两个后端 argv 的**每一项**都不得超单参数上限。

    这是 2026-12-07 的真实现场：正文作为单个 ``--system-prompt`` 参数 → execve E2BIG。
    """
    pytest.importorskip("claude_agent_sdk")
    pytest.importorskip("qodercn_agent_sdk")
    from claude_agent_sdk import ClaudeAgentOptions
    from claude_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport as ClaudeTransport)
    from qodercn_agent_sdk import QoderAgentOptions
    from qodercn_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport as QoderTransport)

    prompt = "提示词" * 60_000                      # ≈ 540KB utf-8，远超事故值
    assert len(prompt.encode("utf-8")) > spf.ARGV_SINGLE_ARG_LIMIT_BYTES
    option = spf.as_file_option(prompt, tmp_path)

    for options, transport in (
        (ClaudeAgentOptions(system_prompt=option, cli_path="/usr/bin/true"), ClaudeTransport),
        (QoderAgentOptions(system_prompt=option, cli_path="/usr/bin/true"), QoderTransport),
    ):
        command = transport(prompt="q", options=options)._build_command()
        assert max(len(arg.encode("utf-8")) for arg in command) < spf.ARGV_SINGLE_ARG_LIMIT_BYTES
        assert option["path"] in command


def test_no_call_site_passes_the_prompt_body_as_an_sdk_option():
    """回归护栏：谁再写 ``system_prompt=prompt`` / ``system_prompt=system_prompt`` 就红。"""
    for src in (inspect.getsource(sa._build_oneshot_options),
                inspect.getsource(secure_sdk.build_options)):
        assert "system_prompt=prompt" not in src
        assert "system_prompt=system_prompt" not in src
        assert "as_file_option(" in src


def test_unattended_prompt_failure_is_not_swallowed_by_the_generic_fallback():
    """提示词交付失败必须有独立分支，不能只靠通用 ValueError 兜底。"""
    src = inspect.getsource(sa._ScheduledRun.execute)
    assert "except SystemPromptError" in src
    assert "argv_overflow_code(exc)" in src


# ── ⑤ 对外文案：确定性失败不说“可点重新生成重试” ──────────────────────────

def test_report_reason_for_deterministic_failures_does_not_promise_a_retry():
    from backend.modules.viz.services import report_service as reports

    for code in ("PROMPT_TOO_LARGE", "PROMPT_WRITE_FAILED", "HARNESS_ARGV_OVERFLOW"):
        text = reports.generation_failure_reason({"stage_error_code": code})
        assert code in reports._STAGE_ERROR_HINTS
        assert "重试不会改变结果" in text
        assert "可点「用最新数据重新生成」重试" not in text
        assert "切换历史版本仍可查看之前生成的正文" in text


def test_retryable_reason_is_unchanged():
    from backend.modules.viz.services import report_service as reports

    text = reports.generation_failure_reason({"stage_error_code": "LLM_UNAVAILABLE"})
    assert "可点「用最新数据重新生成」重试" in text
