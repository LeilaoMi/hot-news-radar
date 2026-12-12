# coding=utf-8
"""翻译内容审核拦截的隔离与熔断语义，以及翻译总预算的可配置读取。

旧行为（本文件在修复前全部红）：
- 审核拒绝按整批失败处理，25 条里 24 条正常标题被连坐丢弃；
- 审核 400 计入服务不可用熔断，连续几次就关掉整进程 AI 功能；
- 调度器连续 2 批零成功即放弃剩余翻译，两批被审核拦就丢掉 200 多条；
- 翻译总预算写死 300s，冷缓存日（355 条 ≈ 15 批）会被砍掉尾巴。
"""

import sys
import time
import types

import pytest

from trendradar.ai import budget as budget_mod
from trendradar.ai import settings
from trendradar.ai.budget import AIBudget
from trendradar.ai.client import AIClient
from trendradar.ai.translator import AITranslator, BatchTranslationResult, TranslationResult
from trendradar.notification import dispatcher as dispatcher_mod
from trendradar.notification.dispatcher import NotificationDispatcher, reset_translation_memo

from test_notification_helpers import make_title, splitter

BAD_TITLE = "某地发生敏感事件引发争议"


class ModerationError(Exception):
    """模拟 litellm.BadRequestError：GLM 内容审核拒绝整批请求。"""

    status_code = 400


def _moderation_message() -> str:
    return "系统检测到输入或生成内容可能包含不安全或敏感内容，请修改后重试"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("ai:\n  model: openai/m\n", encoding="utf-8")
    monkeypatch.setenv("CONFIG_PATH", str(cfg))
    monkeypatch.setenv("AI_CACHE_DB", str(tmp_path / "ai_cache.db"))
    for key in ("AI_MODEL", "AI_TRANSLATION_BATCH_SIZE", "AI_TRANSLATION_BATCH_INTERVAL",
                "AI_TRANSLATION_BUDGET_SECONDS", "AI_TOTAL_BUDGET_SECONDS"):
        monkeypatch.delenv(key, raising=False)
    settings.reset_cache()
    budget_mod.reset_budget(AIBudget(total_seconds=0, min_request_seconds=0, circuit_threshold=0))
    reset_translation_memo()
    yield cfg
    settings.reset_cache()
    budget_mod.reset_budget()
    reset_translation_memo()


# ---------------------------------------------------------------------------
# P1-1 审核拦截按二分拆批隔离
# ---------------------------------------------------------------------------

class _RecordingTranslator(AITranslator):
    """记录每次请求的 prompt；请求里出现敏感标题时抛审核拒绝。"""

    def __init__(self, batch_size: int = 25):
        super().__init__(
            {"ENABLED": True, "LANGUAGE": "中文", "BATCH_SIZE": batch_size, "BATCH_INTERVAL": 0},
            {"MODEL": "openai/m", "API_KEY": "k"},
        )
        self.calls: list = []

    def _call_ai(self, user_prompt: str) -> str:
        self.calls.append(user_prompt)
        if BAD_TITLE in user_prompt:
            raise ModerationError(_moderation_message())
        lines = [ln for ln in user_prompt.splitlines() if ln.startswith("[")]
        return "\n".join(f"{ln.split(']', 1)[0]}] 译:{ln.split(']', 1)[1].strip()}" for ln in lines)


def test_moderation_rejection_splits_batch_so_other_titles_translate():
    texts = [f"标题{i}" for i in range(25)]
    texts[7] = BAD_TITLE
    translator = _RecordingTranslator()

    result = translator.translate_batch(texts)

    failed = [r.original_text for r in result.results if not r.success]
    assert len(translator.calls) > 1, "审核拦截后应拆批重试，而不是整批放弃"
    assert BAD_TITLE in failed, "被审核的标题本身保留原文"
    assert result.success_count >= 18, f"正常标题不该被连坐，实际只成功 {result.success_count}/25"
    assert len(failed) <= 7, f"最多丢掉包含敏感标题的那一小批，实际丢掉 {failed}"


def test_moderation_flag_marks_batch_but_single_title_is_not_split():
    translator = _RecordingTranslator()

    result = translator.translate_batch([BAD_TITLE])

    assert result.success_count == 0
    assert result.moderation_blocked is True
    assert len(translator.calls) == 1, "单条请求无法再拆，不该无限重试"


# ---------------------------------------------------------------------------
# P1-2 审核拦截不计入"服务不可用"熔断
# ---------------------------------------------------------------------------

def _install_fake_litellm(monkeypatch, handler):
    mod = types.ModuleType("litellm")
    setattr(mod, "completion", handler)
    monkeypatch.setitem(sys.modules, "litellm", mod)


def test_moderation_400_does_not_open_circuit_but_timeout_does(monkeypatch):
    budget = budget_mod.reset_budget(AIBudget(total_seconds=0, min_request_seconds=0, circuit_threshold=2))
    _install_fake_litellm(monkeypatch, lambda **kw: (_ for _ in ()).throw(ModerationError(_moderation_message())))
    client = AIClient({"MODEL": "openai/x", "API_KEY": "k", "FEATURE": "translation"})

    for _ in range(4):
        with pytest.raises(ModerationError):
            client.chat([{"role": "user", "content": "hi"}])
    assert budget.circuit_open is False, "审核 400 说明服务在线，不该触发服务不可用熔断"

    budget_mod.reset_budget(AIBudget(total_seconds=0, min_request_seconds=0, circuit_threshold=2))
    _install_fake_litellm(monkeypatch, lambda **kw: (_ for _ in ()).throw(TimeoutError("slow")))
    for _ in range(2):
        with pytest.raises(TimeoutError):
            client.chat([{"role": "user", "content": "hi"}])
    assert budget_mod.get_budget().circuit_open is True, "超时仍应照旧熔断"


class _BatchTranslator:
    """调度器用假翻译器：ok / moderated（整批被审核拦）/ outage（服务侧失败）。"""

    enabled = True
    target_language = "English"
    scope = {"HOTLIST": True, "RSS": True, "STANDALONE": True}

    def __init__(self, mode: str = "ok", seconds_per_batch: float = 0.0):
        self.calls: list = []
        self.mode = mode
        self.seconds_per_batch = seconds_per_batch

    def translate_batch(self, texts):
        self.calls.append(list(texts))
        if self.seconds_per_batch:
            time.sleep(self.seconds_per_batch)
        if self.mode == "moderated":
            results = [TranslationResult(original_text=t, error="批量翻译失败: 内容审核拦截") for t in texts]
        elif self.mode == "outage":
            results = [TranslationResult(original_text=t, error="批量翻译失败: TimeoutError: slow") for t in texts]
        else:
            results = [TranslationResult(original_text=t, translated_text=f"EN:{t}", success=True) for t in texts]
        batch = BatchTranslationResult(results=results, total_count=len(texts))
        batch.success_count = sum(1 for r in results if r.success)
        batch.fail_count = len(texts) - batch.success_count
        batch.moderation_blocked = self.mode == "moderated"
        return batch


def _dispatcher(translator):
    config = {"AI_TRANSLATION": {"BATCH_SIZE": 25, "BATCH_INTERVAL": 0}, "DISPLAY": {"REGIONS": {}}}
    return NotificationDispatcher(config, get_time_func=lambda: None, split_content_func=splitter(),
                                  translator=translator)


def _big_report(count: int = 250):
    """构造报告：只有热榜一个分区，标题数正好 count（每批 25 条时共 10 批）。"""
    return {
        "stats": [{"word": "财经", "count": count, "titles": [make_title(f"标题{i}") for i in range(count)]}],
        "new_titles": [],
        "failed_ids": [],
        "id_to_name": {},
        "total_new_count": 0,
    }


def test_moderation_does_not_trip_translation_breaker():
    translator = _BatchTranslator(mode="moderated")
    _dispatcher(translator).translate_content(report_data=_big_report(), skip_rss=True, skip_standalone=True)

    assert len(translator.calls) == 10, "审核拦截不算 AI 不可用，剩余批次仍要尝试"


def test_ai_outage_still_trips_translation_breaker():
    """反向对照：真正零成功且不是审核拦的批次（如超时）仍然熔断。"""
    translator = _BatchTranslator(mode="outage")
    _dispatcher(translator).translate_content(report_data=_big_report(), skip_rss=True, skip_standalone=True)

    assert len(translator.calls) == 2, "连续 2 批零成功且与服务可用无关时才放弃剩余批次"


def test_translation_loop_honors_configured_budget(monkeypatch):
    monkeypatch.setenv("AI_TRANSLATION_BUDGET_SECONDS", "0.5")
    slow = _BatchTranslator(seconds_per_batch=0.4)
    _dispatcher(slow).translate_content(report_data=_big_report(), skip_rss=True, skip_standalone=True)
    assert 0 < len(slow.calls) < 10, f"小预算应提前停，实际跑了 {len(slow.calls)} 批"

    reset_translation_memo()
    monkeypatch.setenv("AI_TRANSLATION_BUDGET_SECONDS", "450")
    roomy = _BatchTranslator()
    _dispatcher(roomy).translate_content(report_data=_big_report(), skip_rss=True, skip_standalone=True)
    assert len(roomy.calls) == 10, "450s 预算足以跑完 250 条（10 批）"


def test_translate_budget_defaults_to_450_and_reads_env_then_yaml(_isolate, monkeypatch):
    assert dispatcher_mod.DEFAULT_TRANSLATE_BUDGET_SECONDS == 450
    assert dispatcher_mod._translate_budget_seconds() == 450

    _isolate.write_text("ai_translation:\n  budget_seconds: 400\n", encoding="utf-8")
    settings.reset_cache()
    assert dispatcher_mod._translate_budget_seconds() == 400

    monkeypatch.setenv("AI_TRANSLATION_BUDGET_SECONDS", "120")
    assert dispatcher_mod._translate_budget_seconds() == 120
