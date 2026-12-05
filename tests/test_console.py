"""运营控制台（V4.3）：状态快照 + HTTP API + 控制指令闭环。"""
import asyncio
import json
import shutil
import threading
import time
import urllib.request

import pytest

import livebrain.streaming.lowfi as lowfi
from livebrain.console.__main__ import ConsoleRuntime
from livebrain.streaming.lowfi import SpeechClip
from livebrain.console.server import serve
from livebrain.config import Settings
from livebrain.events import danmu_event, metric_event
from livebrain.orchestrator import LiveBrain
from livebrain.platform.mock_platform import MockPlatform
from tests.helpers import FakeClock  # noqa: F401


# ---------------------------------------------------------------- 快照单元
def test_state_snapshot_after_script():
    from livebrain.scenarios import SCRIPT, build_demo_script, replay_settings_dict

    platform = MockPlatform("room-snap")
    brain = LiveBrain(platform=platform,
                      settings=Settings.from_dict(replay_settings_dict()),
                      llm_script=SCRIPT, room_id="room-snap")
    for delay, event in build_demo_script(room_id="room-snap"):
        brain.schedule(delay, event)

    async def run():
        await brain.run_until_idle()
        return brain.state_snapshot()

    state = asyncio.run(run())
    assert state["room"] == "room-snap" and state["started"]
    assert state["mode"] == "ai"
    assert state["stage"] in ("warmup", "explain", "closing", "valley")
    assert state["audit"]["verified"] and state["audit"]["count"] > 10
    assert state["stats"]["utterances"] > 5
    assert len(state["danmu_feed"]) > 5
    assert any(d["quarantined"] for d in state["danmu_feed"]), "注入隔离应在弹幕流可见"
    assert any(d["intent"] == "price_stock" for d in state["danmu_feed"])
    assert state["compliance"]["armed"]
    assert state["persona"] == "ajing"          # E2E 剧本末尾切换过人设


def test_state_snapshot_visual_source_in_human_mode():
    from livebrain.mixed.capture import MockHumanCapture

    platform = MockPlatform("room-vis", human_capture=MockHumanCapture())
    brain = LiveBrain(platform=platform, settings=Settings(clock_scale=0.0),
                      room_id="room-vis")

    async def run():
        await brain.start()
        await brain._enter_human("manual")
        await brain.pipeline.human_tick()
        return brain.state_snapshot()

    state = asyncio.run(run())
    assert state["mode"] == "human"
    assert state["visual_source"] == "human"
    assert state["visual_history"] == ["human"]


# ---------------------------------------------------------------- HTTP 集成
def _http(method: str, url: str, body=None):
    request = urllib.request.Request(url, method=method)
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, data=data, timeout=5) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


class _Harness:
    """后台线程跑 ConsoleRuntime（真实 asyncio 循环），HTTP 服务随机端口。"""

    def __init__(self):
        self.runtime = ConsoleRuntime(room_id="room-http", port=0)
        self.server = serve(self.runtime.hub, port=0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        threading.Thread(target=self._run_brain, daemon=True).start()
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def _run_brain(self):
        asyncio.set_event_loop(self.runtime.loop)
        try:
            self.runtime.loop.run_until_complete(self.runtime.run())
        except Exception:
            pass

    def stop(self):
        self.runtime.stop()
        self.server.shutdown()


def test_console_http_end_to_end():
    harness = _Harness()
    try:
        # 静态页
        with urllib.request.urlopen(harness.base + "/", timeout=5) as res:
            html = res.read().decode("utf-8")
        assert "播控大脑" in html and "运营控制台" in html

        # 状态快照
        for _ in range(20):        # 等运行时就绪
            try:
                status, state = _http("GET", harness.base + "/api/state")
                break
            except Exception:
                time.sleep(0.2)
        assert status == 200 and state["room"] == "room-http"
        assert state["mode"] == "ai" and state["compliance"]["armed"]

        # 控制闭环：接管 -> 状态变为真人模式 -> 交回
        status, resp = _http("POST", harness.base + "/api/control",
                             {"action": "takeover",
                              "params": {"reason": "console_test"}})
        assert status == 200 and resp["ok"]
        deadline = time.time() + 5
        while time.time() < deadline:
            _, state = _http("GET", harness.base + "/api/state")
            if state["mode"] == "human" and state["visual_source"] == "human":
                break
            time.sleep(0.15)
        assert state["mode"] == "human", "接管指令必须生效"

        status, _ = _http("POST", harness.base + "/api/control",
                          {"action": "rehandoff", "params": {}})
        deadline = time.time() + 5
        while time.time() < deadline:
            _, state = _http("GET", harness.base + "/api/state")
            if state["mode"] == "ai":
                break
            time.sleep(0.15)
        assert state["mode"] == "ai", "交回指令必须生效"

        # 未知动作拒绝
        try:
            _http("POST", harness.base + "/api/control",
                  {"action": "nuke_everything", "params": {}})
            raise AssertionError("未知动作应被拒绝")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # 弹幕流随运行时持续增长
        time.sleep(1.2)
        _, state = _http("GET", harness.base + "/api/state")
        assert len(state["danmu_feed"]) >= 2
    finally:
        harness.stop()


# ---------------------------------------------------------------- 页面配置（V4.5）
def test_setup_view_apply_and_persist(tmp_path):
    """零参数启动的页面配置闭环：读取（脱敏）→ 原子应用 → 持久化 → 回显。"""
    import os

    harness = _Harness()
    harness.runtime.runtime_conf_path = str(tmp_path / "runtime.json")
    conf_path = harness.runtime.runtime_conf_path
    try:
        for _ in range(20):        # 等运行时就绪
            try:
                status, view = _http("GET", harness.base + "/api/setup")
                break
            except Exception:
                time.sleep(0.2)
        assert status == 200
        fids = [f["id"] for f in view["formats"]]
        assert set(fids) == {"ecommerce", "chat", "music", "standup",
                             "crosstalk"}
        assert view["current"]["format_id"] == "ecommerce"
        assert "whitelist" in view["templates"]["music"]["music"]

        # 应用：切唱歌场景 + 授权曲库
        status, resp = _http("POST", harness.base + "/api/setup", {
            "format_id": "music",
            "data": json.dumps({"music": {"whitelist": ["测试圆舞曲"]}}),
            "rtmp": "", "llm": {"enabled": False},
        })
        assert status == 200 and resp["ok"] and "唱歌" in resp["detail"]

        deadline = time.time() + 5
        while time.time() < deadline:
            _, state = _http("GET", harness.base + "/api/state")
            if state["format"] == "music":
                break
            time.sleep(0.15)
        assert state["format"] == "music", "场景热切换必须生效"

        # 持久化 + 回显（api_key 无值时不得出现明文字段误导）
        assert os.path.exists(conf_path)
        with open(conf_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["format_id"] == "music"
        assert saved["data"]["music"]["whitelist"] == ["测试圆舞曲"]
        _, view = _http("GET", harness.base + "/api/setup")
        assert view["current"]["format_id"] == "music"
        assert view["current"]["data"]["music"]["whitelist"] == ["测试圆舞曲"]

        # 坏 JSON：拒绝且编排器不受影响
        try:
            _http("POST", harness.base + "/api/setup",
                  {"format_id": "music", "data": "{bad json"})
            raise AssertionError("坏 JSON 应被拒绝")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            body = json.loads(exc.read().decode("utf-8"))
            assert not body["ok"] and "未应用" in body["detail"]
        _, state = _http("GET", harness.base + "/api/state")
        assert state["format"] == "music" and state["started"]

        # 未知场景：拒绝
        try:
            _http("POST", harness.base + "/api/setup", {"format_id": "nope"})
            raise AssertionError("未知场景应被拒绝")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400

        # 开真实 LLM 但缺端点：拒绝（防必失败配置进入运行时）
        try:
            _http("POST", harness.base + "/api/setup",
                  {"format_id": "chat", "llm": {"enabled": True}})
            raise AssertionError("缺 Base URL 的 LLM 配置应被拒绝")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            body = json.loads(exc.read().decode("utf-8"))
            assert "Base URL" in body["detail"]
    finally:
        harness.stop()


def test_setup_llm_key_masked_and_kept(tmp_path):
    """api_key：GET 永不明文回显；留空重应用时磁盘与运行链都保持上次值。"""
    harness = _Harness()
    harness.runtime.runtime_conf_path = str(tmp_path / "runtime.json")
    try:
        for _ in range(20):
            try:
                _http("GET", harness.base + "/api/state")
                break
            except Exception:
                time.sleep(0.2)
        status, resp = _http("POST", harness.base + "/api/setup", {
            "format_id": "chat",
            "data": None,
            "llm": {"enabled": True, "base_url": "https://example/v3",
                    "model": "test-model", "api_key": "sk-secret"},
        })
        assert status == 200 and resp["ok"]

        _, view = _http("GET", harness.base + "/api/setup")
        llm = view["current"]["llm"]
        assert llm["enabled"] and llm["has_key"] is True
        assert "sk-secret" not in json.dumps(view), "密钥必须脱敏"

        # 重应用：api_key 留空 → 磁盘与活动 provider 都保持上次密钥
        status, resp = _http("POST", harness.base + "/api/setup", {
            "format_id": "chat", "data": None,
            "llm": {"enabled": True, "base_url": "https://example/v3",
                    "model": "test-model", "api_key": ""},
        })
        assert status == 200 and resp["ok"]
        with open(harness.runtime.runtime_conf_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["llm"]["api_key"] == "sk-secret", "留空=磁盘保持上次"
        active = harness.runtime.brain.llm_chain.providers[0]
        assert getattr(active, "api_key", "") == "sk-secret", \
            "留空=活动 LLM 链保持上次（否则真实调用静默 401 回落 Mock）"
    finally:
        harness.stop()


def test_setup_unchanged_data_resend_is_idempotent(tmp_path):
    """未改动的用户数据原样重发（前端语义）：只改 LLM 不清直播间内容。"""
    harness = _Harness()
    harness.runtime.runtime_conf_path = str(tmp_path / "runtime.json")
    payload_data = json.dumps({"chat": {"topics": ["自定义话题"]}})
    try:
        for _ in range(20):
            try:
                _http("GET", harness.base + "/api/state")
                break
            except Exception:
                time.sleep(0.2)
        status, _ = _http("POST", harness.base + "/api/setup",
                          {"format_id": "chat", "data": payload_data,
                           "llm": {"enabled": False}})
        assert status == 200
        # 二次应用同一份数据（幂等重发）→ 数据仍在
        status, resp = _http("POST", harness.base + "/api/setup",
                             {"format_id": "chat", "data": payload_data,
                              "llm": {"enabled": False}})
        assert status == 200 and resp["ok"]
        _, view = _http("GET", harness.base + "/api/setup")
        assert view["current"]["data"]["chat"]["topics"] == ["自定义话题"], \
            "重发相同数据不得清空直播间内容"
    finally:
        harness.stop()


def test_setup_chip_path_keeps_coexisting_blocks(tmp_path):
    """多场景块共存契约：服务端按前端提交整体替换 room_data，
    因此前端 chip 路径必须先合并其他场景块再提交（app.js applySetup
    的 Object.assign 已做，浏览器实测复验）。

    本测试钉住服务端契约：收到合并后的 payload，两块都必须原样存活。
    """
    harness = _Harness()
    harness.runtime.runtime_conf_path = str(tmp_path / "runtime.json")
    try:
        for _ in range(20):
            try:
                _http("GET", harness.base + "/api/state")
                break
            except Exception:
                time.sleep(0.2)
        # 第一步：存 standup 块（电商场景，获得"切换场景后生效"承诺）
        status, resp = _http("POST", harness.base + "/api/setup", {
            "format_id": "ecommerce",
            "data": json.dumps({"standup": {"jokes": [
                {"id": "j1", "setup": "铺垫", "punch": "包袱"}]}}),
            "llm": {"enabled": False},
        })
        assert status == 200 and "切换场景后生效" in resp["detail"]
        # 第二步：切到 music。前端 chip 合并后提交的是 music+standup 两块
        status, resp = _http("POST", harness.base + "/api/setup", {
            "format_id": "music",
            "data": json.dumps({
                "standup": {"jokes": [
                    {"id": "j1", "setup": "铺垫", "punch": "包袱"}]},
                "music": {"whitelist": ["共存验证曲"]},
            }),
            "llm": {"enabled": False},
        })
        assert status == 200 and resp["ok"]
        # 第三步：两个块都必须存活
        _, view = _http("GET", harness.base + "/api/setup")
        data = view["current"]["data"]
        assert data["music"]["whitelist"] == ["共存验证曲"]
        assert data["standup"]["jokes"][0]["punch"] == "包袱", \
            "合并提交后其他场景块必须存活"
    finally:
        harness.stop()


# ---------------------------------------------------------------- B 站开播（V4.6）
def _mk_push_runtime(tmp_path, **kw):
    return ConsoleRuntime(auto_open=False,
                          runtime_conf_path=str(tmp_path / kw.pop(
                              "conf", "runtime.json")), **kw)


def test_llm_extra_body_bigmodel_only():
    """BigModel（GLM-4.5+/5 思考模型）自动禁思考；其他端点不带非标字段。"""
    from livebrain.console.__main__ import _llm_extra_body
    assert _llm_extra_body("https://open.bigmodel.cn/api/paas/v4") ==         {"thinking": {"type": "disabled"}}
    assert _llm_extra_body("https://ark.cn-beijing.volces.com/api/v3") == {}
    assert _llm_extra_body("") == {}


def test_push_compose_and_masking(tmp_path):
    """server+key 拼接完整地址；密钥在任何对外视图里只露尾 4 位。"""
    runtime = _mk_push_runtime(tmp_path)
    assert runtime._compose_target("rtmp://a.com/live/", "/key-9f2c")         == "rtmp://a.com/live/key-9f2c"
    assert runtime._compose_target("rtmp://a.com/live", "") is None

    runtime2 = _mk_push_runtime(tmp_path, conf="r2.json", push_conf={
        "server": "rtmp://d1.bilivideo.com/live",
        "key": "stream-s3cret-77ab99c1"})
    assert runtime2.rtmp == "rtmp://d1.bilivideo.com/live/stream-s3cret-77ab99c1"
    masked = runtime2._masked_target()
    assert "s3cret-77ab99c1" not in masked and masked.endswith("99c1")
    state = runtime2._extra_state()["push"]
    assert state["on"] is True
    assert "s3cret-77ab99c1" not in state["target"]
    assert "s3cret-77ab99c1" not in json.dumps(runtime2._setup_view())


def test_apply_push_validations(tmp_path):
    runtime = _mk_push_runtime(tmp_path)

    def apply(cfg):
        return runtime.loop.run_until_complete(runtime._apply_setup(cfg))

    ok, detail = apply({"push": {"server": "http://a.com/live", "key": "k"}})
    assert not ok and "rtmp://" in detail, "页面只收 RTMP 协议"
    ok, detail = apply({"push": {"server": "", "key": "k"}})
    assert not ok and "服务器地址" in detail, "光有密钥拼不出地址"
    if shutil.which("ffmpeg") is None:
        ok, detail = apply({"push": {"server": "rtmp://a.com/live", "key": "k"}})
        assert not ok and "ffmpeg" in detail


def test_apply_push_public_gate_requires_overlay(tmp_path, monkeypatch):
    """公网推流的合规门禁：缺中文字体或缺 drawtext 都必须拒绝开播。"""
    import livebrain.streaming.lowfi as lowfi
    monkeypatch.setattr(shutil, "which", lambda _: "/fake/ffmpeg")
    runtime = _mk_push_runtime(tmp_path)
    for probe_ret, want in ((("/f.ttf", False), "drawtext"),
                            ((None, True), "字体")):
        monkeypatch.setattr(lowfi, "probe_overlay_support",
                            lambda bin="ffmpeg", _r=probe_ret: _r)
        ok, detail = runtime.loop.run_until_complete(runtime._apply_setup(
            {"push": {"server": "rtmp://a.com/live", "key": "k"}}))
        assert not ok and want in detail, detail


def test_apply_push_success_masked_persist_and_keep(tmp_path, monkeypatch):
    """成功路径：假推流器代打真进程——校验落盘/回显脱敏/留空保持/关闭。"""
    import livebrain.streaming.lowfi as lowfi
    monkeypatch.setattr(shutil, "which", lambda _: "/fake/ffmpeg")
    monkeypatch.setattr(lowfi, "probe_overlay_support",
                        lambda bin="ffmpeg": ("/f.ttf", True))

    class FakeStreamer:
        def __init__(self, target):
            self.target = target
            self.last_error = ""
            self.stopped = 0

        def healthy(self):
            return True

        def say(self, sentence, mp3=b""):
            return lowfi.SpeechClip(sentence, mp3)

        def stop(self):
            self.stopped += 1

    monkeypatch.setattr(lowfi, "LowFiStreamer", FakeStreamer)
    runtime = _mk_push_runtime(tmp_path)
    key = "s3cret-77ab99c1"

    ok, detail = runtime.loop.run_until_complete(runtime._apply_setup(
        {"push": {"server": "rtmp://a.com/live", "key": key,
                  "demo_feed": False}}))
    assert ok and "真推流已启动" in detail and key not in detail
    assert runtime.rtmp == "rtmp://a.com/live/" + key
    assert runtime.streamer.target == runtime.rtmp
    assert runtime.demo_feed is False

    with open(runtime.runtime_conf_path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["push"]["key"] == key          # 本机 gitignored 文件允许存明文
    view = runtime._setup_view()["current"]["push"]
    assert view["has_key"] and view["key_tail"] == "99c1"
    assert key not in json.dumps(view)

    # 留空 = 沿用上次保存的密钥
    ok, detail = runtime.loop.run_until_complete(runtime._apply_setup(
        {"push": {"server": "rtmp://a.com/live", "key": "",
                  "demo_feed": True}}))
    assert ok and runtime.rtmp == "rtmp://a.com/live/" + key

    # 清空服务器 = 关推流；密钥留在本机档里便于快速复播
    ok, _ = runtime.loop.run_until_complete(runtime._apply_setup(
        {"push": {"server": "", "key": ""}}))
    assert ok and runtime.rtmp is None and runtime.streamer is None
    with open(runtime.runtime_conf_path, encoding="utf-8") as fh:
        saved2 = json.load(fh)
    assert saved2["push"]["server"] == "" and saved2["push"]["key"] == key


# ---------------------------------------------------------------- 弹幕接入（V4.7）
class _FakeDanmuSource:
    """按 BilibiliDanmaku 构造签名收参，让真工厂的 cookie 管线也被测到。"""

    def __init__(self, room_id, on_event=None, on_status=None, cookie=""):
        self.room_id = room_id
        self.cookie = cookie
        self.status = "connecting"
        self.reconnects = 0
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        self.status = "live"

    def stop(self):
        self.stopped = True
        self.status = "off"


def test_apply_danmu_source_lifecycle(tmp_path, monkeypatch):
    import livebrain.platform.bilibili as bili_mod
    runtime = _mk_push_runtime(tmp_path)
    created = []
    real_init = _FakeDanmuSource.__init__

    def spy_init(self, room_id, on_event=None, on_status=None, cookie=""):
        created.append(room_id)
        real_init(self, room_id, on_event, on_status, cookie)

    monkeypatch.setattr(bili_mod, "BilibiliDanmaku",
                        type("SpySource", (_FakeDanmuSource,),
                             {"__init__": spy_init}))
    ok, detail = runtime.loop.run_until_complete(runtime._apply_setup(
        {"danmu": {"room_id": "abc", "cookie": ""}}))
    assert not ok and "房间号" in detail, "非数字房间号必须拒绝"

    ok, detail = runtime.loop.run_until_complete(runtime._apply_setup(
        {"danmu": {"room_id": "6", "cookie": "SESSDATA=sec"}}))
    assert ok and "弹幕接入房间 6" in detail
    assert created == ["6"] and runtime.danmu_source.started
    assert runtime.danmu_source.cookie == "SESSDATA=sec"
    with open(runtime.runtime_conf_path, encoding="utf-8") as fh:
        saved = json.load(fh)
    assert saved["danmu"] == {"room_id": "6", "cookie": "SESSDATA=sec"}
    view = runtime._setup_view()["current"]["danmu"]
    assert view["room_id"] == "6" and view["has_cookie"] is True
    assert "SESSDATA=sec" not in json.dumps(view), "cookie 不得回显"

    # 留空 = 沿用上次保存的 cookie；房间号不变时也不重建源以外的状态
    first = runtime.danmu_source
    ok, _ = runtime.loop.run_until_complete(runtime._apply_setup(
        {"danmu": {"room_id": "6", "cookie": ""}}))
    assert ok and runtime.danmu_source.cookie == "SESSDATA=sec"
    assert runtime.danmu_source is not first and first.stopped, "热应用重建源"

    # 清空房间号 = 停源；cookie 留档便于快速恢复
    ok, _ = runtime.loop.run_until_complete(runtime._apply_setup(
        {"danmu": {"room_id": "", "cookie": ""}}))
    assert ok and runtime.danmu_room == "" and runtime.danmu_source is None
    with open(runtime.runtime_conf_path, encoding="utf-8") as fh:
        saved2 = json.load(fh)
    assert saved2["danmu"]["room_id"] == ""         and saved2["danmu"]["cookie"] == "SESSDATA=sec"
    state = runtime._extra_state()["danmu"]
    assert state == {"on": False, "room": "", "status": "off", "reconnects": 0}


def test_drain_danmu_publishes_real_events(tmp_path):
    runtime = _mk_push_runtime(tmp_path)
    published = []
    runtime.brain.bus.publish = published.append
    fake = _FakeDanmuSource("6")
    fake.status = "live"                     # 在线：指标与事件才放行
    runtime.danmu_source = fake
    runtime.danmu_room = "6"
    runtime._danmu_q.put(("danmu", {"user_id": "42", "user_name": "观众甲",
                                    "text": "好用吗"}))
    runtime._danmu_q.put(("gift", {"user_id": "9", "user_name": "老板",
                                   "gift": "火箭", "count": 2}))
    runtime._danmu_q.put(("online", {"count": 66}))
    runtime._danmu_q.put(("stop_live", {}))
    runtime.loop.run_until_complete(runtime._drain_danmu())
    kinds = [e.kind for e in published]
    assert kinds.count("danmu") == 1 and kinds.count("gift") == 1
    # 真实在线数经指标心跳上总线（场控状态机的输入，暖场计时靠它推进）
    runtime.demo_feed = False                 # 心跳只在非演示模式发
    runtime._last_heartbeat = 0.0
    runtime._metric_heartbeat()
    kinds = [e.kind for e in published]
    assert "metric" in kinds
    metric = [e for e in published if e.kind == "metric"][0]
    assert metric.payload["online"] == 66
    assert metric.payload["stock_ratio"] == pytest.approx(
        runtime._stock_ratio), "真实模式不伪造库存衰减"
    assert any(a.startswith("BILI_STOP_LIVE:") for a in runtime.brain.alerts)
    danmu = [e for e in published if e.kind == "danmu"][0]
    assert danmu.payload["text"] == "好用吗"
    gift = [e for e in published if e.kind == "gift"][0]
    assert gift.payload["gift"] == "火箭" and gift.payload["count"] == 2


def test_feed_skips_simulation_when_danmu_live(tmp_path):
    """真实弹幕在线：即使模拟开关开着，也不再伪造弹幕/礼物/在线。"""
    runtime = _mk_push_runtime(tmp_path)
    published = []
    runtime.brain.bus.publish = published.append
    runtime.demo_feed = True
    runtime._last_danmu = runtime._last_gift = runtime._last_metric = 0.0
    fake = _FakeDanmuSource("6")
    runtime.danmu_source = fake
    fake.status = "dead"                        # 先断线：模拟照常
    runtime.loop.run_until_complete(runtime._feed())
    assert published, "弹幕源断线时演示数据应兜底"
    published.clear()
    fake.status = "live"                        # 在线：模拟让位
    runtime._last_danmu = runtime._last_gift = runtime._last_metric = 0.0
    runtime.loop.run_until_complete(runtime._feed())
    assert published == []


# ------------------------------------------------- 挂起防护（2026-12-05 实测修复）
class _HangTTS:
    """stream() 永不返回的假 edge-tts：复现网络挂起。"""

    def __init__(self, text, voice):
        pass

    async def stream(self):
        await asyncio.sleep(30)
        yield {"type": "audio", "data": b"x"}


def test_pump_tts_hang_is_bounded(tmp_path, monkeypatch):
    """edge-tts 挂起不得拖死事件循环：超时后静音兜底、句子照常入队。"""
    import types
    import sys as _sys
    import livebrain.console.__main__ as cm
    monkeypatch.setattr(cm, "_TTS_TIMEOUT_S", 0.2)
    monkeypatch.setitem(_sys.modules, "edge_tts",
                        types.SimpleNamespace(Communicate=_HangTTS))
    runtime = _mk_push_runtime(tmp_path)

    class FakeStreamer:
        def say(self, sentence, mp3=b""):
            return SpeechClip(sentence, mp3)

    runtime.streamer = FakeStreamer()
    runtime._speech_q.append(("u1", "网络挂起时的话术"))
    t0 = time.monotonic()
    runtime.loop.run_until_complete(runtime._pump_stream())
    elapsed = time.monotonic() - t0
    assert elapsed < 5, "挂起的 TTS 必须被超时截断（实测 %.1fs）" % elapsed
    clip = runtime._clips[("u1", "网络挂起时的话术")]
    assert clip.mp3 == b"", "超时后走静音兜底"


def test_playback_wait_deadline_without_clip(tmp_path, monkeypatch):
    """句子永远等不到 clip（如 TTS 全挂）时，节奏闸到期必须放行。"""
    import livebrain.console.__main__ as cm
    monkeypatch.setattr(cm, "_PLAYBACK_DEADLINE_S", 0.3)
    runtime = _mk_push_runtime(tmp_path)
    runtime.streamer = object()                 # 非 None 即进入等待路径
    t0 = time.monotonic()
    runtime.loop.run_until_complete(runtime._playback_wait("u1", "句子"))
    elapsed = time.monotonic() - t0
    assert 0.2 <= elapsed < 5, "死线必须生效且不无限等（实测 %.1fs）" % elapsed


def test_push_state_error_masks_secrets(tmp_path):
    """ffmpeg stderr 常带完整推流 URL：上屏前必须抹掉串流密钥。"""
    runtime = _mk_push_runtime(tmp_path)
    runtime.rtmp_key = "s3cret-9f2c"

    class DeadStreamer:
        last_error = "推流失败 rtmp://h/live?s3cret-9f2c 连接被拒"

        def healthy(self):
            return False

    runtime.streamer = DeadStreamer()
    push = runtime._extra_state()["push"]
    assert push["status"] == "dead"
    assert "s3cret-9f2c" not in push["error"]
    assert "***" in push["error"] and "连接被拒" in push["error"]
    assert "s3cret-9f2c" not in push["target"]


def test_saved_danmu_conf_attrs(tmp_path):
    runtime = _mk_push_runtime(tmp_path, danmu_conf={"room_id": "6",
                                                     "cookie": "SESSDATA=x"})
    assert runtime.danmu_room == "6"
    assert runtime._saved_danmu_cookie == "SESSDATA=x"
    state = runtime._extra_state()["danmu"]
    assert state["on"] is True and state["room"] == "6"         and state["status"] == "off", "run() 启动前源未起，状态 off"


def test_saved_push_conf_autoloads(tmp_path):
    """runtime.json 的 push 段：零参数重启后恢复为已配置推流态。"""
    conf = tmp_path / "runtime.json"
    conf.write_text(json.dumps({
        "format_id": "chat", "data": None,
        "push": {"server": "rtmp://d1.bilivideo.com/live",
                 "key": "kk-42ff", "demo_feed": False}}), encoding="utf-8")
    runtime = _mk_push_runtime(tmp_path, push_conf=json.loads(
        conf.read_text(encoding="utf-8"))["push"])
    assert runtime.rtmp == "rtmp://d1.bilivideo.com/live/kk-42ff"
    assert runtime.demo_feed is False
    assert runtime._extra_state()["push"]["target"].endswith("2ff")


def test_playback_wait_paces_real_stream(tmp_path):
    """节奏闸：无推流秒过（演示速度）；有推流时等这句在直播里播完。"""
    runtime = _mk_push_runtime(tmp_path)

    async def demo_speed():
        t0 = time.monotonic()
        await runtime._playback_wait("u1", "s1")
        assert time.monotonic() - t0 < 0.5

    runtime.loop.run_until_complete(demo_speed())

    clip = SpeechClip("真实的一句话")

    class FakeStreamer:
        def say(self, sentence, mp3=b""):
            return clip

    runtime.streamer = FakeStreamer()
    runtime._clips[("u2", "真实的一句话")] = clip

    async def paced():
        task = asyncio.ensure_future(
            runtime._playback_wait("u2", "真实的一句话"))
        await asyncio.sleep(0.25)
        assert not task.done(), "句子没播完不得放行下一句"
        clip.done.set()
        await asyncio.wait_for(task, timeout=2)

    runtime.loop.run_until_complete(paced())
    assert ("u2", "真实的一句话") not in runtime._clips


def test_pump_clears_queue_without_streamer(tmp_path):
    runtime = _mk_push_runtime(tmp_path)
    runtime._speech_q.append(("u1", "句子"))
    runtime.loop.run_until_complete(runtime._pump_stream())
    assert runtime._speech_q == [], "无推流时话术队列不积压"


def test_demo_feed_off_publishes_nothing(tmp_path):
    """关闭模拟后不再伪造弹幕/礼物/指标——真实直播只播真实数据。"""
    runtime = _mk_push_runtime(tmp_path)
    published = []
    runtime.brain.bus.publish = published.append
    runtime.demo_feed = False
    runtime.loop.run_until_complete(runtime._feed())
    assert published == []
    runtime.demo_feed = True
    runtime._last_danmu = runtime._last_gift = runtime._last_metric = 0.0
    runtime.loop.run_until_complete(runtime._feed())
    assert published, "演示模式应照常生成事件"


def test_saved_api_key_survives_disabled_restart(tmp_path):
    """禁用 LLM 的存量密钥：重启后 _saved_llm_key 仍从磁盘读回。"""
    conf = tmp_path / "runtime.json"
    conf.write_text(json.dumps({
        "format_id": "chat", "data": None, "rtmp": "",
        "llm": {"enabled": False, "base_url": "", "model": "",
                "api_key": "sk-keep-me"}}), encoding="utf-8")
    runtime = ConsoleRuntime(auto_open=False,
                             runtime_conf_path=str(conf))
    assert runtime._saved_llm_key == "sk-keep-me", \
        "密钥基准应与 enabled 无关地从磁盘读回"


def test_autoload_bad_data_degrades_not_crashes(tmp_path):
    """自动恢复的数据结构非法：丢弃内容继续启动（CLI --data 仍快速失败）。"""
    runtime = ConsoleRuntime(
        auto_open=False,
        data_dict={"products": [{"sku": "S1", "name": "坏价格",
                                 "price": -1}]},
        runtime_conf_path=str(tmp_path / "runtime.json"))
    assert runtime.room_data is None, "非法数据应被忽略"
    assert runtime.brain.format is not None         # 构造完好可继续启动


def test_setup_rejects_non_dict_payload(tmp_path):
    """/api/setup 收到数组/字符串主体：400 而非内部异常文案。"""
    harness = _Harness()
    try:
        for _ in range(20):
            try:
                _http("GET", harness.base + "/api/state")
                break
            except Exception:
                time.sleep(0.2)
        for body in ([1, 2], "hello"):
            try:
                _http("POST", harness.base + "/api/setup", body)
                raise AssertionError("非对象主体应被拒绝：%r" % body)
            except urllib.error.HTTPError as exc:
                assert exc.code == 400
                assert "attribute" not in exc.read().decode("utf-8"), \
                    "内部异常不得泄进错误文案"
    finally:
        harness.stop()


import sys  # noqa: E402


def test_windows_same_port_double_bind_fails(tmp_path):
    """Windows 双实例绑同端口必须报错（防 token 文件互相覆盖脑裂）。"""
    import pytest
    if sys.platform != "win32":
        pytest.skip("SO_EXCLUSIVEADDRUSE 仅 Windows")
    from livebrain.console.server import serve
    first = serve(None, port=0)
    threading.Thread(target=first.serve_forever, daemon=True).start()
    try:
        with pytest.raises(OSError):
            serve(None, port=first.server_address[1])
    finally:
        first.shutdown()
