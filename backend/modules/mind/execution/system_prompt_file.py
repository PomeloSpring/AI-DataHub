"""系统提示词的传输形态：落文件 + ``--system-prompt-file``，不再整份塞进 argv。

为什么需要它（2026-12-07 线上事故，报表「用最新数据重新生成」整轮失败）：

无人值守链路的系统提示词 = 常驻规则段 + 角色 prompt + 场景正文 + **全量展开的技能正文**
（当时 `scheduled_analysis._build_oneshot_options` 传 `force_all_skill_bodies=True`），
实测 86,073 字符 / **180,943 字节**。两个 SDK 都把它作为**单个命令行参数**
``--system-prompt <全文>`` 传给 CLI，撞上 Linux 单参数上限
``MAX_ARG_STRLEN = 32 * PAGE_SIZE = 131072`` 字节 → ``execve`` 直接 ``E2BIG``
（``OSError: [Errno 7] Argument list too long``）——**CLI 进程根本没起来**，
而兜底 ``except`` 把它归成「分析模型未完成本轮运行」，用户与运维都看不出真因。

文件形态两个后端都支持（`{"type": "file", "path": ...}` → ``--system-prompt-file``；
bundled claude 2.1.277 与 qoderclicn 均已核验含该 flag，且与 ``--system-prompt`` 互斥）。
因此这里只改**传输形态**，提示词内容一字不动 —— 行为等价，argv 里只剩一个路径。

治本那一半（2026-12-07 同日落地）：无人值守不再全量常驻技能正文，改走与 Chat 同一套
渐进披露（工具边界附带为主通道）；任务固化的既定执行过程见 `core/analysis_process.py`，
它点名的技能由 `skill_tools.PINNED_KEY` 保证必达。文件形态 + 渐进披露两者叠加才闭环：
只改传输形态只是把上限从 131072 字节抬到 1 MiB，提示词仍会无界增长。

护栏仍要留：文件形态只解掉 argv 上限，不解「提示词无界增长」。超过
``max_system_prompt_bytes()`` 一律**显式失败**（no-silent-degradation §1）：
不截断、不降级、不静默少发一段，否则模型会在缺口径的情况下照常作答。
"""
import errno
import logging
import os
from pathlib import Path

logger = logging.getLogger(__name__)

# 兜底上限：文件形态下 argv 不再受限，但提示词仍要有界。
# 1 MiB ≈ 三十多万中文字符，远超任何合理提示词；它的作用是「涨到离谱时显式炸掉」，
# 而不是贴着模型上下文窗口做精细预算（那是提示词预算护栏 tests/test_prompt_compose_budget.py 的事）。
DEFAULT_MAX_SYSTEM_PROMPT_BYTES = 1024 * 1024

# 事故时的真凶：Linux 单个参数（argv 项 / env 项）上限 = 32 × PAGE_SIZE。
# 保留常量只为诊断与用例断言 —— 超过它就说明有人又把正文塞回 argv 了。
ARGV_SINGLE_ARG_LIMIT_BYTES = 32 * (os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096)

SYSTEM_PROMPT_FILENAME = "system-prompt.md"

# CLI 子进程**根本没起来**且原因是 execve 的 E2BIG（单参数/环境变量超上限）。
# 与「模型没跑完」必须分开：前者是确定性失败，重试必然复现。
ARGV_OVERFLOW_CODE = "HARNESS_ARGV_OVERFLOW"


class SystemPromptError(ValueError):
    """系统提示词无法以文件形态交付。``code`` 供无人值守链路归一成对外错误码。"""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class SystemPromptTooLargeError(SystemPromptError):
    def __init__(self, size: int, limit: int):
        super().__init__(
            f"本轮系统提示词 {size} 字节，超出平台上限 {limit} 字节，已拒绝启动分析模型"
            "（不截断、不降级：缺口径的分析比不分析更危险）。"
            "请让管理员收敛该角色绑定的技能/场景正文，或调高 ADH_MAX_SYSTEM_PROMPT_BYTES。",
            "PROMPT_TOO_LARGE")


class SystemPromptWriteError(SystemPromptError):
    def __init__(self, path, exc: Exception):
        super().__init__(
            f"系统提示词写入本轮运行目录失败（{type(exc).__name__}），未启动分析模型。"
            "请检查运行目录可写与磁盘余量。",
            "PROMPT_WRITE_FAILED")


def max_system_prompt_bytes() -> int:
    """生效上限：环境变量 ``ADH_MAX_SYSTEM_PROMPT_BYTES`` 覆盖，非法值回落默认（不静默取 0）。"""
    raw = str(os.getenv("ADH_MAX_SYSTEM_PROMPT_BYTES") or "").strip()
    if not raw:
        return DEFAULT_MAX_SYSTEM_PROMPT_BYTES
    try:
        value = int(raw)
    except ValueError:
        logger.warning("ADH_MAX_SYSTEM_PROMPT_BYTES 不是整数（%r），回落默认 %s 字节",
                       raw, DEFAULT_MAX_SYSTEM_PROMPT_BYTES)
        return DEFAULT_MAX_SYSTEM_PROMPT_BYTES
    if value <= 0:
        logger.warning("ADH_MAX_SYSTEM_PROMPT_BYTES 必须为正（%r），回落默认 %s 字节",
                       raw, DEFAULT_MAX_SYSTEM_PROMPT_BYTES)
        return DEFAULT_MAX_SYSTEM_PROMPT_BYTES
    return value


def as_file_option(prompt: str, directory, filename: str = SYSTEM_PROMPT_FILENAME) -> dict:
    """把系统提示词写进 ``directory``，回 SDK 认的文件形态 ``{"type": "file", "path": 绝对路径}``。

    写文件位置必须是**本轮运行目录的根**（不是 ``workspace/`` 子目录）：会话工作区文件对
    模型可见，提示词不该出现在模型能列目录的地方。目录由调用方在本轮结束时统一清理。
    """
    text = str(prompt or "")
    size = len(text.encode("utf-8"))
    limit = max_system_prompt_bytes()
    if size > limit:
        logger.error("系统提示词超限：%s 字节 > 上限 %s 字节（已拒绝启动）", size, limit)
        raise SystemPromptTooLargeError(size, limit)
    path = Path(directory) / filename
    try:
        # 运行目录在真实链路里已由会话/无人值守布局建好；单测与异常恢复路径可能缺这一层，
        # 缺了就建（提示词落在运行目录根，不进模型可见的 workspace/）。
        Path(directory).mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    except OSError as exc:
        logger.error("系统提示词写入失败: %s (%s)", path, exc)
        raise SystemPromptWriteError(path, exc) from exc
    logger.debug("系统提示词已落文件: %s（%s 字节）", path, size)
    return {"type": "file", "path": str(path.resolve())}


def argv_overflow_code(exc) -> str:
    """异常链里藏着 ``execve`` 的 E2BIG 时回 :data:`ARGV_OVERFLOW_CODE`，否则回空串。

    为什么必须在**原始异常还在手上**的地方判一次：无人值守链路的兜底
    ``except Exception`` 会把一切都归成「分析模型未完成本轮运行」，而 E2BIG 是确定性失败
    —— 对外说成「可点重新生成重试」会把排查方向带偏（no-silent-degradation §1）。
    判定只看结构化特征（``OSError.errno``）与内核原文，不看任何已翻译过的文案。
    """
    seen: set[int] = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, OSError) and cur.errno == errno.E2BIG:
            return ARGV_OVERFLOW_CODE
        if "argument list too long" in str(cur).lower():
            return ARGV_OVERFLOW_CODE
        cur = cur.__cause__ or cur.__context__
    return ""
