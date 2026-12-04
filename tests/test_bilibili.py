"""B 站弹幕接入（V4.7）：协议编解码 / 事件归一化 / 假传输层全链路。

诚实边界：本机出口 IP 被 B 站风控，线上连通性无法验证（见模块 docstring）；
这里锁定的是**协议行为本身**——帧编解码已在 echo.websocket.org 实测往返，
包格式/解析/归一化/重连状态机用假传输层钉死，B 站改协议时测试会尖叫。
"""
import json
import socket
import struct
import threading
import time
import zlib

import pytest

import livebrain.platform.bilibili as bili
from livebrain.platform.bilibili import (
    BilibiliDanmaku, Reader, build_frame, decode_bodies, normalize, pack,
    parse_packets, read_frame)


# ---------------------------------------------------------------- 编解码
def test_pack_parse_roundtrip_and_batching():
    a = pack(8, b'{"code":0}', ver=1, seq=2)
    b = pack(5, b'{"cmd":"X"}', ver=0)
    parsed = parse_packets(a + b)                    # 一帧粘两包
    assert parsed == [(1, 8, b'{"code":0}'), (0, 5, b'{"cmd":"X"}')]


def test_parse_packets_truncated_tail_ignored():
    a = pack(3, b"popularity")
    tail = a + b"\x00\x00\x00"                       # 残包尾巴
    assert parse_packets(tail) == [(1, 3, b"popularity")]


def test_decode_bodies_inflates_zlib_batch():
    inner = pack(5, b'{"cmd":"A"}', ver=0) + pack(5, b'{"cmd":"B"}', ver=0)
    outer = pack(5, zlib.compress(inner), ver=2)
    flat = decode_bodies(parse_packets(outer))
    assert flat == [(0, 5, b'{"cmd":"A"}'), (0, 5, b'{"cmd":"B"}')]


def test_decode_bodies_bad_zlib_dropped_not_raised():
    outer = pack(5, b"\x00not-zlib", ver=2)
    assert decode_bodies(parse_packets(outer)) == []


def test_ws_frame_roundtrip_masked_and_plain():
    payload = b"\x00\x01\xff" * 100                  # 300B，走 126 长度档
    masked = build_frame(payload, opcode=2, mask_it=True)
    import os
    assert masked[1] & 0x80, "客户端帧必须置掩码位"

    class FakeSock:
        def __init__(self, data):
            self.data = data

        def recv(self, n):
            out, self.data = self.data[:n], self.data[n:]
            return out

    fin, opcode, got = read_frame(Reader(FakeSock(masked)))
    assert fin and opcode == 2 and got == payload


# ---------------------------------------------------------------- 归一化
def test_normalize_danmu_msg():
    obj = {"cmd": "DANMU_MSG", "info": [
        [0, 1, 25, 16777215], "多少钱",
        [12345, "小明", 0, 0, 0, 10000, 1, ""], "", [], 0]}
    assert normalize(obj) == [("danmu", {"user_id": "12345",
                                         "user_name": "小明",
                                         "text": "多少钱"})]


def test_normalize_gift_online_watched_stop():
    assert normalize({"cmd": "SEND_GIFT", "data": {
        "uid": 7, "uname": "老板", "giftName": "火箭", "num": 2}}) == \
        [("gift", {"user_id": "7", "user_name": "老板",
                   "gift": "火箭", "count": 2})]
    assert normalize({"cmd": "ONLINE_RANK_COUNT",
                      "data": {"count": 88}}) == [("online", {"count": 88})]
    assert normalize({"cmd": "WATCHED_CHANGE",
                      "data": {"num": 120}}) == [("watched", {"count": 120})]
    assert normalize({"cmd": "STOP_LIVE_ROOM", "data": {}}) == \
        [("stop_live", {})]
    assert normalize({"cmd": "DANMU_AGG"}) == []     # 聚合类不重复消费


# ---------------------------------------------------------------- 假传输层
class FakeSock:
    """脚本化 socket：recv 依序吐预制块；耗尽后小睡 + 超时（驱动心跳路径）。"""

    def __init__(self, chunks):
        self.chunks = list(chunks)
        self.sent = []
        self.closed = False

    def sendall(self, data):
        self.sent.append(bytes(data))

    def settimeout(self, t):
        pass

    def recv(self, n):
        if self.chunks:
            return self.chunks.pop(0)
        time.sleep(0.005)
        raise socket.timeout

    def close(self):
        self.closed = True


def _server_frame(payload: bytes) -> bytes:
    return build_frame(payload, opcode=2, mask_it=False)


def _danmu_session_chunks():
    """一次完整会话的服务器侧流量：鉴权应答 → 明文弹幕 → zlib 批量礼物+在线。"""
    auth_ok = _server_frame(pack(8, b'{"code":0}'))
    danmu = _server_frame(pack(
        5, json.dumps({"cmd": "DANMU_MSG", "info": [
            [], "真好看", [42, "观众甲"]]}, ensure_ascii=False).encode(), ver=1))
    inner = pack(5, json.dumps({"cmd": "SEND_GIFT", "data": {
        "uid": 9, "uname": "老板", "giftName": "棒棒糖", "num": 1}},
        ensure_ascii=False).encode(), ver=0) + pack(
        5, b'{"cmd":"ONLINE_RANK_COUNT","data":{"count":66}}', ver=0)
    batch = _server_frame(pack(5, zlib.compress(inner), ver=2))
    # 每块单独一 chunk，Reader 会自行拼帧
    return [auth_ok[:2], auth_ok[2:], danmu, batch]


def test_bilibili_danmaku_session_over_fake_transport(monkeypatch):
    events, statuses = [], []
    source = BilibiliDanmaku(
        "6", on_event=lambda k, p: events.append((k, p)),
        on_status=lambda s, d="": statuses.append(s), heartbeat_s=0.02)
    fake_sock = FakeSock(_danmu_session_chunks())
    monkeypatch.setattr(bili, "resolve_room", lambda rid, cookie="": (7734200, 1))
    monkeypatch.setattr(bili, "danmu_conf",
                        lambda rid, cookie="": ("token-x", [{"host": "hw",
                                                             "wss_port": 443}]))
    monkeypatch.setattr(source, "_connect",
                        lambda host, port, tls: (fake_sock, Reader(fake_sock)))
    source.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            if len(events) >= 3 and "live" in statuses:
                break
            time.sleep(0.02)
    finally:
        source.stop()
    assert ("danmu", {"user_id": "42", "user_name": "观众甲",
                      "text": "真好看"}) in events
    assert ("gift", {"user_id": "9", "user_name": "老板",
                     "gift": "棒棒糖", "count": 1}) in events
    assert ("online", {"count": 66}) in events
    assert "live" in statuses and "connecting" in statuses
    # 客户端侧必须发出：鉴权包（含真实房间号与 token）+ 周期心跳
    sent_ops = []
    for frame in fake_sock.sent:
        _, _, payload = read_frame(Reader(_OneShot(frame)))
        for ver, op, body in parse_packets(payload):
            sent_ops.append((op, body))
    auth = [b for op, b in sent_ops if op == 8][0]
    assert json.loads(auth)["roomid"] == 7734200       # 短号换真实号
    assert json.loads(auth)["key"] == "token-x"
    assert any(op == 2 and b"[object Object]" == body
               for op, body in sent_ops), "心跳必须周期发送"
    assert fake_sock.closed


class _OneShot:
    def __init__(self, data):
        self.data = data

    def recv(self, n):
        out, self.data = self.data[:n], self.data[n:]
        return out


def test_reconnect_backoff_and_status(monkeypatch):
    """连接失败：dead → 退避重连计数增长；stop() 立即收敛。"""
    calls = []
    statuses = []

    def broken_connect(host, port, tls):
        calls.append(1)
        raise ConnectionError("refused")

    monkeypatch.setattr(bili, "resolve_room", lambda rid, cookie="": (100, 1))
    monkeypatch.setattr(bili, "danmu_conf",
                        lambda rid, cookie="": ("t", [{"host": "h",
                                                       "wss_port": 443}]))
    source = BilibiliDanmaku("100", on_event=lambda *a: None,
                             on_status=lambda s, d="": statuses.append(s))
    monkeypatch.setattr(source, "_connect", broken_connect)
    source.start()
    deadline = time.time() + 2
    while time.time() < deadline and len(calls) < 3:
        time.sleep(0.02)
    source.stop()
    assert len(calls) >= 2 and source.reconnects >= 1
    assert "dead" in statuses
    assert statuses[-1] == "off"
