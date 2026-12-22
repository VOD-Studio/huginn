"""Meter provider-reported AI usage without storing prompts or generated content."""

from __future__ import annotations

import json
import math
import os
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import Config, ConfigError, _int
from .store import Store

_UNKNOWN_TOKENS = 1_000


class UsageLimit(Exception):
    """Quota or rate refusal, safe to show directly to the user."""


@dataclass
class _Action:
    user_id: int
    started: bool = False


def _limit(name: str, default: int) -> int:
    value = _int(name, default)
    if not 1 <= value <= 2_147_483_647:
        raise ConfigError(f"{name} must be between 1 and 2147483647")
    return value


def _prices() -> dict[str, dict[str, float]]:
    raw = os.environ.get("HUGINN_AI_PRICES", "").strip()
    if not raw:
        return {}
    try:
        prices = json.loads(raw, parse_int=float)
    except ValueError:
        raise ConfigError("HUGINN_AI_PRICES must be a JSON object") from None
    if not isinstance(prices, dict):
        raise ConfigError("HUGINN_AI_PRICES must be a JSON object")
    for model, rates in prices.items():
        if (not model.strip() or not isinstance(rates, dict) or not rates
                or rates.keys() - {"input", "cached", "output", "per_image"}
                or (rates.keys() != {"per_image"} and not {"input", "output"} <= rates.keys())
                or any(type(v) is not float or not math.isfinite(v) or v < 0 for v in rates.values())):
            raise ConfigError("HUGINN_AI_PRICES requires nonnegative input/output rates "
                              "(optional cached) and/or per_image for each model")
    return prices


def _get(obj, name: str):
    return obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)


def _count(obj, name: str) -> int | None:
    n = _get(obj, name)
    return n if type(n) is int and n >= 0 else None


def _summary(stats: Counter) -> str:
    calls = stats["calls"]
    lines = [f"调用 {calls} 次，生成图片 {stats['images']} 张"]
    if stats["totals"]:
        lines.append(f"已知 Token {stats['tokens']:,}")
    if stats["input_calls"]:
        lines.append(f"已知输入 {stats['inputs']:,}（含缓存 {stats['cached']:,}）")
    if stats["output_calls"]:
        lines.append(f"已知输出 {stats['outputs']:,}")
    if missing := stats["incomplete"]:
        lines.append(f"{missing} 次未返回完整 Token 用量")
    if priced := stats["priced"]:
        amount = stats["cost"]
        usd = "< $0.000000001" if 0 < amount < 1e-9 else f"${amount:.9f}".rstrip("0").rstrip(".")
        lines.append(f"预估费用 {usd} USD" + (f"（仅 {priced} 次）" if priced < calls else ""))
    if priced < calls:
        unknown = stats["unpriced"]
        reasons = []
        if unknown:
            reasons.append(f"{unknown} 次未配置价格")
        if missing := calls - priced - unknown:
            reasons.append(f"{missing} 次缺少计费用量")
        lines.append("费用未知：" + "，".join(reasons))
    return "\n".join(lines)


class Usage:
    def __init__(self, store: Store, cfg: Config):
        self.db = store.db
        self.tz = cfg.tz
        self.prices = _prices()
        self.daily_tokens = _limit("HUGINN_AI_DAILY_TOKENS", 200_000)
        self.burst = _limit("HUGINN_AI_BURST", 10)
        self.window = _limit("HUGINN_AI_WINDOW_SECONDS", 60)
        self._actor = ContextVar[_Action | None]("usage_actor", default=None)
        self._pending: Counter[int] = Counter()
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS ai_usage (
                created_at INTEGER NOT NULL,
                user_id INTEGER,
                model TEXT NOT NULL,
                inputs INTEGER,
                cached INTEGER,
                outputs INTEGER,
                tokens INTEGER,
                images INTEGER,
                unpriced INTEGER NOT NULL,
                cost REAL
            );
            CREATE INDEX IF NOT EXISTS ai_usage_by_user ON ai_usage (user_id, created_at);
            CREATE INDEX IF NOT EXISTS ai_usage_by_time ON ai_usage (created_at);
            CREATE TABLE IF NOT EXISTS ai_requests (
                user_id INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS ai_requests_by_user ON ai_requests (user_id, created_at);
            CREATE INDEX IF NOT EXISTS ai_requests_by_time ON ai_requests (created_at);
        """)

    @contextmanager
    def actor(self, user_id: int | None) -> Iterator[None]:
        # Tasks spawned for parallel chunks inherit the same action object.
        token = self._actor.set(_Action(user_id) if user_id is not None else None)
        try:
            yield
        finally:
            self._actor.reset(token)

    def _quota(self, user_id: int, now: float) -> tuple[int, int, datetime]:
        start = datetime.fromtimestamp(now, self.tz).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
        end = start + timedelta(days=1)
        # Partial usage is a lower bound. Never turn this quota debit into a
        # fabricated token total or a price in the provider usage ledger.
        spent, unknown = self.db.execute("""
            SELECT coalesce(sum(coalesce(tokens, max(?, coalesce(inputs, 0), coalesce(outputs, 0)))), 0),
                   count(*) - count(tokens)
            FROM ai_usage WHERE user_id = ? AND created_at >= ? AND created_at < ?
        """, (_UNKNOWN_TOKENS, user_id, int(start.timestamp()), int(end.timestamp()))).fetchone()
        return max(0, self.daily_tokens - spent - self._pending[user_id]), unknown, end

    def _start(self, action: _Action, now: float) -> None:
        cutoff = now - self.window
        row = self.db.execute("""
            SELECT created_at FROM ai_requests WHERE user_id = ? AND created_at > ?
            ORDER BY created_at DESC LIMIT 1 OFFSET ?
        """, (action.user_id, cutoff, self.burst - 1)).fetchone()
        if row:
            reset = datetime.fromtimestamp(math.ceil(row[0] + self.window), self.tz)
            raise UsageLimit(f"AI 请求过于频繁（{self.window} 秒内最多 {self.burst} 次），"
                             f"请在 {reset:%m-%d %H:%M:%S}（{self.tz}）后再试。")
        self.db.execute("DELETE FROM ai_requests WHERE created_at <= ?", (cutoff,))
        self.db.execute("INSERT INTO ai_requests VALUES (?, ?)", (action.user_id, now))
        action.started = True

    @contextmanager
    def request(self) -> Iterator[None]:
        """Reserve synchronously on the store's event loop, release after recording or cancellation."""
        action = self._actor.get()
        if action is None:
            yield
            return
        uid = action.user_id
        now = time.time()
        remaining, _, reset = self._quota(uid, now)
        if not remaining:
            if self._pending[uid]:
                raise UsageLimit(f"今日 AI 额度暂时不足，请等正在生成的回答结束后再试。"
                                 f"额度将在 {reset:%m-%d %H:%M}（{self.tz}）重置。")
            raise UsageLimit(f"今日 AI 额度（{self.daily_tokens:,} Token）已用完，"
                             f"请在 {reset:%m-%d %H:%M}（{self.tz}）重置后再试。")
        if not action.started:
            self._start(action, now)
        # Preserve independent conversations and parallel chunks. Until the
        # provider returns actual usage, reserve the same debit as unknown usage.
        reserve = min(remaining, _UNKNOWN_TOKENS)
        self._pending[uid] += reserve
        try:
            yield
        finally:
            self._pending[uid] -= reserve
            if not self._pending[uid]:
                del self._pending[uid]

    def record(self, model: str, response, *, image: bool = False) -> None:
        usage = _get(response, "usage")
        inputs = _count(usage, "input_tokens")
        outputs = _count(usage, "output_tokens")
        cached = _count(_get(usage, "input_tokens_details"), "cached_tokens") or 0
        tokens = _count(usage, "total_tokens")
        if inputs is not None and outputs is not None:
            tokens = inputs + outputs
        data = _get(response, "data") if image else None
        images = len(data) if isinstance(data, (list, tuple)) else None

        # Snapshot cost now: changing the tariff must not reprice historical calls.
        rates = self.prices.get(model, {})
        cost = None
        if image and "per_image" in rates:
            unpriced = False
            if images is not None:
                cost = images * rates["per_image"]
        else:
            unpriced = "input" not in rates
            if not unpriced and inputs is not None and outputs is not None and cached <= inputs:
                cost = ((inputs - cached) * rates["input"] + cached * rates.get("cached", rates["input"])
                        + outputs * rates["output"]) / 1_000_000
        action = self._actor.get()
        self.db.execute("""
            INSERT INTO ai_usage (created_at, user_id, model, inputs, cached, outputs, tokens, images, unpriced, cost)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (int(time.time()), action.user_id if action else None, model, inputs, cached, outputs,
              tokens, images, unpriced, cost))

    def report(self, user_id: int | None, period: str) -> str:
        label = {"today": "今日", "month": "本月", "all": "全部"}[period]
        title = f"AI 用量 · {label}（{self.tz}）"
        now = time.time()
        conditions = []
        params = []
        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(user_id)
        if period != "all":
            start = datetime.fromtimestamp(now, self.tz).replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
            if period == "month":
                start = start.replace(day=1)
                end = (start + timedelta(days=31)).replace(day=1)
            else:
                end = start + timedelta(days=1)
            conditions.append("created_at >= ? AND created_at < ?")
            params.extend((int(start.timestamp()), int(end.timestamp())))
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        rows = self.db.execute("""
            SELECT user_id, count(*) AS calls, coalesce(sum(images), 0) AS images,
                   count(tokens) AS totals, coalesce(sum(tokens), 0) AS tokens,
                   coalesce(sum(inputs), 0) AS inputs, coalesce(sum(outputs), 0) AS outputs,
                   sum(cached) AS cached, count(inputs) AS input_calls, count(outputs) AS output_calls,
                   sum(inputs IS NULL OR outputs IS NULL) AS incomplete,
                   count(cost) AS priced, sum(unpriced) AS unpriced, total(cost) AS cost
            FROM ai_usage
        """ + where + " GROUP BY user_id ORDER BY user_id", params)
        totals = Counter()
        users = []
        for row in rows:
            stats = Counter(dict(row))
            uid = stats.pop("user_id")
            totals.update(stats)
            if user_id is None:
                name = "系统 / 未归属" if uid is None else f"用户 {uid}"
                users.append(f"{name}\n{_summary(stats)}")
        heading = "合计\n" if user_id is None else ""
        summary = heading + _summary(totals) if totals else "暂无调用记录。"
        if user_id is not None:
            remaining, unknown, reset = self._quota(user_id, now)
            summary += f"\n今日额度剩余 {remaining:,} / {self.daily_tokens:,} Token（{reset:%m-%d %H:%M} 重置）"
            if pending := self._pending[user_id]:
                summary += f"\n进行中的请求暂占 {pending:,} Token 额度。"
            if unknown:
                summary += f"\n今日 {unknown} 次未返回总用量，每次至少扣除 {_UNKNOWN_TOKENS:,} Token 额度，不计入已知总量。"
        return "\n\n".join([f"{title}\n{summary}", *users])
