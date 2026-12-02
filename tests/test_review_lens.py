"""多镜头自审：视角选择、协议解析、日志落盘与执行器接入。"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from sortie_deck.harness_providers.base import HarnessReply, HarnessSession, ProbeStatus
from sortie_deck.harness_providers.executor import HarnessStageExecutor
from sortie_deck.models import RoleId, StageContext
from sortie_deck.review_lens import (
    LENSES,
    Finding,
    LensRun,
    LensStatus,
    ReviewConfig,
    ReviewScope,
    Severity,
    build_fix_prompt,
    build_scope,
    build_skipped_log,
    build_static_review_section,
    clip_diff,
    compute_verdict,
    findings_reaching,
    merge_findings,
    parse_diff_stats,
    parse_review_reply,
    record_static_review,
    render_review_markdown,
    run_review_lenses,
    select_lenses,
    stage_in_review_scope,
)


def _ctx(tmp_path: Path, *, stage: str = "eng_web", role: str = "eng_web") -> StageContext:
    data_dir = tmp_path / "data"
    return StageContext(
        initiative_id="ini_rev",
        thread_id="thr_rev",
        stage=stage,
        role=RoleId(role),
        brief="给会话页加已读状态",
        artifact_dir="",
        harness="writer",
        data_dir=str(data_dir),
        worktrees_dir=str(data_dir / "missions"),
    )


def _reply(text: str, status: str = "ok") -> HarnessReply:
    return HarnessReply(status=status, text=text)


def _review_text(
    status: str = "passed",
    findings: list[dict[str, str]] | None = None,
    reviewed: list[str] | None = None,
) -> str:
    payload = {
        "status": status,
        "reviewed": reviewed or ["src/session.ts:42"],
        "findings": findings or [],
        "summary": f"review {status}",
    }
    return (
        "已按本轮视角检查完毕。\n\n```review\n"
        + json.dumps(payload, ensure_ascii=False)
        + "\n```\n"
    )


# --- 视角与解析 ---------------------------------------------------------------


def test_review_scope_covers_build_only_not_selftest():
    """自测阶段脚本化后不再自审：档位里就算写了 selftest 也不生效。"""
    cfg = ReviewConfig(
        enabled=True,
        rounds=3,
        stages=frozenset({"build", "selftest", "integrate"}),
        timeout=600.0,
        blocking_policy="hitl",
    )
    assert stage_in_review_scope("eng_implement", cfg) is True
    assert stage_in_review_scope("eng_backend", cfg) is True
    assert stage_in_review_scope("eng_backend_selftest", cfg) is False
    assert stage_in_review_scope("eng_selftest", cfg) is False
    assert stage_in_review_scope("eng_integrate", cfg) is True
    assert stage_in_review_scope("qa_verify", cfg) is False


def test_select_lenses_light_and_full():
    assert [lens.name for lens in select_lenses(0)] == []
    assert [lens.name for lens in select_lenses(1)] == ["correctness"]
    assert [lens.name for lens in select_lenses(3)] == ["correctness", "boundaries", "test_gaps"]
    # 4 轮按轻量模式处理，不半吊子插入并发
    assert [lens.name for lens in select_lenses(4)] == [
        "correctness",
        "boundaries",
        "test_gaps",
    ]
    assert [lens.name for lens in select_lenses(5)] == [lens.name for lens in LENSES]
    assert select_lenses(5)[-1].name == "test_gaps"  # 只记录缺口的视角必须最后


def test_parse_review_reply_ok_and_missing_block():
    status, findings, reviewed, summary = parse_review_reply(
        _review_text(
            "blocking",
            [{"severity": "blocking", "where": "a.py:9", "issue": "空指针", "fix": "加判空"}],
        )
    )
    assert status == LensStatus.BLOCKING
    assert findings[0].severity.value == "blocking"
    assert reviewed == ["src/session.ts:42"]
    assert summary == "review blocking"

    unparsed, empty, _, _ = parse_review_reply("只写了自然语言，没有协议块")
    assert unparsed == LensStatus.UNPARSED
    assert empty == []


def test_compute_verdict_priority():
    from sortie_deck.review_lens import LensRun

    def run(status: LensStatus) -> LensRun:
        return LensRun(lens="x", title="x", round=1, status=status)

    assert compute_verdict([]) == "not_run"
    assert compute_verdict([run(LensStatus.PASSED)] * 3) == "passed"
    assert compute_verdict([run(LensStatus.PASSED), run(LensStatus.FINDINGS)]) == "findings"
    assert compute_verdict([run(LensStatus.FINDINGS), run(LensStatus.UNPARSED)]) == "degraded"
    assert compute_verdict([run(LensStatus.UNPARSED), run(LensStatus.BLOCKING)]) == "blocking"


def test_build_scope_from_diff_and_checklist(tmp_path):
    diff = """diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,2 +1,3 @@
-old
+new
+more
"""
    ctx = _ctx(tmp_path)
    scope = build_scope(ctx, diff, "- [ ] C1 改 a.py\n- [x] C2 加测试\n- 普通说明")
    assert scope.changed_files == ["src/a.py"]
    assert scope.diff_added == 2
    assert scope.diff_removed == 1
    assert scope.contract_files == ["implementation.md", "tasks.json"]
    assert scope.checklist_items == ["- [ ] C1 改 a.py", "- [x] C2 加测试"]


def test_build_scope_falls_back_to_workspace_files(tmp_path):
    """无 git 差异时按工作区现存文件兜底，避免自审范围为空表。"""
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "repos/snake").mkdir(parents=True)
    (workspace / ".upstream").mkdir(parents=True)
    (workspace / "node_modules").mkdir(parents=True)
    (workspace / "src/app.js").write_text("console.log(1)", encoding="utf-8")
    (workspace / "repos/snake/index.js").write_text("game", encoding="utf-8")
    (workspace / ".upstream/prd.md").write_text("# 上游", encoding="utf-8")
    (workspace / "node_modules/x.js").write_text("dep", encoding="utf-8")
    (workspace / "README.md").write_text("# sandbox", encoding="utf-8")

    scope = build_scope(_ctx(tmp_path), "", workspace=workspace)

    assert scope.source == "workspace"
    assert "src/app.js" in scope.changed_files
    assert "repos/snake/index.js" in scope.changed_files
    assert ".upstream/prd.md" not in scope.changed_files
    assert "node_modules/x.js" not in scope.changed_files
    assert "README.md" not in scope.changed_files
    # 提示词/报告里要说清「推断」而不是伪装成 diff
    rendered = scope.render()
    assert "工作区文件" in rendered
    assert "无 git 差异" in rendered


def test_build_scope_prefers_diff_when_available(tmp_path):
    """有真 diff 时不被工作区兜底覆盖（source 仍为 diff）。"""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "src").mkdir()
    (workspace / "src/a.py").write_text("x", encoding="utf-8")
    diff = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1,2 @@\n+x\n"

    scope = build_scope(_ctx(tmp_path), diff, workspace=workspace)

    assert scope.changed_files == ["src/a.py"]
    assert scope.source == "diff"
    assert "改动文件" in scope.render()


def test_skipped_log_keeps_reason_at_top_level(tmp_path):
    """跳过原因要进顶层 reason，排障时不用逐轮翻 lens.summary。"""
    ctx = _ctx(tmp_path)
    scope = build_scope(ctx, "")
    log = build_skipped_log(
        ctx,
        scope,
        reason="阶段剩余预算不足，跳过自审",
        harness="claude_code",
        data_dir=tmp_path / "data",
    )

    assert log.verdict == "not_run"
    assert log.reason == "阶段剩余预算不足，跳过自审"
    assert log.summary()["reason"] == log.reason
    payload = json.loads(Path(log.log_path).read_text(encoding="utf-8"))
    assert payload["reason"] == "阶段剩余预算不足，跳过自审"
    assert payload["verdict"] == "not_run"


def test_parse_diff_stats_handles_non_git_worktree_listing():
    files, added, removed = parse_diff_stats("# worktree files (no git)\n+ src/a.py\n+ src/b.py\n")
    assert files == ["src/a.py", "src/b.py"]
    assert (added, removed) == (0, 0)


# --- 轮次执行与日志 -----------------------------------------------------------


async def test_run_review_lenses_records_log(tmp_path):
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web", changed_files=["src/a.py"])
    prompts: list[str] = []

    async def send(prompt: str) -> HarnessReply:
        prompts.append(prompt)
        return _reply(_review_text("passed"))

    log = await run_review_lenses(
        ctx,
        scope,
        send,
        rounds=3,
        timeout=5,
        harness="writer",
        session_id="hs_test",
        data_dir=tmp_path / "data",
    )

    assert log.verdict == "passed"
    assert [run.status for run in log.lenses] == [LensStatus.PASSED] * 3
    assert len(prompts) == 3
    assert "正确性与不变量" in prompts[0]
    assert "测试缺口" in prompts[2]
    # 范围清单进了提示词 = 「审查了什么」有据可查
    assert "src/a.py" in prompts[0]

    log_dir = tmp_path / "data/missions/ini_rev/logs/eng_web"
    saved = json.loads((log_dir / "review.json").read_text(encoding="utf-8"))
    assert saved["verdict"] == "passed"
    assert len(saved["lenses"]) == 3
    lines = (log_dir / "review.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["lens"] == "correctness"


async def test_run_review_lenses_degrades_on_missing_block(tmp_path):
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")

    async def send(_prompt: str) -> HarnessReply:
        return _reply("没有协议块的自由文本")

    log = await run_review_lenses(
        ctx, scope, send, rounds=3, timeout=5, data_dir=tmp_path / "data"
    )
    assert log.verdict == "degraded"
    assert all(run.status == LensStatus.UNPARSED for run in log.lenses)


async def test_run_review_lenses_survives_timeout(tmp_path):
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")

    async def slow(_prompt: str) -> HarnessReply:
        await asyncio.sleep(0.3)
        return _reply(_review_text())

    log = await run_review_lenses(
        ctx, scope, slow, rounds=1, timeout=0.01, data_dir=tmp_path / "data"
    )
    assert log.lenses[0].status == LensStatus.FAILED
    assert "timeout" in log.lenses[0].error


async def test_run_review_skips_simple_tasks_as_legacy(tmp_path):
    """复杂度判定 simple → 按老逻辑跳过自审（0 轮），并记录原因与信号。"""
    from sortie_deck.review_lens import load_review_config

    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src/a.js").write_text("console.log(1)", encoding="utf-8")
    (workspace / "src/b.js").write_text("console.log(2)", encoding="utf-8")
    ctx = _ctx(tmp_path)

    log = await HarnessStageExecutor()._run_review(
        ctx,
        _reply("implemented\n\n## Result\nok"),
        provider=None,  # simple 分支不会用到 provider
        session=None,
        pack={},
        cwd=workspace,
        extra_dirs=None,
        harness="claude_code",
        diff="",
        data_dir=tmp_path / "data",
        workspace=workspace,
        cfg=load_review_config("claude_code"),
    )

    assert log.verdict == "not_run"
    assert "复杂度判定 simple" in log.reason
    assert log.complexity["level"] == "simple"
    assert all(run.status == LensStatus.SKIPPED for run in log.lenses)
    saved = json.loads(Path(log.log_path).read_text(encoding="utf-8"))
    assert saved["complexity"]["level"] == "simple"


def test_load_review_config_adapts_timeout_by_harness(monkeypatch):
    """单轮超时必须跟着 harness 走：claude_code 的回合远长于 mock。"""
    from sortie_deck.review_lens import load_review_config
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "review_lens_timeout_seconds", 0.0)
    monkeypatch.setattr(settings, "review_lens_timeout_by_harness", "claude_code=900,mock=30")
    assert load_review_config("claude_code").timeout == 900
    assert load_review_config("MOCK").timeout == 30
    assert load_review_config("unknown").timeout == 600  # 兜底值
    assert load_review_config().timeout == 600

    # 显式配置优先于 harness 自适应
    monkeypatch.setattr(settings, "review_lens_timeout_seconds", 120.0)
    assert load_review_config("claude_code").timeout == 120


def test_review_timeout_budget_respects_stage_deadline(tmp_path):
    """自审不能吃掉阶段预算：剩余额度不够就整段跳过。"""
    from sortie_deck.harness_providers.executor import _review_timeout_within_budget

    ctx = _ctx(tmp_path)
    # 阶段 900s，主体已跑 324s：900-324-60=516，516/3=172 < 自适应值一半 → 跳过
    ctx_900 = ctx.model_copy(update={"stage_timeout_seconds": 900})
    assert _review_timeout_within_budget(ctx_900, time.monotonic() - 324, 900, 3) is None

    # 阶段 3600s：剩余 3216s，均摊 1072s，自适应 900s 原样保留
    ctx_3600 = ctx.model_copy(update={"stage_timeout_seconds": 3600})
    assert _review_timeout_within_budget(ctx_3600, time.monotonic() - 324, 900, 3) == 900

    # 没有注入阶段预算（旧调用方/单测）时不干预
    ctx_none = ctx.model_copy(update={"stage_timeout_seconds": 0})
    assert _review_timeout_within_budget(ctx_none, 0, 900, 3) == 900


async def test_review_single_lens_timeout_does_not_block_others(tmp_path):
    """并行审查下单个视角超时只把自己标 failed，其它视角照常完成，不熔断。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    calls: list[str] = []

    async def slow_first(prompt: str) -> HarnessReply:
        calls.append(prompt)
        # 第一个视角超时，其余正常返回
        if "正确性与不变量" in prompt:
            await asyncio.sleep(0.3)
        return _reply(_review_text())

    log = await run_review_lenses(
        ctx, scope, slow_first, rounds=3, timeout=0.05, data_dir=tmp_path / "data"
    )

    assert len(calls) == 3  # 三个视角都发出去了（不是熔断后只跑两个）
    assert [run.status.value for run in log.lenses] == ["failed", "passed", "passed"]


async def test_review_progress_events_cover_each_round(tmp_path):
    """每轮起止都要有进度事件，前端才能显示「第 N/M 轮自审中」。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    events: list[dict[str, Any]] = []

    async def send(_prompt: str) -> HarnessReply:
        return _reply(_review_text("passed"))

    await run_review_lenses(
        ctx,
        scope,
        send,
        rounds=2,
        timeout=5,
        data_dir=tmp_path / "data",
        on_progress=events.append,
    )

    assert [event["phase"] for event in events] == [
        "review_start",
        "review_end",
        "review_start",
        "review_end",
    ]
    assert events[0]["round"] == 1
    assert events[0]["total"] == 2
    assert events[0]["lens"] == "correctness"
    assert events[-1]["status"] == "passed"


def test_static_review_is_marked_prompted_not_passed(tmp_path):
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    log = record_static_review(
        ctx, scope, harness="cursor_cli", rounds=3, data_dir=tmp_path / "data"
    )
    assert log.mode == "static"
    assert log.verdict == "not_run"
    assert all(run.status == LensStatus.PROMPTED for run in log.lenses)
    assert "Self-review" in build_static_review_section(3)
    markdown = render_review_markdown(log)
    assert "多镜头自审报告" in markdown
    assert "not_run" in markdown


# --- 执行器接入 ---------------------------------------------------------------


class _ReviewProvider:
    """首轮实现 + 后续自审轮，用 calls 计数区分。"""

    name = "writer"

    def __init__(self, review_text: str | None = None) -> None:
        self.review_text = review_text or _review_text()
        self.calls: list[str] = []

    def probe(self) -> ProbeStatus:
        return ProbeStatus(status="ok", detail="writer")

    async def start_session(
        self, *, initiative_id: str, stage: str, meta: dict[str, Any] | None = None
    ) -> HarnessSession:
        return HarnessSession(provider=self.name, meta={"stage": stage})

    async def send(
        self,
        session: HarnessSession,
        prompt: str,
        *,
        cwd: str | None = None,
        context_pack: dict[str, Any] | None = None,
        extra_dirs: list[str] | None = None,
    ) -> HarnessReply:
        self.calls.append(prompt)
        if len(self.calls) == 1:
            root = Path(str(cwd or "."))
            root.mkdir(parents=True, exist_ok=True)
            (root / "implementation.md").write_text("# 实现说明\n", encoding="utf-8")
            (root / "tasks.json").write_text("[]", encoding="utf-8")
            return _reply("实现完成\n\n## Result\nok")
        return _reply(self.review_text)

    async def close(self, session: HarnessSession) -> None:
        return None


class _Registry:
    def __init__(self, provider: _ReviewProvider) -> None:
        self.provider = provider

    def get(self, name: str) -> _ReviewProvider:
        return self.provider

    def has(self, name: str) -> bool:
        return True

    def probe(self, name: str, *, refresh: bool = False) -> ProbeStatus:
        return self.provider.probe()


def _run(monkeypatch, provider: _ReviewProvider, ctx: StageContext):
    monkeypatch.setattr(
        "sortie_deck.harness_providers.base.get_harness_registry",
        lambda: _Registry(provider),
    )
    return asyncio.run(HarnessStageExecutor().run(ctx))


def test_executor_runs_review_and_attaches_report(tmp_path, monkeypatch):
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    # 这两个用例验的是自审机制本身（轮次/报告/blocking），关掉自适应避免简单任务被跳过
    monkeypatch.setattr(settings, "review_adaptive", False)
    provider = _ReviewProvider()
    result = _run(monkeypatch, provider, _ctx(tmp_path))

    assert result.status == "ok"
    assert len(provider.calls) == 4  # 1 次实现 + 3 轮自审
    assert result.meta["review"]["verdict"] == "passed"
    assert result.meta["review"]["rounds"] == 3
    assert "多镜头自审报告" in result.artifacts["review.md"]
    assert Path(result.meta["review"]["log_path"]).is_file()


def test_executor_escalates_when_review_has_blocking(tmp_path, monkeypatch):
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "review_adaptive", False)
    blocking = _review_text(
        "blocking",
        [{"severity": "blocking", "where": "src/a.py:9", "issue": "并发写覆盖", "fix": "加锁"}],
    )
    result = _run(monkeypatch, _ReviewProvider(blocking), _ctx(tmp_path))

    assert result.status == "needs_hitl"
    assert result.meta["review_blocking"] is True
    # 三个视角报的是同一条问题 → 合并去重后只剩 1 条
    assert result.meta["review"]["blocking"] == 1
    assert "blocking" in result.message


def test_executor_skips_review_for_mock_harness(tmp_path, monkeypatch):
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    ctx = _ctx(tmp_path)
    ctx = ctx.model_copy(update={"harness": "mock"})
    result = asyncio.run(HarnessStageExecutor().run(ctx))

    assert result.meta["review"]["verdict"] == "not_run"
    assert result.meta["review"]["statuses"]["correctness"] == "skipped"
    # 没真跑的阶段不产出 review.md：日志可以说明「没审」，产物不能假装有报告
    assert "review.md" not in result.artifacts


# --- 5. diff 裁剪 ---------------------------------------------------------------


def _diff_block(path: str, lines: list[str]) -> str:
    body = "\n".join(lines)
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,1 +1,1 @@\n{body}\n"
    )


def test_clip_diff_keeps_small_blocks():
    """预算内的块原样保留，不能改写 diff 正文。"""
    diff = _diff_block("src/a.py", ["+def foo():", "+    return 1"])
    out = clip_diff(diff, max_chars=10_000, max_file_lines=100)

    assert "+def foo():" in out
    assert "+    return 1" in out
    assert "已裁剪" not in out


def test_clip_diff_summarizes_oversized_file():
    """单文件超行数上限：保留文件头 + 增删行数 + 符号清单，正文省略。"""
    lines = [f"+line{i} = {i}" for i in range(80)] + ["+def big_entry():"]
    diff = _diff_block("src/big.py", lines)

    out = clip_diff(diff, max_chars=100_000, max_file_lines=10)

    assert "diff --git a/src/big.py" in out
    assert "已省略正文" in out
    assert "line40" not in out
    assert "big_entry" in out
    assert "已裁剪" in out


def test_clip_diff_drops_late_blocks_over_budget():
    """总量超预算后，后续块降级为文件头，保证前面的正文不被挤掉。"""
    first = _diff_block("src/a.py", ["+a = 1"])
    second = _diff_block("src/b.py", ["+b = 2"])

    out = clip_diff(first + second, max_chars=len(first) + 10, max_file_lines=100)

    assert "src/a.py" in out
    assert "b = 2" not in out
    assert "# [diff 已裁剪" in out


def test_clip_diff_summarizes_oversized_chars():
    """单文件字符超限同样降级（对应 TDT_SHADOW_GIT_MAX_FILE_BYTES）。"""
    diff = _diff_block("src/huge.py", ["+x = '" + "a" * 200 + "'"])

    out = clip_diff(diff, max_chars=100_000, max_file_lines=1_000, max_file_chars=50)

    assert "单文件超过 50 字符" in out
    assert "aaaa" not in out


def test_clip_diff_empty_input():
    assert clip_diff("") == ""
    assert clip_diff("   \n") == ""


# --- 6. 自审禁用工具 ------------------------------------------------------------


def test_review_disallowed_tools_parsed(monkeypatch):
    """配置按逗号切分并去空白；空串是回滚开关（不禁用）。"""
    from sortie_deck.harness_providers.executor import _review_disallowed_tools
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "review_disallowed_tools", "Read, Bash ,,")
    assert _review_disallowed_tools() == ["Read", "Bash"]

    monkeypatch.setattr(settings, "review_disallowed_tools", "")
    assert _review_disallowed_tools() == []


def test_merge_disallowed_keeps_stage_pack_intact():
    """并入自审禁用项时去重，且不能改主体回合的 pack。"""
    from sortie_deck.harness_providers.executor import _merge_disallowed

    pack = {"disallowed_tools": ["Bash"], "mcp_servers": {}}
    merged = _merge_disallowed(pack, ["Bash", "Read"])

    assert merged["disallowed_tools"] == ["Bash", "Read"]
    assert merged["mcp_servers"] == {}
    assert pack["disallowed_tools"] == ["Bash"]
    assert _merge_disallowed(pack, []) is pack


# --- 7. 会话隔离（每轮独立会话 + 改动面重采集）--------------------------------


async def test_run_review_lenses_does_not_refresh_scope_between_lenses(tmp_path):
    """并行审查看同一份改动面：轮间不重采集（重采集只在修复回合之后发生一次）。"""
    ctx = _ctx(tmp_path)
    first = ReviewScope(stage="eng_web", role="eng_web", changed_files=["src/a.py"])
    prompts: list[str] = []
    calls = {"n": 0}

    async def send(prompt: str) -> HarnessReply:
        prompts.append(prompt)
        return _reply(_review_text("passed"))

    async def refresh() -> ReviewScope:
        calls["n"] += 1
        return ReviewScope(stage="eng_web", role="eng_web", changed_files=["src/b.py"])

    log = await run_review_lenses(
        ctx,
        first,
        send,
        rounds=3,
        timeout=5,
        refresh_scope=refresh,
        data_dir=tmp_path / "data",
    )

    # 没有修复回合（全 passed）→ 一次都不需重采集
    assert calls["n"] == 0
    assert all("src/a.py" in prompt for prompt in prompts)
    assert all(run.scope_refreshed is False for run in log.lenses)
    assert log.merged_findings == []


async def test_run_review_lenses_keeps_scope_when_refresh_fails(tmp_path):
    """重采集失败（None / 异常）时沿用原 scope，不把任何视角判成 failed。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web", changed_files=["src/a.py"])
    prompts: list[str] = []

    async def send(prompt: str) -> HarnessReply:
        prompts.append(prompt)
        return _reply(_review_text("passed"))

    async def broken() -> ReviewScope | None:
        raise RuntimeError("index.lock exists")

    log = await run_review_lenses(
        ctx,
        scope,
        send,
        rounds=3,
        timeout=5,
        refresh_scope=broken,
        data_dir=tmp_path / "data",
    )

    assert [run.status for run in log.lenses] == [LensStatus.PASSED] * 3
    assert all(run.scope_refreshed is False for run in log.lenses)
    assert all("src/a.py" in prompt for prompt in prompts)


class _IsolatedSessionProvider:
    """假 provider：验证自审每轮是否新建会话（不碰真实 CLI）。"""

    name = "fake_review"

    def __init__(self) -> None:
        self.sessions: list[HarnessSession] = []
        self.prompts: list[str] = []
        self.packs: list[dict[str, Any]] = []

    async def start_session(
        self, *, initiative_id: str, stage: str, meta: dict[str, Any] | None = None
    ) -> HarnessSession:
        session = HarnessSession(
            id=f"hs_rev_{len(self.sessions) + 1}",
            provider=self.name,
            meta=dict(meta or {}),
        )
        self.sessions.append(session)
        return session

    async def send(
        self,
        session: HarnessSession,
        prompt: str,
        *,
        cwd: str | None = None,
        context_pack: dict[str, Any] | None = None,
        extra_dirs: list[str] | None = None,
        on_activity: Any = None,
    ) -> HarnessReply:
        self.prompts.append(prompt)
        self.packs.append(dict(context_pack or {}))
        return HarnessReply(
            status="ok",
            text=_review_text("passed"),
            session_id=session.id,
            native_id=f"nat_{session.id}",
        )


async def test_run_review_creates_isolated_session_per_lens(tmp_path):
    """并行审查：每个视角一个独立会话，且不供给子代理。"""
    from dataclasses import replace

    from sortie_deck.review_lens import load_review_config

    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    diff = "".join(
        _diff_block(f"src/a{i}.py", [f"+value{i} = {i}"]) for i in range(4)
    )
    ctx = _ctx(tmp_path)
    provider = _IsolatedSessionProvider()
    cfg = replace(load_review_config("fake_review"), rounds=3, adaptive=False, timeout=5.0)

    log = await HarnessStageExecutor()._run_review(
        ctx,
        _reply("implemented\n\n## Result\nok"),
        provider,
        HarnessSession(id="hs_main", provider=provider.name),
        {},
        cwd=workspace,
        extra_dirs=None,
        harness=provider.name,
        diff=diff,
        data_dir=tmp_path / "data",
        workspace=workspace,
        cfg=cfg,
    )

    assert len(provider.sessions) == 3
    assert len(log.lenses) == 3
    assert len({run.session_id for run in log.lenses}) == 3
    assert log.mode == "session_parallel"
    assert log.summary()["isolated_sessions"] == 3
    # 自审轮不供给子代理：否则「自审里再委派」的成本无法归因
    assert all(not (pack.get("subagents") or {}) for pack in provider.packs)


# --- 8. 并行审查：并发、隔离、合并去重、修复回合 -------------------------------


def _lens_run(name: str, *, status: LensStatus, findings: list[Finding] | None = None) -> LensRun:
    return LensRun(
        lens=name,
        title=name,
        round=1,
        status=status,
        findings=list(findings or []),
    )


def test_merge_findings_dedupes_same_file_and_issue():
    """同文件不同行、同一问题 → 合并为一条；severity 取最高。"""
    runs = [
        _lens_run(
            "correctness",
            status=LensStatus.MAJOR if False else LensStatus.FINDINGS,
            findings=[
                Finding(severity=Severity.MINOR, where="src/a.py:12", issue="缺少空值判断"),
            ],
        ),
        _lens_run(
            "boundaries",
            status=LensStatus.BLOCKING,
            findings=[
                Finding(severity=Severity.BLOCKING, where="src/a.py:48", issue="缺少空值判断，会崩"),
            ],
        ),
    ]

    merged = merge_findings(runs)

    assert len(merged) == 1
    assert merged[0].severity == Severity.BLOCKING
    # 保留首次出现的位置，不因为升了严重级就换行号
    assert merged[0].where == "src/a.py:12"


def test_merge_findings_keeps_different_files_apart():
    """不同文件即使 issue 相同也不合并（是两个独立的修复点）。"""
    runs = [
        _lens_run(
            "correctness",
            status=LensStatus.FINDINGS,
            findings=[
                Finding(severity=Severity.MAJOR, where="src/a.py:1", issue="未处理异常"),
                Finding(severity=Severity.MAJOR, where="src/b.py:1", issue="未处理异常"),
            ],
        )
    ]

    assert len(merge_findings(runs)) == 2


def test_findings_reaching_threshold():
    findings = [
        Finding(severity=Severity.MINOR, where="a.py:1", issue="x"),
        Finding(severity=Severity.MAJOR, where="b.py:1", issue="y"),
        Finding(severity=Severity.BLOCKING, where="c.py:1", issue="z"),
    ]

    assert [f.where for f in findings_reaching(findings, "major")] == ["b.py:1", "c.py:1"]
    assert [f.where for f in findings_reaching(findings, "minor")] == ["a.py:1", "b.py:1", "c.py:1"]
    # 非法阈值回落到 major，不能因为配置写错就放过 blocking
    assert len(findings_reaching(findings, "bogus")) == 2


async def test_parallel_lenses_start_together(tmp_path):
    """并行审查：三个视角几乎同时开始，总耗时接近单轮而非三倍。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    starts: list[float] = []

    async def send(_prompt: str) -> HarnessReply:
        starts.append(time.monotonic())
        await asyncio.sleep(0.2)
        return _reply(_review_text("passed"))

    started = time.monotonic()
    log = await run_review_lenses(
        ctx, scope, send, rounds=3, timeout=5, parallel_limit=3, data_dir=tmp_path / "data"
    )
    elapsed = time.monotonic() - started

    assert len(starts) == 3
    assert max(starts) - min(starts) < 0.1  # 同时起跑
    assert elapsed < 0.5  # 3 × 0.2s 串行会是 0.6s+
    assert log.verdict == "passed"


async def test_parallel_limit_caps_concurrency(tmp_path):
    """并发上限生效：同时运行数不超过 parallel_limit。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    running = {"now": 0, "peak": 0}

    async def send(_prompt: str) -> HarnessReply:
        running["now"] += 1
        running["peak"] = max(running["peak"], running["now"])
        await asyncio.sleep(0.05)
        running["now"] -= 1
        return _reply(_review_text("passed"))

    await run_review_lenses(
        ctx, scope, send, rounds=5, timeout=5, parallel_limit=2, data_dir=tmp_path / "data"
    )

    assert running["peak"] == 2


async def test_lenses_do_not_see_each_other_conclusions(tmp_path):
    """视角隔离：每个 prompt 都不含其它视角的结论。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    prompts: list[str] = []

    async def send(prompt: str) -> HarnessReply:
        prompts.append(prompt)
        return _reply(_review_text("findings"))

    await run_review_lenses(
        ctx, scope, send, rounds=3, timeout=5, data_dir=tmp_path / "data"
    )

    for prompt in prompts:
        assert "前面几轮结论" not in prompt
        assert "不要重复审这些角度" not in prompt
        # 并行审查必须明确告知：其它视角同时在跑、互相看不到
        assert "看不到其它视角的结论" in prompt


async def test_fix_turn_runs_once_when_findings_reach_threshold(tmp_path):
    """合并后有条目达阈值 → 修复回合跑一次；prompt 里是去重后的清单。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    fix_calls: list[str] = []

    async def send(prompt: str) -> HarnessReply:
        # 两个视角报同一条 blocking，一个报 minor
        if "正确性与不变量" in prompt or "空值与边界" in prompt:
            return _reply(
                _review_text(
                    "blocking",
                    [{"severity": "blocking", "where": "src/a.py:9", "issue": "并发写覆盖", "fix": "加锁"}],
                )
            )
        return _reply(
            _review_text(
                "findings",
                [{"severity": "minor", "where": "src/b.py:2", "issue": "命名", "fix": "重命名"}],
            )
        )

    async def fix(findings: list[Finding], current_scope: ReviewScope) -> HarnessReply:
        fix_calls.append(build_fix_prompt(findings, current_scope))
        return _reply(_review_text("passed"))

    log = await run_review_lenses(
        ctx,
        scope,
        send,
        rounds=3,
        timeout=5,
        data_dir=tmp_path / "data",
        fix_turn=fix,
        fix_min_severity="major",
    )

    assert len(fix_calls) == 1
    assert "并发写覆盖" in fix_calls[0]
    assert "命名" not in fix_calls[0]  # minor 未达阈值
    assert len(log.merged_findings) == 2  # blocking + minor 都在汇总里
    assert log.fix_turn["status"] == "ok"
    assert log.fix_turn["fixable_total"] == 1
    # verdict 由审查阶段决定，不被修复回合改写
    assert log.verdict == "blocking"


async def test_fix_turn_skipped_when_only_minor(tmp_path):
    """只有 minor 且阈值是 major → 不开修复回合。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")
    calls = {"n": 0}

    async def send(_prompt: str) -> HarnessReply:
        return _reply(
            _review_text(
                "findings",
                [{"severity": "minor", "where": "src/b.py:2", "issue": "命名", "fix": "重命名"}],
            )
        )

    async def fix(_findings: list[Finding], _scope: ReviewScope) -> HarnessReply:
        calls["n"] += 1
        return _reply(_review_text("passed"))

    log = await run_review_lenses(
        ctx, scope, send, rounds=3, timeout=5, data_dir=tmp_path / "data", fix_turn=fix
    )

    assert calls["n"] == 0
    assert log.fix_turn == {}
    assert log.verdict == "findings"


async def test_fix_turn_failure_keeps_review_verdict(tmp_path):
    """修复回合抛异常：只记 fix_turn.status=failed，审查结论不变。"""
    ctx = _ctx(tmp_path)
    scope = ReviewScope(stage="eng_web", role="eng_web")

    async def send(_prompt: str) -> HarnessReply:
        return _reply(
            _review_text(
                "blocking",
                [{"severity": "blocking", "where": "src/a.py:9", "issue": "越权", "fix": "鉴权"}],
            )
        )

    async def broken_fix(_findings: list[Finding], _scope: ReviewScope) -> HarnessReply:
        raise RuntimeError("session died")

    log = await run_review_lenses(
        ctx, scope, send, rounds=3, timeout=5, data_dir=tmp_path / "data", fix_turn=broken_fix
    )

    assert log.fix_turn["status"] == "failed"
    assert "session died" in log.fix_turn["error"]
    assert log.verdict == "blocking"
