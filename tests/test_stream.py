from beamic_pro.stream import AdaptiveRate
from beamic_pro.stream import RateMeter
from beamic_pro.stream import Latest


def test_mailbox_coalesces_wakeups_and_retains_latest_during_processing():
    notifications = []
    mailbox = Latest(lambda: notifications.append(True))
    for identity in range(100):
        mailbox.put(identity)
    assert len(notifications) == 1
    mailbox.acknowledge_notification()
    assert mailbox.take() == 99
    for identity in range(100, 200):
        mailbox.put(identity)
    assert len(notifications) == 2
    mailbox.clear()
    mailbox.acknowledge_notification()
    mailbox.set_notify(None)
    mailbox.put(200)
    assert mailbox.take() == 200 and len(notifications) == 2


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

