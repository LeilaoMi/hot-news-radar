# coding=utf-8
"""
通知调度器模块

提供统一的通知分发接口。
支持所有通知渠道的多账号配置，使用 `;` 分隔多个账号。

使用示例:
    dispatcher = NotificationDispatcher(config, get_time_func, split_content_func)
    results = dispatcher.dispatch_all(report_data, report_type, ...)
"""

from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from trendradar.core.config import (
    get_account_at_index,
    limit_accounts,
    parse_multi_account_config,
    validate_paired_configs,
)

from .senders import (
    send_to_bark,
    send_to_dingtalk,
    send_to_email,
    send_to_feishu,
    send_to_ntfy,
    send_to_slack,
    send_to_telegram,
    send_to_wework,
    send_to_generic_webhook,
)

from trendradar.core.logger import get_logger

log = get_logger(__name__)


# 类型检查时导入，运行时不导入（避免循环导入）
if TYPE_CHECKING:
    from trendradar.ai import AIAnalysisResult, AITranslator


# ---------------------------------------------------------------------------
# 进程内翻译复用
#
# 一轮运行里 HTML 生成阶段和推送阶段会各创建一个 NotificationDispatcher，
# 各自调用 translate_content 翻译同一批热榜标题（AI 成本翻倍、耗时再加一个预算周期，
# 网页和推送的译文还可能不一致）。这里在进程内缓存成功的译文：同一标题只翻译一次，
# 后续调用（含所有渠道）直接复用。AI 不可用触发熔断后，冷却期内不再重复尝试。
# ---------------------------------------------------------------------------

_TRANSLATION_MEMO_MAX = 5000
_TRANSLATION_MEMO: "OrderedDict[Tuple[str, str], str]" = OrderedDict()
_TRANSLATION_LOCK = threading.Lock()
_TRANSLATION_COOLDOWN_SECONDS = 1800
_translation_disabled_until = 0.0


def _memo_get(language: str, text: str) -> Optional[str]:
    with _TRANSLATION_LOCK:
        key = (language, text)
        value = _TRANSLATION_MEMO.get(key)
        if value is not None:
            _TRANSLATION_MEMO.move_to_end(key)
        return value


def _memo_put(language: str, text: str, translated: str) -> None:
    with _TRANSLATION_LOCK:
        _TRANSLATION_MEMO[(language, text)] = translated
        _TRANSLATION_MEMO.move_to_end((language, text))
        while len(_TRANSLATION_MEMO) > _TRANSLATION_MEMO_MAX:
            _TRANSLATION_MEMO.popitem(last=False)


def reset_translation_memo() -> None:
    """清空进程内译文缓存与熔断状态（测试用）"""
    global _translation_disabled_until
    with _TRANSLATION_LOCK:
        _TRANSLATION_MEMO.clear()
        _translation_disabled_until = 0.0


# 翻译总预算默认值：冷缓存日 355 条 ≈ 15 批 x 21.5s + 批间隔 ≈ 350s，原先写死的 300s
# 会在第 13 批左右砍掉约 50 条。总闸仍是 ai.total_budget_seconds（默认 480s）。
DEFAULT_TRANSLATE_BUDGET_SECONDS = 450.0


def _translate_budget_seconds() -> float:
    """翻译总预算：env AI_TRANSLATION_BUDGET_SECONDS > yaml ai_translation.budget_seconds > 450s；<=0 不限制。"""
    from trendradar.ai import settings  # 延迟导入：ai 包会连带导入 litellm 相关重模块

    value = settings.env_float("AI_TRANSLATION_BUDGET_SECONDS")
    if value is None:
        raw = settings.raw_section("ai_translation").get("budget_seconds")
        try:
            value = float(raw) if raw not in (None, "") else None
        except (TypeError, ValueError):
            value = None
    return DEFAULT_TRANSLATE_BUDGET_SECONDS if value is None else value


def parse_accounts(config_value: Optional[str]) -> List[str]:
    """解析多账号配置，并去掉末尾多余的空项（"t1;" → ["t1"]）

    中间的空项保留用于占位（";token2" 表示第一个账号无 token）。
    """
    accounts = parse_multi_account_config(config_value or "")
    while accounts and not accounts[-1]:
        accounts.pop()
    return accounts


def parse_webhook_templates(config_value: Optional[str]) -> List[str]:
    """解析通用 Webhook 模板。整串本身是合法 JSON 模板时不按 ; 拆分（JSON 内容里可能含分号）"""
    if not config_value or not config_value.strip():
        return []
    probe = config_value.replace("{content}", "x").replace("{title}", "x")
    try:
        json.loads(probe)
        return [config_value.strip()]
    except json.JSONDecodeError:
        return parse_accounts(config_value)


class NotificationDispatcher:
    """
    统一的多账号通知调度器

    将多账号发送逻辑封装，提供简洁的 dispatch_all 接口。
    内部处理账号解析、数量限制、配对验证等逻辑。
    """

    def __init__(
        self,
        config: Dict[str, Any],
        get_time_func: Callable,
        split_content_func: Callable,
        translator: Optional["AITranslator"] = None,
    ):
        """
        初始化通知调度器

        Args:
            config: 完整的配置字典，包含所有通知渠道的配置
            get_time_func: 获取当前时间的函数
            split_content_func: 内容分批函数
            translator: AI 翻译器实例（可选）
        """
        self.config = config
        self.get_time_func = get_time_func
        self.split_content_func = split_content_func
        self.max_accounts = config.get("MAX_ACCOUNTS_PER_CHANNEL", 3)
        self.translator = translator

    def translate_content(
        self,
        report_data: Dict,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        standalone_data: Optional[Dict] = None,
        display_regions: Optional[Dict] = None,
        skip_rss: bool = False,
        skip_standalone: bool = False,
    ) -> tuple:
        """
        翻译推送内容

        Args:
            report_data: 报告数据
            rss_items: RSS 统计条目
            rss_new_items: RSS 新增条目
            standalone_data: 独立展示区数据
            display_regions: 区域显示配置（不展示的区域跳过翻译）
            skip_rss: 跳过普通 RSS 翻译（当 RSS 已在上游翻译过时使用）
            skip_standalone: 跳过独立展示区翻译（当 standalone 已在上游翻译过时使用）

        Returns:
            tuple: (翻译后的 report_data, rss_items, rss_new_items, standalone_data)
        """
        if not self.translator or not self.translator.enabled:
            return report_data, rss_items, rss_new_items, standalone_data

        import copy
        log.info(f"[翻译] 开始翻译内容到 {self.translator.target_language}...")

        scope = self.translator.scope
        display_regions = display_regions or {}

        # 深拷贝避免修改原始数据
        report_data = copy.deepcopy(report_data)
        rss_items = copy.deepcopy(rss_items) if rss_items else None
        rss_new_items = copy.deepcopy(rss_new_items) if rss_new_items else None
        standalone_data = copy.deepcopy(standalone_data) if standalone_data else None

        # 收集所有需要翻译的标题
        titles_to_translate = []
        title_locations = []  # 记录标题位置，用于回填

        # 1. 热榜标题（scope 开启 且 区域展示）
        if scope.get("HOTLIST", True) and display_regions.get("HOTLIST", True):
            for stat_idx, stat in enumerate(report_data.get("stats", [])):
                for title_idx, title_data in enumerate(stat.get("titles", [])):
                    titles_to_translate.append(title_data.get("title", ""))
                    title_locations.append(("stats", stat_idx, title_idx))

            # 2. 新增热点标题
            for source_idx, source in enumerate(report_data.get("new_titles", [])):
                for title_idx, title_data in enumerate(source.get("titles", [])):
                    titles_to_translate.append(title_data.get("title", ""))
                    title_locations.append(("new_titles", source_idx, title_idx))

        # 3. RSS 统计标题（结构与 stats 一致：[{word, count, titles: [{title, ...}]}]）
        if not skip_rss and rss_items and scope.get("RSS", True) and display_regions.get("RSS", True):
            for stat_idx, stat in enumerate(rss_items):
                for title_idx, title_data in enumerate(stat.get("titles", [])):
                    titles_to_translate.append(title_data.get("title", ""))
                    title_locations.append(("rss_items", stat_idx, title_idx))

        # 4. RSS 新增标题（结构与 stats 一致）
        if not skip_rss and rss_new_items and scope.get("RSS", True) and display_regions.get("RSS", True) and display_regions.get("NEW_ITEMS", True):
            for stat_idx, stat in enumerate(rss_new_items):
                for title_idx, title_data in enumerate(stat.get("titles", [])):
                    titles_to_translate.append(title_data.get("title", ""))
                    title_locations.append(("rss_new_items", stat_idx, title_idx))

        # 5. 独立展示区 - 热榜平台 + RSS 源
        # 统一由 skip_standalone 控制；standalone RSS 是独立数据集，不应被 skip_rss 跳过
        if not skip_standalone and standalone_data and scope.get("STANDALONE", True) and display_regions.get("STANDALONE", False):
            for plat_idx, platform in enumerate(standalone_data.get("platforms", [])):
                for item_idx, item in enumerate(platform.get("items", [])):
                    titles_to_translate.append(item.get("title", ""))
                    title_locations.append(("standalone_platforms", plat_idx, item_idx))

            # 6. 独立展示区 - RSS 源
            for feed_idx, feed in enumerate(standalone_data.get("rss_feeds", [])):
                for item_idx, item in enumerate(feed.get("items", [])):
                    titles_to_translate.append(item.get("title", ""))
                    title_locations.append(("standalone_rss", feed_idx, item_idx))

        if not titles_to_translate:
            log.info("[翻译] 没有需要翻译的内容")
            return report_data, rss_items, rss_new_items, standalone_data

        # 进程内复用：已翻译过的标题直接回填，只把新标题送去 AI
        global _translation_disabled_until
        language = str(getattr(self.translator, "target_language", ""))
        memo_hits = 0
        pending_titles: List[str] = []
        pending_locations: List[tuple] = []
        for text, location in zip(titles_to_translate, title_locations):
            cached = _memo_get(language, text) if text and text.strip() else None
            if cached is not None:
                self._apply_translation(location, cached, report_data, rss_items, rss_new_items, standalone_data)
                memo_hits += 1
            else:
                pending_titles.append(text)
                pending_locations.append(location)
        if memo_hits:
            log.info(f"[翻译] 复用本轮已翻译结果 {memo_hits}/{len(titles_to_translate)} 条")
        if not pending_titles:
            return report_data, rss_items, rss_new_items, standalone_data
        if time.monotonic() < _translation_disabled_until:
            log.warning(
                f"[翻译] AI 翻译在本轮早些时候已熔断，跳过剩余 {len(pending_titles)} 条（保留原文）"
            )
            return report_data, rss_items, rss_new_items, standalone_data
        titles_to_translate = pending_titles
        title_locations = pending_locations

        total_count = len(titles_to_translate)
        trans_config = self.config.get("AI_TRANSLATION", {})
        batch_size = trans_config.get("BATCH_SIZE", 100)
        batch_interval = trans_config.get("BATCH_INTERVAL", 2)
        num_batches = (total_count + batch_size - 1) // batch_size

        if num_batches > 1:
            log.info(f"[翻译] 共 {total_count} 条标题待翻译，分 {num_batches} 批（每批 {batch_size} 条，间隔 {batch_interval}s）")
        else:
            log.info(f"[翻译] 共 {total_count} 条标题待翻译")

        # 分批翻译
        from trendradar.ai.translator import BatchTranslationResult

        merged_result = BatchTranslationResult(total_count=total_count)
        batch_count = 0

        # 预算与熔断：AI 服务不可用时每批会挂满超时（实测 2 次尝试 x 180s ≈ 6 分钟/批），
        # 多批会烧穿 workflow 时限导致整轮被砍、网页零更新（2026-09-13~15 事故）。
        # 翻译是锦上添花：超预算/连续失败后放弃剩余批次、保留原文，主流程照常发布；
        # 熔断后冷却期内本进程的其它 translate_content 调用（如推送阶段）不再重试。
        # 注意：预算只在批次之间检查，单批最长仍受 AI 客户端自身超时约束。
        # 总预算可配：env AI_TRANSLATION_BUDGET_SECONDS > yaml ai_translation.budget_seconds。
        translate_budget = _translate_budget_seconds()
        budget_start = time.monotonic()
        consecutive_failures = 0

        for i in range(0, total_count, batch_size):
            if batch_count > 0 and batch_interval > 0:
                time.sleep(batch_interval)
            elapsed = time.monotonic() - budget_start
            if 0 < translate_budget < elapsed:
                remaining = num_batches - batch_count
                log.error(
                    f"[翻译] 累计耗时 {elapsed:.0f}s 超预算 {translate_budget:.0f}s，"
                    f"放弃剩余 {remaining} 批共 {total_count - i} 条（保留原文，不影响发布）"
                )
                _translation_disabled_until = time.monotonic() + _TRANSLATION_COOLDOWN_SECONDS
                break
            batch_texts = titles_to_translate[i:i + batch_size]
            batch_num = batch_count + 1
            if num_batches > 1:
                log.info(f"[翻译] 第 {batch_num}/{num_batches} 批（{len(batch_texts)} 条）...")
            result = self.translator.translate_batch(batch_texts)
            # 必须先合并再判断熔断：results 与标题按位置一一对应，跳过 extend 会错位
            merged_result.results.extend(result.results)
            merged_result.success_count += result.success_count
            merged_result.fail_count += result.fail_count
            # 连续全失败熔断：单批偶发抖动可容忍，连续 2 批颗粒无收说明 AI 不可用。
            # 内容审核拦截（400）例外：它由标题内容触发，与服务是否可用无关，拆批后仍可能
            # 整批被拦；计进来就会把当天剩余的翻译全部放弃。
            if len(batch_texts) > 0 and result.success_count == 0 and not result.moderation_blocked:
                consecutive_failures += 1
                if consecutive_failures >= 2:
                    remaining_count = total_count - i - len(batch_texts)
                    log.error(
                        f"[翻译] 连续 {consecutive_failures} 批全部失败（疑似 AI 服务不可用），"
                        f"跳过剩余 {remaining_count} 条（保留原文，不影响发布）"
                    )
                    _translation_disabled_until = time.monotonic() + _TRANSLATION_COOLDOWN_SECONDS
                    break
            else:
                consecutive_failures = 0

            # debug 模式：输出每批的详细信息
            if self.config.get("DEBUG", False):
                batch_label = f"[翻译][DEBUG][批次 {batch_num}]" if num_batches > 1 else "[翻译][DEBUG]"
                if result.prompt:
                    log.info(f"{batch_label} === 发送给 AI 的 Prompt ===")
                    log.info(result.prompt)
                    log.info(f"{batch_label} === Prompt 结束 ===")
                if result.raw_response:
                    log.info(f"{batch_label} === AI 原始响应 ===")
                    log.info(result.raw_response)
                    log.info(f"{batch_label} === 响应结束 ===")
                expected = len(batch_texts)
                if result.parsed_count != expected:
                    log.info(f"{batch_label} ⚠️ 行数不匹配：期望 {expected} 条，AI 返回 {result.parsed_count} 条")
                unchanged_count = 0
                for j, res in enumerate(result.results):
                    global_idx = i + j + 1
                    if not res.success and res.error:
                        log.info(f"{batch_label} [{global_idx}] !! 失败: {res.error}")
                    elif res.original_text == res.translated_text:
                        unchanged_count += 1
                    else:
                        log.info(f"{batch_label} [{global_idx}] {res.original_text} => {res.translated_text}")
                if unchanged_count > 0:
                    log.info(f"{batch_label} （另有 {unchanged_count} 条未变化，已省略）")

            batch_count += 1

        result = merged_result

        if result.success_count == 0:
            log.info(f"[翻译] 翻译失败: {result.results[0].error if result.results else '未知错误'}")
            return report_data, rss_items, rss_new_items, standalone_data

        log.info(f"[翻译] 翻译完成: {result.success_count}/{result.total_count} 成功")

        # 回填翻译结果（仅在翻译文本非空时替换，防止空翻译覆盖原始标题），并写入进程内缓存
        for i, location in enumerate(title_locations):
            if i < len(result.results) and result.results[i].success:
                translated = result.results[i].translated_text
                if not translated or not translated.strip():
                    continue
                original = titles_to_translate[i]
                if original and original.strip():
                    _memo_put(language, original, translated)
                self._apply_translation(location, translated, report_data, rss_items, rss_new_items, standalone_data)

        return report_data, rss_items, rss_new_items, standalone_data

    @staticmethod
    def _apply_translation(location, translated, report_data, rss_items, rss_new_items, standalone_data) -> None:
        """把一条译文回填到对应位置"""
        loc_type, idx1, idx2 = location
        if loc_type == "stats":
            report_data["stats"][idx1]["titles"][idx2]["title"] = translated
        elif loc_type == "new_titles":
            report_data["new_titles"][idx1]["titles"][idx2]["title"] = translated
        elif loc_type == "rss_items" and rss_items:
            rss_items[idx1]["titles"][idx2]["title"] = translated
        elif loc_type == "rss_new_items" and rss_new_items:
            rss_new_items[idx1]["titles"][idx2]["title"] = translated
        elif loc_type == "standalone_platforms" and standalone_data:
            standalone_data["platforms"][idx1]["items"][idx2]["title"] = translated
        elif loc_type == "standalone_rss" and standalone_data:
            standalone_data["rss_feeds"][idx1]["items"][idx2]["title"] = translated

    def dispatch_all(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict] = None,
        proxy_url: Optional[str] = None,
        mode: str = "daily",
        html_file_path: Optional[str] = None,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        standalone_data: Optional[Dict] = None,
        skip_translation: bool = False,
    ) -> Dict[str, bool]:
        """
        分发通知到所有已配置的渠道（支持热榜+RSS合并推送+AI分析+独立展示区）

        Args:
            report_data: 报告数据（由 prepare_report_data 生成）
            report_type: 报告类型（如 "全天汇总"、"当前榜单"、"增量分析"）
            update_info: 版本更新信息（可选）
            proxy_url: 代理 URL（可选）
            mode: 报告模式 (daily/current/incremental)
            html_file_path: HTML 报告文件路径（邮件使用）
            rss_items: RSS 统计条目列表（用于 RSS 统计区块）
            rss_new_items: RSS 新增条目列表（用于 RSS 新增区块）
            ai_analysis: AI 分析结果（可选）
            standalone_data: 独立展示区数据（可选）
            skip_translation: 跳过翻译（当数据已在上游翻译过时使用）

        Returns:
            Dict[str, bool]: 每个渠道的发送结果，key 为渠道名，value 为是否成功
        """
        results = {}

        # 获取区域显示配置
        display_regions = self.config.get("DISPLAY", {}).get("REGIONS", {})

        # 执行翻译（如果启用，根据 display_regions 跳过不展示的区域）
        # 翻译在分发到各渠道之前只做一次，所有渠道复用同一份译文；
        # skip_translation=True 时 RSS/独立区已在上游翻译过，热榜若已在 HTML 阶段翻译过则命中进程内缓存，不会重复调用 AI
        if not skip_translation:
            report_data, rss_items, rss_new_items, standalone_data = self.translate_content(
                report_data, rss_items, rss_new_items, standalone_data, display_regions
            )
        else:
            # RSS 和独立展示区均已在上游翻译过，仅翻译热榜 report_data
            report_data, _, _, standalone_data = self.translate_content(
                report_data, standalone_data=standalone_data, display_regions=display_regions,
                skip_rss=True, skip_standalone=True,
            )

        # 飞书
        if self.config.get("FEISHU_WEBHOOK_URL"):
            results["feishu"] = self._send_feishu(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # 钉钉
        if self.config.get("DINGTALK_WEBHOOK_URL"):
            results["dingtalk"] = self._send_dingtalk(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # 企业微信
        if self.config.get("WEWORK_WEBHOOK_URL"):
            results["wework"] = self._send_wework(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # Telegram（需要配对验证）
        if self.config.get("TELEGRAM_BOT_TOKEN") and self.config.get("TELEGRAM_CHAT_ID"):
            results["telegram"] = self._send_telegram(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # ntfy（需要配对验证）
        if self.config.get("NTFY_SERVER_URL") and self.config.get("NTFY_TOPIC"):
            results["ntfy"] = self._send_ntfy(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # Bark
        if self.config.get("BARK_URL"):
            results["bark"] = self._send_bark(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # Slack
        if self.config.get("SLACK_WEBHOOK_URL"):
            results["slack"] = self._send_slack(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # 通用 Webhook
        if self.config.get("GENERIC_WEBHOOK_URL"):
            results["generic_webhook"] = self._send_generic_webhook(
                report_data, report_type, update_info, proxy_url, mode, rss_items, rss_new_items,
                ai_analysis, display_regions, standalone_data
            )

        # 邮件（保持原有逻辑，已支持多收件人，AI 分析已嵌入 HTML）
        if (
            self.config.get("EMAIL_FROM")
            and self.config.get("EMAIL_PASSWORD")
            and self.config.get("EMAIL_TO")
        ):
            results["email"] = self._send_email(report_type, html_file_path)

        return results

    def _send_to_multi_accounts(
        self,
        channel_name: str,
        config_value: str,
        send_func: Callable[..., bool],
        **kwargs,
    ) -> bool:
        """
        通用多账号发送逻辑

        Args:
            channel_name: 渠道名称（用于日志和账号数量限制提示）
            config_value: 配置值（可能包含多个账号，用 ; 分隔）
            send_func: 发送函数，签名为 (account, account_label=..., **kwargs) -> bool
            **kwargs: 传递给发送函数的其他参数

        Returns:
            bool: 任一账号发送成功则返回 True
        """
        accounts = parse_accounts(config_value)
        if not accounts:
            return False

        accounts = limit_accounts(accounts, self.max_accounts, channel_name)
        results = []

        for i, account in enumerate(accounts):
            if account:
                account_label = f"账号{i+1}" if len(accounts) > 1 else ""
                result = send_func(account, account_label=account_label, **kwargs)
                results.append(result)

        return any(results) if results else False

    def _apply_display_regions(
        self,
        report_data: Dict,
        display_regions: Optional[Dict],
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        standalone_data: Optional[Dict] = None,
    ) -> tuple:
        """根据 display_regions 过滤各区域数据，返回 (report_data, rss_items, rss_new_items, ai_analysis, standalone_data)"""
        display_regions = display_regions or {}
        if not display_regions.get("HOTLIST", True):
            report_data = {"stats": [], "failed_ids": [], "new_titles": [], "id_to_name": {}}
        show_rss = display_regions.get("RSS", True)
        return (
            report_data,
            rss_items if show_rss else None,
            rss_new_items if (show_rss and display_regions.get("NEW_ITEMS", True)) else None,
            ai_analysis if display_regions.get("AI_ANALYSIS", True) else None,
            standalone_data if display_regions.get("STANDALONE", False) else None,
        )

    def _send_feishu(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到飞书（多账号，支持热榜+RSS合并+AI分析+独立展示区）"""
        rd, ri, rn, ai, sd = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )

        return self._send_to_multi_accounts(
            channel_name="飞书",
            config_value=self.config["FEISHU_WEBHOOK_URL"],
            send_func=lambda url, account_label: send_to_feishu(
                webhook_url=url,
                report_data=rd,
                report_type=report_type,
                update_info=update_info,
                proxy_url=proxy_url,
                mode=mode,
                account_label=account_label,
                batch_size=self.config.get("FEISHU_BATCH_SIZE", 29000),
                batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                split_content_func=self.split_content_func,
                get_time_func=self.get_time_func,
                rss_items=ri,
                rss_new_items=rn,
                ai_analysis=ai,
                display_regions=display_regions or {},
                standalone_data=sd,
            ),
        )

    def _send_dingtalk(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到钉钉（多账号，支持热榜+RSS合并+AI分析+独立展示区）"""
        rd, ri, rn, ai, sd = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )

        return self._send_to_multi_accounts(
            channel_name="钉钉",
            config_value=self.config["DINGTALK_WEBHOOK_URL"],
            send_func=lambda url, account_label: send_to_dingtalk(
                webhook_url=url,
                report_data=rd,
                report_type=report_type,
                update_info=update_info,
                proxy_url=proxy_url,
                mode=mode,
                account_label=account_label,
                batch_size=self.config.get("DINGTALK_BATCH_SIZE", 20000),
                batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                split_content_func=self.split_content_func,
                rss_items=ri,
                rss_new_items=rn,
                ai_analysis=ai,
                display_regions=display_regions or {},
                standalone_data=sd,
            ),
        )

    def _send_wework(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到企业微信（多账号，支持热榜+RSS合并+AI分析+独立展示区）"""
        rd, ri, rn, ai, sd = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )

        return self._send_to_multi_accounts(
            channel_name="企业微信",
            config_value=self.config["WEWORK_WEBHOOK_URL"],
            send_func=lambda url, account_label: send_to_wework(
                webhook_url=url,
                report_data=rd,
                report_type=report_type,
                update_info=update_info,
                proxy_url=proxy_url,
                mode=mode,
                account_label=account_label,
                batch_size=self.config.get("MESSAGE_BATCH_SIZE", 4000),
                batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                msg_type=self.config.get("WEWORK_MSG_TYPE", "markdown"),
                split_content_func=self.split_content_func,
                rss_items=ri,
                rss_new_items=rn,
                ai_analysis=ai,
                display_regions=display_regions or {},
                standalone_data=sd,
            ),
        )

    def _send_telegram(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到 Telegram（多账号，需验证 token 和 chat_id 配对，支持热榜+RSS合并+AI分析+独立展示区）"""
        report_data, rss_items, rss_new_items, ai_analysis, standalone_data = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )
        display_regions = display_regions or {}

        telegram_tokens = parse_accounts(self.config["TELEGRAM_BOT_TOKEN"])
        telegram_chat_ids = parse_accounts(self.config["TELEGRAM_CHAT_ID"])

        if not telegram_tokens or not telegram_chat_ids:
            return False

        valid, count = validate_paired_configs(
            {"bot_token": telegram_tokens, "chat_id": telegram_chat_ids},
            "Telegram",
            required_keys=["bot_token", "chat_id"],
        )
        if not valid or count == 0:
            return False

        telegram_tokens = limit_accounts(telegram_tokens, self.max_accounts, "Telegram")
        telegram_chat_ids = telegram_chat_ids[: len(telegram_tokens)]

        results = []
        for i in range(len(telegram_tokens)):
            token = telegram_tokens[i]
            chat_id = telegram_chat_ids[i]
            if token and chat_id:
                account_label = f"账号{i+1}" if len(telegram_tokens) > 1 else ""
                result = send_to_telegram(
                    bot_token=token,
                    chat_id=chat_id,
                    report_data=report_data,
                    report_type=report_type,
                    update_info=update_info,
                    proxy_url=proxy_url,
                    mode=mode,
                    account_label=account_label,
                    batch_size=self.config.get("MESSAGE_BATCH_SIZE", 4000),
                    batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                    split_content_func=self.split_content_func,
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    ai_analysis=ai_analysis,
                    display_regions=display_regions,
                    standalone_data=standalone_data,
                )
                results.append(result)

        return any(results) if results else False

    def _send_ntfy(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到 ntfy（多账号，需验证 topic 和 token 配对，支持热榜+RSS合并+AI分析+独立展示区）"""
        report_data, rss_items, rss_new_items, ai_analysis, standalone_data = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )
        display_regions = display_regions or {}

        ntfy_server_url = self.config["NTFY_SERVER_URL"]
        ntfy_topics = parse_accounts(self.config["NTFY_TOPIC"])
        ntfy_tokens = parse_accounts(self.config.get("NTFY_TOKEN", ""))

        if not ntfy_server_url or not ntfy_topics:
            return False

        if ntfy_tokens and len(ntfy_tokens) != len(ntfy_topics):
            log.info(
                f"❌ ntfy 配置错误：topic 数量({len(ntfy_topics)})与 token 数量({len(ntfy_tokens)})不一致，跳过 ntfy 推送"
            )
            return False

        ntfy_topics = limit_accounts(ntfy_topics, self.max_accounts, "ntfy")
        if ntfy_tokens:
            ntfy_tokens = ntfy_tokens[: len(ntfy_topics)]

        results = []
        for i, topic in enumerate(ntfy_topics):
            if topic:
                token = get_account_at_index(ntfy_tokens, i, "") if ntfy_tokens else ""
                account_label = f"账号{i+1}" if len(ntfy_topics) > 1 else ""
                result = send_to_ntfy(
                    server_url=ntfy_server_url,
                    topic=topic,
                    token=token,
                    report_data=report_data,
                    report_type=report_type,
                    update_info=update_info,
                    proxy_url=proxy_url,
                    mode=mode,
                    account_label=account_label,
                    batch_size=self.config.get("NTFY_BATCH_SIZE", 3800),
                    split_content_func=self.split_content_func,
                    rss_items=rss_items,
                    rss_new_items=rss_new_items,
                    ai_analysis=ai_analysis,
                    display_regions=display_regions,
                    standalone_data=standalone_data,
                )
                results.append(result)

        return any(results) if results else False

    def _send_bark(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到 Bark（多账号，支持热榜+RSS合并+AI分析+独立展示区）"""
        rd, ri, rn, ai, sd = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )

        return self._send_to_multi_accounts(
            channel_name="Bark",
            config_value=self.config["BARK_URL"],
            send_func=lambda url, account_label: send_to_bark(
                bark_url=url,
                report_data=rd,
                report_type=report_type,
                update_info=update_info,
                proxy_url=proxy_url,
                mode=mode,
                account_label=account_label,
                batch_size=self.config.get("BARK_BATCH_SIZE", 3600),
                batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                split_content_func=self.split_content_func,
                rss_items=ri,
                rss_new_items=rn,
                ai_analysis=ai,
                display_regions=display_regions or {},
                standalone_data=sd,
            ),
        )

    def _send_slack(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到 Slack（多账号，支持热榜+RSS合并+AI分析+独立展示区）"""
        rd, ri, rn, ai, sd = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )

        return self._send_to_multi_accounts(
            channel_name="Slack",
            config_value=self.config["SLACK_WEBHOOK_URL"],
            send_func=lambda url, account_label: send_to_slack(
                webhook_url=url,
                report_data=rd,
                report_type=report_type,
                update_info=update_info,
                proxy_url=proxy_url,
                mode=mode,
                account_label=account_label,
                batch_size=self.config.get("SLACK_BATCH_SIZE", 4000),
                batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                split_content_func=self.split_content_func,
                rss_items=ri,
                rss_new_items=rn,
                ai_analysis=ai,
                display_regions=display_regions or {},
                standalone_data=sd,
            ),
        )

    def _send_generic_webhook(
        self,
        report_data: Dict,
        report_type: str,
        update_info: Optional[Dict],
        proxy_url: Optional[str],
        mode: str,
        rss_items: Optional[List[Dict]] = None,
        rss_new_items: Optional[List[Dict]] = None,
        ai_analysis: Optional[AIAnalysisResult] = None,
        display_regions: Optional[Dict] = None,
        standalone_data: Optional[Dict] = None,
    ) -> bool:
        """发送到通用 Webhook（多账号，支持热榜+RSS合并+AI分析+独立展示区）"""
        report_data, rss_items, rss_new_items, ai_analysis, standalone_data = self._apply_display_regions(
            report_data, display_regions, rss_items, rss_new_items, ai_analysis, standalone_data
        )
        display_regions = display_regions or {}

        urls = parse_accounts(self.config.get("GENERIC_WEBHOOK_URL", ""))
        templates = parse_webhook_templates(self.config.get("GENERIC_WEBHOOK_TEMPLATE", ""))

        if not urls:
            return False

        urls = limit_accounts(urls, self.max_accounts, "通用Webhook")
        results = []

        for i, url in enumerate(urls):
            if not url:
                continue

            template = ""
            if templates:
                if i < len(templates):
                    template = templates[i]
                elif len(templates) == 1:
                    template = templates[0]

            account_label = f"账号{i+1}" if len(urls) > 1 else ""

            result = send_to_generic_webhook(
                webhook_url=url,
                payload_template=template,
                report_data=report_data,
                report_type=report_type,
                update_info=update_info,
                proxy_url=proxy_url,
                mode=mode,
                account_label=account_label,
                batch_size=self.config.get("MESSAGE_BATCH_SIZE", 4000),
                batch_interval=self.config.get("BATCH_SEND_INTERVAL", 1.0),
                split_content_func=self.split_content_func,
                rss_items=rss_items,
                rss_new_items=rss_new_items,
                ai_analysis=ai_analysis,
                display_regions=display_regions,
                standalone_data=standalone_data,
            )
            results.append(result)

        return any(results) if results else False

    def _send_email(
        self,
        report_type: str,
        html_file_path: Optional[str],
    ) -> bool:
        """发送邮件（保持原有逻辑，已支持多收件人）

        Note:
            AI 分析内容已在 HTML 生成时嵌入，无需在此传递
        """
        return send_to_email(
            from_email=self.config["EMAIL_FROM"],
            password=self.config["EMAIL_PASSWORD"],
            to_email=self.config["EMAIL_TO"],
            report_type=report_type,
            html_file_path=html_file_path,
            custom_smtp_server=self.config.get("EMAIL_SMTP_SERVER", ""),
            custom_smtp_port=self.config.get("EMAIL_SMTP_PORT", ""),
            get_time_func=self.get_time_func,
        )

