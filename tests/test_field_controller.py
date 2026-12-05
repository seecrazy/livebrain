"""场控阶段状态机（DESIGN §6.8）：滞回切换。"""
from livebrain.config import Settings
from livebrain.decision.field_controller import (CLOSING, EXPLAIN, VALLEY,
                                                 WARMUP, FieldController)


def _controller():
    return FieldController(Settings(hysteresis_ticks=2, warmup_online=50,
                                    low_stock_ratio=0.2, valley_drop_ratio=0.3))


def test_warmup_to_explain_needs_two_ticks():
    fc = _controller()
    assert fc.update(online=60, stock_ratio=0.9) is None   # 第 1 个周期
    change = fc.update(online=60, stock_ratio=0.9)          # 第 2 个周期触发
    assert change == (WARMUP, EXPLAIN, "online>=warmup_threshold")


def test_explain_to_closing_on_low_stock():
    fc = _controller()
    fc.update(60, 0.9); fc.update(60, 0.9)
    assert fc.update(60, 0.15) is None
    change = fc.update(60, 0.15)
    assert change[1] == CLOSING and "stock" in change[2]


def test_closing_back_to_explain_on_recover():
    fc = _controller()
    fc.update(60, 0.9); fc.update(60, 0.9)
    fc.update(60, 0.15); fc.update(60, 0.15)
    assert fc.update(60, 0.6) is None
    assert fc.update(60, 0.6)[1] == EXPLAIN


def test_valley_on_online_drop():
    fc = _controller()
    fc.update(100, 0.9); fc.update(100, 0.9)     # peak=100 -> EXPLAIN
    assert fc.update(60, 0.9) is None            # 下降 40% > 30%，第 1 周期
    assert fc.update(60, 0.9)[1] == VALLEY


def test_valley_recovery_resets_peak():
    fc = _controller()
    fc.update(100, 0.9); fc.update(100, 0.9)
    fc.update(60, 0.9); fc.update(60, 0.9)       # -> VALLEY, peak=100
    assert fc.update(75, 0.9) is None
    assert fc.update(75, 0.9)[1] == EXPLAIN      # 75 > 70%*100
    assert fc.peak_online == 75                  # 峰值基准重置


def test_strategy_per_stage():
    fc = _controller()
    assert fc.strategy().interact_reply_ratio == 1.0     # warmup
    fc.update(60, 0.9); fc.update(60, 0.9)
    assert fc.strategy().name == EXPLAIN
    assert fc.strategy().interact_reply_ratio == 0.2


def test_flicker_does_not_switch():
    """指标抖动一个周期不切阶段（滞回）。"""
    fc = _controller()
    fc.update(60, 0.9)              # want=EXPLAIN tick1
    fc.update(10, 0.9)              # 回到不足 -> 重置
    assert fc.stage == WARMUP
    fc.update(60, 0.9)              # 重新 tick1
    assert fc.update(60, 0.9)[1] == EXPLAIN


def test_warmup_timeout_enters_explain_without_audience():
    """真实开播冷启动 0 观众：暖场够久自动进正题（节奏不停摆）。"""
    settings = Settings(warmup_online=50, warmup_timeout_s=180.0,
                        hysteresis_ticks=2)
    fc = FieldController(settings)
    assert fc.update(0, 1.0, now_s=100.0) is None   # 记暖场起点
    assert fc.update(0, 1.0, now_s=280.0) is None   # 超时后滞回第 1 拍
    change = fc.update(0, 1.0, now_s=281.0)         # 第 2 拍：切换
    assert change and change[1] == "explain" and "timeout" in change[2]


def test_warmup_timeout_needs_wallclock():
    """不传 now_s（旧调用方式）：不启用时间兜底，人数门槛照旧。"""
    settings = Settings(warmup_online=50, warmup_timeout_s=0.001,
                        hysteresis_ticks=2)
    fc = FieldController(settings)
    for _ in range(5):
        assert fc.update(0, 1.0) is None
    assert fc.stage == WARMUP
