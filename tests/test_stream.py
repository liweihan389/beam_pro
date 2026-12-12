from beamic_pro.stream import AdaptiveRate
from beamic_pro.stream import RateMeter


def test_sustained_underperformance_lowers_rate_without_increasing_backlog():
    rate = AdaptiveRate(20)
    start = rate.last_check
    assert rate.observe(5, 250, start + 4) is None
    assert rate.observe(5, 250, start + 8) == 15
    assert rate.requested == 20
    rate.configure(30)
    assert rate.current == rate.requested == 30


def test_slow_localizations_remain_visible_and_expire(monkeypatch):
    meter = RateMeter(window_seconds=10)
    meter.add(1, now=0)
    meter.add(2, now=3)
    monkeypatch.setattr('beamic_pro.stream.time.monotonic', lambda: 3)
    assert meter.fps == 1 / 3
    meter.add(2, now=4)
    assert len(meter.times) == 2
    monkeypatch.setattr('beamic_pro.stream.time.monotonic', lambda: 14)
    assert meter.fps == 0

