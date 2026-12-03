"""C 项缓存与增量读：prompt cache 指标、RAG 落盘缓存、session jsonl 尾部读。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from sortie_deck.harness_providers.claude_code import _cache_usage
from sortie_deck.harness_providers.executor import HarnessStageExecutor
from sortie_deck.mission_memory import MissionMemoryStore


# --- T1 · prompt cache 命中量 -------------------------------------------------


def test_cache_usage_aggregates_across_models():
    """多模型条目按字段累加，hit_rate = read / (read + input)。"""
    usage = {
        "claude-x": {"inputTokens": 100, "cacheReadInputTokens": 900, "cacheCreationInputTokens": 50},
        "claude-y": {"inputTokens": 100, "cacheReadInputTokens": 100, "cacheCreationInputTokens": 0},
    }

    out = _cache_usage(usage)

    assert out["read"] == 1000
    assert out["creation"] == 50
    assert out["input"] == 200
    assert out["hit_rate"] == 1000 / 1200


def test_cache_usage_empty_when_provider_reports_nothing():
    """老 SDK / 网关不返回该字段时返回空 dict，调用方据此跳过观测。"""
    assert _cache_usage(None) == {}
    assert _cache_usage({}) == {}
    assert _cache_usage({"m": {"inputTokens": 0}}) == {}
    # 非 dict 结构不能抛异常（CLI 升级可能改形状）
    assert _cache_usage({"m": ["bad"]}) == {}
    assert _cache_usage({"m": {"inputTokens": "oops"}}) == {}


def test_cache_usage_zero_denominator_is_zero_rate():
    """只有 cacheCreation（首轮建缓存）时不出现除零。"""
    out = _cache_usage({"m": {"cacheCreationInputTokens": 500}})

    assert out["creation"] == 500
    assert out["hit_rate"] == 0.0


# --- T3 · RAG brief 落盘缓存 --------------------------------------------------


def _rag_ctx(tmp_path: Path, *, brief: str = "给会话页加已读状态", stage: str = "eng_web"):
    from sortie_deck.models import RoleId, StageContext

    return StageContext(
        initiative_id="ini_rag",
        thread_id="thr_rag",
        stage=stage,
        role=RoleId("eng_web"),
        brief=brief,
        artifact_dir="",
        data_dir=str(tmp_path / "data"),
    )


def test_rag_cache_roundtrip(tmp_path):
    ctx = _rag_ctx(tmp_path)
    path = HarnessStageExecutor()._rag_cache_path(ctx, settings_stub(1800))
    HarnessStageExecutor._write_rag_cache(path, "Knowledge brief:\n- [local] a: b")

    assert HarnessStageExecutor._read_rag_cache(path, 1800) == "Knowledge brief:\n- [local] a: b"


def test_rag_cache_ttl_zero_disables(tmp_path):
    """ttl<=0 表示不缓存：写入仍生效，但读取直接返回 None。"""
    ctx = _rag_ctx(tmp_path)
    path = HarnessStageExecutor()._rag_cache_path(ctx, settings_stub(0))
    HarnessStageExecutor._write_rag_cache(path, "x")

    assert HarnessStageExecutor._read_rag_cache(path, 0) is None


def test_rag_cache_expires(tmp_path):
    ctx = _rag_ctx(tmp_path)
    path = HarnessStageExecutor()._rag_cache_path(ctx, settings_stub(60))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"at": time.time() - 999, "brief": "old"}), encoding="utf-8")

    assert HarnessStageExecutor._read_rag_cache(path, 60) is None


def test_rag_cache_key_differs_by_brief_and_stage(tmp_path):
    """键含 brief 与 stage：换了需求或阶段就必须重新召回，不能串味。"""
    ex = HarnessStageExecutor()
    stub = settings_stub(1800)

    a = ex._rag_cache_path(_rag_ctx(tmp_path, brief="需求A"), stub)
    b = ex._rag_cache_path(_rag_ctx(tmp_path, brief="需求B"), stub)
    c = ex._rag_cache_path(_rag_ctx(tmp_path, brief="需求A", stage="eng_api"), stub)

    assert a != b
    assert a != c


def test_rag_cache_bad_file_falls_back(tmp_path):
    """缓存文件损坏时返回 None（重新召回），不能让阶段失败。"""
    ctx = _rag_ctx(tmp_path)
    path = HarnessStageExecutor()._rag_cache_path(ctx, settings_stub(1800))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert HarnessStageExecutor._read_rag_cache(path, 1800) is None


def test_rag_cache_skipped_without_data_dir():
    """单测等场景没有 data_dir：不建缓存，直接返回 None。"""
    from sortie_deck.models import RoleId, StageContext

    ctx = StageContext(
        initiative_id="ini_x",
        thread_id="thr_x",
        stage="eng_web",
        role=RoleId("eng_web"),
        brief="b",
        artifact_dir="",
    )

    assert HarnessStageExecutor()._rag_cache_path(ctx, settings_stub(1800)) is None


def settings_stub(ttl: float):
    """构造只带 rag_cache_ttl_seconds 的轻量配置对象。"""
    from types import SimpleNamespace

    return SimpleNamespace(rag_cache_ttl_seconds=ttl)


# --- T4 · session jsonl 尾部读 ------------------------------------------------


def test_session_log_reads_only_tail(tmp_path):
    """只取最近 N 条，且是真正最新的那几条（按文件 mtime 倒序）。"""
    store = MissionMemoryStore(tmp_path)
    for sid in ("s1", "s2"):
        for turn in range(10):
            store.record_turn(
                "ini_s", sid, stage="eng", role="eng",
                prompt=f"{sid}-{turn}", reply="r", provider="p",
            )

    rows = store.load_session_log("ini_s", limit_turns=3)

    assert len(rows) == 3
    # 最后一条必须是最新文件的最新轮次
    assert rows[-1]["prompt_head"].startswith("s2-9")


def test_session_log_tolerates_partial_line(tmp_path):
    """文件正在被追加时，尾部可能读到半行——应跳过而不是抛异常。"""
    store = MissionMemoryStore(tmp_path)
    store.record_turn("ini_p", "s1", stage="eng", role="eng", prompt="ok", reply="r", provider="p")
    path = store.sessions_dir("ini_p") / "s1.jsonl"
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"at": "broken')  # 半行

    rows = store.load_session_log("ini_p", limit_turns=5)

    assert len(rows) == 1
    assert rows[0]["prompt_head"] == "ok"


def test_session_log_empty_when_dir_missing(tmp_path):
    assert MissionMemoryStore(tmp_path).load_session_log("ini_none") == []


def test_session_log_picks_newest_files_first(tmp_path):
    """文件多了以后，必须从最新文件开始读，否则拿不到最近的轮次。"""
    store = MissionMemoryStore(tmp_path)
    sdir = store.sessions_dir("ini_m")
    sdir.mkdir(parents=True, exist_ok=True)
    for idx in range(20):
        path = sdir / f"s{idx:02d}.jsonl"
        path.write_text(
            json.dumps(
                {
                    "at": "x", "stage": "eng", "role": "eng", "provider": "p",
                    "prompt_head": f"file{idx}", "reply_head": "r",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    rows = store.load_session_log("ini_m", limit_turns=1)

    assert rows[0]["prompt_head"].startswith("file")


# --- T5 · 记忆重写标记 --------------------------------------------------------


def _mem_ctx(tmp_path: Path):
    from sortie_deck.models import RoleId, StageContext

    return StageContext(
        initiative_id="ini_mem",
        thread_id="thr_mem",
        stage="eng_web",
        role=RoleId("eng_web"),
        brief="b",
        artifact_dir="",
        data_dir=str(tmp_path / "data"),
    )


def test_memory_rewritten_first_time_is_false(tmp_path):
    """第一次没有基线可比，不算重写。"""
    ctx = _mem_ctx(tmp_path)

    assert HarnessStageExecutor._memory_rewritten(ctx, "# mem v1") is False


def test_memory_rewritten_detects_change(tmp_path):
    """同一内容重复出现不算重写；内容变了才标记。"""
    ctx = _mem_ctx(tmp_path)
    HarnessStageExecutor._memory_rewritten(ctx, "# mem v1")

    assert HarnessStageExecutor._memory_rewritten(ctx, "# mem v1") is False
    assert HarnessStageExecutor._memory_rewritten(ctx, "# mem v2") is True


def test_memory_rewritten_skips_empty_and_missing_data_dir(tmp_path):
    """空记忆与无 data_dir 都直接 False（不建标记文件）。"""
    from sortie_deck.models import RoleId, StageContext

    ctx = _mem_ctx(tmp_path)
    assert HarnessStageExecutor._memory_rewritten(ctx, "") is False

    no_dir = StageContext(
        initiative_id="ini_x", thread_id="t", stage="eng_web",
        role=RoleId("eng_web"), brief="b", artifact_dir="",
    )
    assert HarnessStageExecutor._memory_rewritten(no_dir, "# mem") is False


# --- E · 上下文瘦身 -----------------------------------------------------------

from sortie_deck.harness_providers.executor import _clip_bound_file, _clip_memory  # noqa: E402


def test_clip_memory_keeps_head_and_tail(monkeypatch, tmp_path):
    """超预算时保留头部基线 + 尾部最新，中间折叠。

    记忆是追加式的，最新决策在尾部；硬截断会注入过时内容。
    """
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "prompt_memory_max_chars", 600)
    text = "## 早期\n" + "a" * 2000 + "\n## 最新决策\n必须用 HttpOnly Cookie\n"

    out = _clip_memory(text)

    assert len(out) < len(text)
    assert out.startswith("## 早期")          # 头部基线
    assert "必须用 HttpOnly Cookie" in out     # 尾部最新
    assert "已折叠" in out                     # 中间有明确提示，不是静默截断


def test_clip_memory_noop_when_disabled_or_short(monkeypatch):
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "prompt_memory_max_chars", 0)
    long_text = "x" * 9000
    assert _clip_memory(long_text) == long_text  # 0 = 不限

    monkeypatch.setattr(settings, "prompt_memory_max_chars", 6000)
    assert _clip_memory("short") == "short"


def test_clip_bound_file_keeps_both_ends(monkeypatch):
    """绑定文件开头是目标约束、结尾是结论，两头都保留。"""
    from sortie_deck.settings import settings

    monkeypatch.setattr(settings, "prompt_bound_file_max_chars", 300)
    text = "目标：实现登录" + "m" * 3000 + "结论：已通过评审"

    out = _clip_bound_file(text, "prd.md")

    assert len(out) < len(text)
    assert out.startswith("目标：实现登录")
    assert out.endswith("结论：已通过评审")
    assert "prd.md" in out  # 提示文件名，便于 agent 按需 Read
