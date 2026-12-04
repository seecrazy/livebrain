"""B 站直播弹幕实时接入（V4.7）：纯标准库 WebSocket 客户端 + 弹幕协议。

目标：控制台只填一个房间号，就把真实观众的弹幕/礼物/在线数接进编排器，
与推流共用同一套防护（注入隔离、敏感过滤、审计）。**零第三方依赖**——
WebSocket 帧编解码与 B 站弹幕二进制协议都手工实现（RFC 6455 客户端侧
最小集 + 16 字节大端包头）。

链路（每步独立可测）：
  room_init 短号→真实号 → getDanmuInfo（-352 风控时回落旧版 getConf）拿
  token/弹幕服务器 → wss 握手 → 鉴权包(op=8, protover=2 走 zlib 批量) →
  每 30s 心跳(op=2) → 收包解析（ver 0/1 明文 JSON、ver 2 zlib 批量）→
  normalize 归一化成平台无关事件 → 回调上抛；断线指数退避重连。

诚实边界：协议按 B 站公开社区实现；2026-12-05 本机出口 IP 被 B 站风控
（getDanmuInfo 持续 -352、comet 握手成功后收任意鉴权包即断开），线上
连通性**未验证**——编解码与协议行为用假传输层单测锁定（tests/test_bilibili.py），
echo.websocket.org 上验证过帧编解码往返。用户侧若遇同样风控，可在页面
填浏览器登录 Cookie（SESSDATA）提升 getDanmuInfo 成功率。
"""
import base64
import hashlib
import json
import os
import socket
import ssl
import struct
import threading
import time
import urllib.request
import uuid
import zlib
from typing import Callable, List, Optional, Tuple

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_API_BASE = "https://api.live.bilibili.com"

OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3
OP_MESSAGE = 5
OP_AUTH = 8
OP_AUTH_REPLY = 8


# ----------------------------------------------------------------------
# WebSocket 帧编解码（RFC 6455 客户端侧最小集；已在 echo.websocket.org 验证）
# ----------------------------------------------------------------------
class Reader:
    """带缓冲的 socket 读取器：精确读 n 字节，游标式消费。"""

    def __init__(self, sock, preface: bytes = b"") -> None:
        self.sock, self.buf = sock, preface

    def exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("peer closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out


def build_frame(payload: bytes, opcode: int = 2, mask_it: bool = True) -> bytes:
    """客户端帧必须掩码；文本/二进制按 opcode。"""
    n = len(payload)
    head = bytes([0x80 | opcode])
    flag = 0x80 if mask_it else 0
    if n < 126:
        head += bytes([flag | n])
    elif n < 65536:
        head += bytes([flag | 126]) + struct.pack(">H", n)
    else:
        head += bytes([flag | 127]) + struct.pack(">Q", n)
    if not mask_it:
        return head + payload
    mask = os.urandom(4)
    return head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


def read_frame(reader: Reader) -> Tuple[bool, int, bytes]:
    """读一个服务器帧（不掩码）；返回 (fin, opcode, payload)。"""
    b0, b1 = reader.exact(2)
    fin, opcode = bool(b0 & 0x80), b0 & 0x0F
    masked, length = bool(b1 & 0x80), b1 & 0x7F
    if length == 126:
        length = struct.unpack(">H", reader.exact(2))[0]
    elif length == 127:
        length = struct.unpack(">Q", reader.exact(8))[0]
    mask = reader.exact(4) if masked else b""
    payload = reader.exact(length)
    if masked:
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


def ws_connect(host: str, port: int, tls_on: bool = True,
               timeout: float = 10.0):
    """完成 TLS + WebSocket 升级握手，返回 (socket, Reader)。"""
    raw = socket.create_connection((host, port), timeout=timeout)
    raw.settimeout(timeout)
    sock = raw
    if tls_on:
        sock = ssl.create_default_context().wrap_socket(
            raw, server_hostname=host)
    key = base64.b64encode(_ws_nonce()).decode()
    sock.sendall(("GET /sub HTTP/1.1\r\nHost: %s\r\n"
                  "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                  "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n"
                  "Origin: https://live.bilibili.com\r\nUser-Agent: %s\r\n\r\n"
                  % (host, key, _UA)).encode())
    reader = Reader(sock)
    head = b""
    while b"\r\n\r\n" not in head:
        chunk = sock.recv(4096)
        if not chunk:
            raise ConnectionError("handshake closed")
        head += chunk
    head, _, rest = head.partition(b"\r\n\r\n")
    reader.buf = rest
    text = head.decode(errors="replace")
    if "101" not in text.splitlines()[0]:
        raise ConnectionError("upgrade failed: %s" % text.splitlines()[0])
    expect = base64.b64encode(
        hashlib.sha1((key + _WS_GUID).encode()).digest()).decode()
    if expect.lower() not in text.lower():
        raise ConnectionError("Sec-WebSocket-Accept mismatch")
    return sock, reader


def _ws_nonce() -> bytes:
    return os.urandom(16)


# ----------------------------------------------------------------------
# B 站弹幕二进制协议：16 字节大端包头 (总长, 头长, ver, op, seq) + body
# ----------------------------------------------------------------------
def pack(op: int, body: bytes, ver: int = 1, seq: int = 1) -> bytes:
    return struct.pack(">IHHII", 16 + len(body), 16, ver, op, seq) + body


def parse_packets(data: bytes) -> List[Tuple[int, int, bytes]]:
    """一个 WebSocket 帧里可能粘多个弹幕包；返回 [(ver, op, body)]。"""
    out, off = [], 0
    while off + 16 <= len(data):
        plen, hlen, ver, op, _seq = struct.unpack_from(">IHHII", data, off)
        if plen < 16 or off + plen > len(data):
            break                                    # 残包：等下一帧
        out.append((ver, op, data[off + hlen:off + plen]))
        off += plen
    return out


def decode_bodies(packets: List[Tuple[int, int, bytes]]) -> List[Tuple[int, int, bytes]]:
    """ver=2 的 zlib 批量包解开一层，摊平成 (ver, op, body) 列表。"""
    flat: List[Tuple[int, int, bytes]] = []
    for ver, op, body in packets:
        if ver == 2:
            try:
                inner = zlib.decompress(body)
            except zlib.error:
                continue                             # 坏包丢弃，不断流
            flat.extend(parse_packets(inner))
        else:
            flat.append((ver, op, body))
    return flat


# ----------------------------------------------------------------------
# HTTP（带 Referer/UA；可选 Cookie 提升 getDanmuInfo 成功率）
# ----------------------------------------------------------------------
def _http_json(url: str, cookie: str = "", timeout: float = 10.0) -> dict:
    headers = {"User-Agent": _UA, "Referer": "https://live.bilibili.com/",
               "Origin": "https://live.bilibili.com"}
    if cookie:
        headers["Cookie"] = cookie
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def resolve_room(room_id: str, cookie: str = "") -> Tuple[int, int]:
    """短号 → (真实房间号, live_status)；1=直播中。"""
    data = _http_json("%s/room/v1/Room/room_init?id=%s"
                      % (_API_BASE, room_id), cookie)["data"]
    return int(data["room_id"]), int(data.get("live_status", 0))


def danmu_conf(real_room: int, cookie: str = "") -> Tuple[str, List[dict]]:
    """(token, host_server_list)。新接口被风控(-352)时回落旧版 getConf。"""
    token, hosts = "", []
    try:
        info = _http_json("%s/xlive/web-room/v1/index/getDanmuInfo"
                          "?type=0&id=%d" % (_API_BASE, real_room), cookie)
        if info.get("code") == 0:
            token = info["data"]["token"]
            hosts = info["data"]["host_list"]
    except Exception:
        pass
    if not hosts:
        conf = _http_json("%s/room/v1/Danmu/getConf?id=%d"
                          % (_API_BASE, real_room), cookie)["data"]
        token = token or conf.get("token", "")
        hosts = conf["host_server_list"]
    return token, hosts


# ----------------------------------------------------------------------
# 事件归一化：平台 JSON → 平台无关 (kind, payload)
# ----------------------------------------------------------------------
def normalize(obj: dict) -> List[Tuple[str, dict]]:
    """一条弹幕服务器消息 → 0..n 个平台无关事件。

    kind: danmu{user_id,user_name,text} / gift{user_id,user_name,gift,count}
          / online{count} / watched{count} / stop_live{}
    """
    cmd = str(obj.get("cmd", ""))
    if cmd == "DANMU_MSG":
        info = obj.get("info") or []
        if len(info) > 2 and isinstance(info[1], str):
            user = info[2] if len(info) > 2 and isinstance(info[2], list) else []
            return [("danmu", {"user_id": str(user[0]) if user else "",
                               "user_name": str(user[1]) if len(user) > 1 else "",
                               "text": info[1]})]
        return []
    if cmd == "SEND_GIFT":
        data = obj.get("data") or {}
        return [("gift", {"user_id": str(data.get("uid", "")),
                          "user_name": str(data.get("uname", "")),
                          "gift": str(data.get("giftName", "")),
                          "count": int(data.get("num", 1) or 1)})]
    if cmd == "ONLINE_RANK_COUNT":
        data = obj.get("data") or {}
        return [("online", {"count": int(data.get("count", 0) or 0)})]
    if cmd == "WATCHED_CHANGE":
        data = obj.get("data") or {}
        return [("watched", {"count": int(data.get("num", 0) or 0)})]
    if cmd.startswith("STOP_LIVE"):
        return [("stop_live", {})]
    return []


# ----------------------------------------------------------------------
# 弹幕源：后台线程连接/心跳/重连，事件经 on_event 上抛
# ----------------------------------------------------------------------
class BilibiliDanmaku:
    """一个房间的实时弹幕源。

    on_event(kind, payload) 在读线程里回调（应只做入队等轻操作）；
    on_status(status, detail) 在连接状态变化时回调（connecting/live/dead）。
    stop() 幂等；断线自动重连（1/2/5/10/30s 退避，封顶 30s）。
    """

    def __init__(self, room_id: str, on_event: Callable, on_status: Callable,
                 cookie: str = "", heartbeat_s: float = 30.0) -> None:
        self.room_id = str(room_id)
        self.cookie = cookie or ""
        self.on_event = on_event
        self.on_status = on_status
        self.heartbeat_s = heartbeat_s
        self.status = "off"
        self.last_error = ""
        self.reconnects = 0
        self._stopping = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # 测试缝：注入假连接函数 (host, port, tls) -> (sock, Reader)
        self._connect = ws_connect

    # -- 生命周期 ------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="livebrain-bili-danmu")
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3)

    def _set_status(self, status: str, detail: str = "") -> None:
        self.status = status
        self.last_error = detail
        try:
            self.on_status(status, detail)
        except Exception:
            pass

    # -- 主循环 --------------------------------------------------------
    def _run(self) -> None:
        backoff = 1.0
        while not self._stopping.is_set():
            try:
                self._session()
                backoff = 1.0                        # 正常断开：重置退避
            except Exception as exc:
                self.last_error = str(exc)
            if self._stopping.is_set():
                break
            self.reconnects += 1
            self._set_status("dead", self.last_error)
            if self._stopping.wait(backoff):
                break
            backoff = min(backoff * 2, 30.0)
        self._set_status("off")

    def _session(self) -> None:
        """一次完整连接：握手 → 鉴权 → 心跳/收包，直到断开或 stop。"""
        self._set_status("connecting")
        real_room, live_status = resolve_room(self.room_id, self.cookie)
        token, hosts = danmu_conf(real_room, self.cookie)
        if not hosts:
            raise ConnectionError("拿不到弹幕服务器列表")
        entry = hosts[0]
        port = int(entry.get("wss_port") or 443)
        sock, reader = self._connect(entry["host"], port, True)

        body = {"uid": 0, "roomid": real_room, "protover": 2,
                "platform": "web", "type": 2, "key": token,
                "buvid": str(uuid.uuid4()).upper()}
        sock.sendall(build_frame(
            pack(OP_AUTH, json.dumps(body, separators=(",", ":")).encode())))
        sock.settimeout(self.heartbeat_s)
        next_beat = time.monotonic()
        while not self._stopping.is_set():
            if time.monotonic() >= next_beat:
                sock.sendall(build_frame(pack(OP_HEARTBEAT, b"[object Object]")))
                next_beat = time.monotonic() + self.heartbeat_s
            try:
                fin, opcode, payload = read_frame(reader)
            except socket.timeout:
                continue                             # 到点没流量：发心跳
            if opcode == 9:                          # ws ping → pong
                sock.sendall(build_frame(payload, opcode=10))
                continue
            if opcode != 2:
                continue
            for ver, op, body_bytes in decode_bodies(parse_packets(payload)):
                self._handle_packet(ver, op, body_bytes)
        try:
            sock.close()
        except OSError:
            pass

    def _handle_packet(self, ver: int, op: int, body: bytes) -> None:
        if op == OP_AUTH_REPLY:
            self._set_status("live")
            return
        if op != OP_MESSAGE or ver not in (0, 1):
            return
        try:
            obj = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return
        for kind, payload in normalize(obj):
            try:
                self.on_event(kind, payload)
            except Exception:
                pass
