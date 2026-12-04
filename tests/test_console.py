"""运营控制台（V4.3）：状态快照 + HTTP API + 控制指令闭环。"""
import asyncio
import json
import threading
import time
import urllib.request

from livebrain.console.__main__ import ConsoleRuntime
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
    """api_key：GET 永不明文回显；留空重应用时保持上次值。"""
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

        # 重应用：api_key 留空 → 保持上次密钥
        status, resp = _http("POST", harness.base + "/api/setup", {
            "format_id": "chat", "data": None,
            "llm": {"enabled": True, "base_url": "https://example/v3",
                    "model": "test-model", "api_key": ""},
        })
        assert status == 200 and resp["ok"]
        with open(harness.runtime.runtime_conf_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        assert saved["llm"]["api_key"] == "sk-secret", "留空=保持上次"
    finally:
        harness.stop()
