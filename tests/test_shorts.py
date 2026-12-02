import time

from clips import shorts


class FakePage:
    def __init__(self, fail=False):
        self.urls, self.scrolls, self.fail = [], 0, fail
        self.mouse = self

    def goto(self, url, **kw):
        if self.fail:
            raise TimeoutError("no network")
        self.urls.append(url)

    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000)

    def wheel(self, x, y):
        self.scrolls += 1


def test_warm_up_browses_for_the_set_time_and_never_fails(monkeypatch):
    monkeypatch.setattr(shorts.random, "uniform", lambda a, b: 0.05)  # 50 ms total, 50 ms per view
    page, t = FakePage(), time.monotonic()
    shorts.warm_up(page, {"clipping": {"warmup_sec": [30, 240]}})
    assert time.monotonic() - t < 1 and page.urls[0] == "https://www.youtube.com/"
    shorts.warm_up(FakePage(fail=True), {"clipping": {}})  # an error only ends the warm-up
