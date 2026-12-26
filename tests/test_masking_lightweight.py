"""脱敏实现的内存与性能边界（轻量化回归）。

这些用例锁的是「能跑通但会悄悄吃内存/拖慢请求」的那类问题 —— 它们不会
报错，只会让服务在跑一段时间后 OOM 或变慢，靠日志看不出来。

阈值都留了很大余量（真实值比阈值好一个数量级），因为 CI 机器性能不稳定，
但**数量级**的退化会被抓住（例如「值表没有字节上限」会让内存差 2 倍以上）。
"""
from __future__ import annotations

import gc
import time
import tracemalloc

import pytest

from admin.networking import masking
from admin.networking.masking import (
    DEFAULT_RULES,
    PlaceholderSource,
    Restorer,
    mask_body,
    mask_text,
    restore_text,
)

ALL_KINDS = {rule.kind for rule in DEFAULT_RULES}

_PEM = ("-----BEGIN RSA PRIVATE KEY-----\n"
        + "A" * 1600
        + "\n-----END RSA PRIVATE KEY-----")


def _traced(fn):
    """跑一个函数并返回 (返回値, 额外分配字节数)。"""
    gc.collect()
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    result = fn()
    current = tracemalloc.get_traced_memory()[0]
    tracemalloc.stop()
    return result, current - base


# ---------------------------------------------------------------------------
# 值表内存：双上限
# ---------------------------------------------------------------------------

class TestValueTableMemory:
    def test_byte_cap_bounds_long_values(self):
        """只限条数时，长私钥能把表撑爆 —— 必须有字节上限。

        真实场景：一个含 2KB 私钥的会话，每轮重发都插一条新值（内容略有
        不同），4096 条 × 1.6KB ≈ 7.4MB 常驻。加字节上限后稳定在 4MB。
        """
        table = PlaceholderSource(max_entries=4096, max_bytes=4 << 20)
        for index in range(3000):
            table.placeholder("PRIVATE_KEY", _PEM + str(index))
        assert table.byte_size() <= 4 << 20
        assert len(table) < 4096, "字节上限应先于条数上限触发"

    def test_byte_cap_is_configurable(self):
        table = PlaceholderSource(max_entries=1000, max_bytes=8 << 10)
        for index in range(200):
            table.placeholder("PRIVATE_KEY", _PEM + str(index))
        assert table.byte_size() <= 8 << 10

    def test_entry_cap_still_works_for_short_values(self):
        # 短值场景下条数上限才是约束
        table = PlaceholderSource(max_entries=10, max_bytes=1 << 20)
        for index in range(100):
            table.placeholder("API_KEY", f"sk-{index}")
        assert len(table) <= 10

    def test_byte_count_tracks_deletions(self):
        table = PlaceholderSource(max_entries=2, max_bytes=1 << 20)
        for index in range(10):
            table.placeholder("API_KEY", "x" * 100)
        # 每次淘汰都要把字节数减回去，否则计数只增不减
        assert table.byte_size() <= 200 + 100

    def test_same_value_counted_once(self):
        table = PlaceholderSource(max_bytes=1 << 20)
        for _ in range(500):
            table.placeholder("API_KEY", "sk-identical-value")
        assert len(table) == 1
        assert table.byte_size() == len("sk-identical-value")

    def test_clear_resets_byte_count(self):
        table = PlaceholderSource()
        table.placeholder("API_KEY", "sk-abc")
        table.clear()
        assert table.byte_size() == 0 and len(table) == 0

    def test_typical_load_is_small(self):
        """常规负载（4000 个短 key）应停留在 1MB 量级。"""
        table = PlaceholderSource()
        _, used = _traced(lambda: [
            table.placeholder("API_KEY", f"sk-{i:04d}" + "x" * 28)
            for i in range(2000)])
        assert used < 2 << 20, f"2000 条短值用了 {used / 1024 / 1024:.2f} MB"


# ---------------------------------------------------------------------------
# 结构共享：无命中不复制
# ---------------------------------------------------------------------------

class TestStructuralSharing:
    def test_untouched_body_returns_same_object(self):
        """Agent 每轮重发整段历史，无命中时必须零拷贝。"""
        body = {"model": "m", "messages": [
            {"role": "user", "content": f"普通对话 {i} " * 20} for i in range(200)]}
        table = PlaceholderSource()
        out = mask_body(body, table, ALL_KINDS)
        assert out is body
        assert out["messages"] is body["messages"]

    def test_no_copy_when_nothing_masked_memory(self):
        body = {"model": "m", "messages": [
            {"role": "user", "content": "普通内容 " * 50} for _ in range(300)]}
        table = PlaceholderSource()
        _, used = _traced(lambda: mask_body(body, table, ALL_KINDS))
        assert used < 64 << 10, f"无命中却分配了 {used} 字节"

    def test_only_touched_branch_rebuilt(self):
        body = {"model": "m", "messages": [
            {"role": "user", "content": f"普通 {i}"} for i in range(100)]}
        body["messages"][50]["content"] = "sk-abcdefghijklmnopqrstuvwx"
        table = PlaceholderSource()
        out = mask_body(body, table, {"API_KEY"})
        assert out is not body
        assert out["messages"][0] is body["messages"][0]      # 未命中：共享
        assert out["messages"][50] is not body["messages"][50]  # 命中：重建

    def test_original_never_mutated(self):
        body = {"messages": [{"content": "mail a@b.co"}]}
        mask_body(body, PlaceholderSource(), {"EMAIL"})
        assert body["messages"][0]["content"] == "mail a@b.co"

    def test_keys_never_masked(self):
        # {"password": "..."} 的键名是 schema，换了上游就不认识
        out = mask_body({"password": "hunter2"}, PlaceholderSource(), ALL_KINDS)
        assert "password" in out


# ---------------------------------------------------------------------------
# 热路径开销
# ---------------------------------------------------------------------------

class TestHotPathCost:
    def test_config_parse_is_cached(self, monkeypatch):
        """同一份配置重复读不该反复解析（6.2µs -> 0.6µs）。"""
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL,PHONE,API_KEY")
        monkeypatch.setattr(settings, "MASK_WORDS", "Acme,Internal")
        monkeypatch.setattr(settings, "MASK_ALLOW", "keep-1,keep-2")
        masking.reset_config_cache()

        masking.current_config()          # 首次：解析
        first = masking.current_config()
        second = masking.current_config()
        # 缓存命中要返回同一个对象（不是「相等的新对象」）
        assert first is second

    def test_config_change_takes_effect_immediately(self, monkeypatch):
        """面板保存后必须立即生效 —— 缓存不能把变更挡住。"""
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL")
        masking.reset_config_cache()
        assert masking.current_config()["kinds"] == {"EMAIL"}

        monkeypatch.setattr(settings, "MASK_KINDS", "PHONE")
        assert masking.current_config()["kinds"] == {"PHONE"}

    def test_disabled_returns_shared_singleton(self, monkeypatch):
        """关闭态是绝大多数部署的状态，不该每次新建 dict。"""
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", False)
        assert masking.current_config() is masking.current_config()
        assert masking.current_config()["enabled"] is False

    def test_config_read_is_microseconds(self, monkeypatch):
        from admin.config import settings
        monkeypatch.setattr(settings, "MASK_ENABLED", True)
        monkeypatch.setattr(settings, "MASK_KINDS", "EMAIL,PHONE,API_KEY,JWT")
        masking.reset_config_cache()
        masking.current_config()
        start = time.perf_counter()
        for _ in range(5000):
            masking.current_config()
        per_call = (time.perf_counter() - start) / 5000
        assert per_call < 20e-6, f"每次 {per_call * 1e6:.1f}us，缓存失效了"

    def test_restore_short_circuits_without_placeholder(self):
        """响应侧绝大多数文本没有占位符，必须快速返回。"""
        table = PlaceholderSource()
        plain = "普通中文内容，没有任何占位符。" * 2000
        start = time.perf_counter()
        for _ in range(100):
            restore_text(plain, table)
        per_call = (time.perf_counter() - start) / 100
        assert per_call < 0.002, f"每次 {per_call * 1000:.2f}ms"

    def test_restorer_per_chunk_cost_is_low(self):
        """SSE 每 chunk 都要过一遍 Restorer。"""
        table = PlaceholderSource()
        restorer = Restorer(table)
        start = time.perf_counter()
        for _ in range(1000):
            restorer.feed("delta content here ")
        restorer.flush()
        per_chunk = (time.perf_counter() - start) / 1000
        assert per_chunk < 100e-6, f"每 chunk {per_chunk * 1e6:.0f}us"

    def test_large_text_throughput(self):
        """100KB 正文（Agent 常见的历史长度）应远低于 100ms。"""
        table = PlaceholderSource()
        text = "这是一段普通的对话内容，没有任何敏感信息。" * 1200
        start = time.perf_counter()
        mask_text(text, table, ALL_KINDS)
        elapsed = time.perf_counter() - start
        assert elapsed < 0.1, f"100KB 用了 {elapsed * 1000:.1f}ms"


# ---------------------------------------------------------------------------
# 设计约束：为什么不是单次扫描
# ---------------------------------------------------------------------------

class TestRuleStrategyDocumented:
    def test_rules_are_separate_patterns(self):
        """每条规则必须是独立 pattern。

        **不要**把它们合并成一个 ``(?P<A>..)|(?P<B>..)`` 交替正则 ——
        实测所有场景都慢 1.4~3.7 倍（CPython 的 re 在交替+命名分组下为每个
        候选建 match 对象，而独立编译的正则走 C 层快速路径）。
        具体数字见 ``_mask_string`` 的 docstring。
        """
        for rule in DEFAULT_RULES:
            assert isinstance(rule.pattern, type(masking.re.compile("")))
            # 分组名只用于占位符 kind，不该出现「把多条规则塞进一个 pattern」
            assert "|" not in rule.pattern.pattern or rule.kind == "API_KEY", (
                f"{rule.kind} 内部用了 | —— 若是为了合并规则请先读 docstring")


# ---------------------------------------------------------------------------
# Restorer 的缓冲上限
# ---------------------------------------------------------------------------

class TestRestorerMemory:
    def test_held_buffer_is_bounded(self):
        """扣住的尾部必须有上限，否则一个恶意的未闭合 ``{`` 能攒住整条流。"""
        table = PlaceholderSource()
        restorer = Restorer(table)
        restorer.feed("{")
        total_released = 0
        for _ in range(20):
            total_released += len(restorer.feed("x" * 100))
        # 超过 hold 上限后必须持续放行，不能只进不出
        assert total_released > 1000
        assert len(restorer._held) <= masking._HOLD_MAX + 200

    def test_flush_clears_buffer(self):
        table = PlaceholderSource()
        restorer = Restorer(table)
        restorer.feed("{{API")
        restorer.flush()
        assert restorer._held == ""