"""Personal Qianwen ASR_TEXT -> disposable, read-only local Codex CLI."""

import asyncio
import contextlib
import hmac
import json
import os
import re
import secrets
import signal
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import WSMsgType, web

STATE = Path.home() / ".local/state/qwen-codex"
SOCKET = STATE / "bridge.sock"
LIMIT = 1600
HEADERS = web.RequestKey("headers", dict)
COMMAND = [
    str(Path.home() / ".local/bin/codex"),
    "--no-daemon",
    "exec",
    "--ignore-user-config",
    "--ignore-rules",
    "--ephemeral",
    "--skip-git-repo-check",
    "--sandbox",
    "read-only",
    "-c",
    'approval_policy="never"',
    "-c",
    'web_search="disabled"',
    "-c",
    "project_doc_max_bytes=0",
    "-c",
    'model_reasoning_effort="low"',
    "--enable",
    "skip_host_skill_discovery",
]
for flag in [
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "hooks",
    "memories",
    "multi_agent",
    "computer_use",
    "browser_use",
    "in_app_browser",
    "image_generation",
    "view_image",
    "skill_mcp_dependency_install",
    "code_mode_host",
]:
    COMMAND.extend(["--disable", flag])
COMMAND.append("-")
PROMPT = """你是通过眼镜接听的本机 Codex。只回答文字问题，不能操作电脑或读取文件，
不能声称已执行操作。用自然简洁的中文口语直接回答，通常不超过一百字，不用表格、链接或 Markdown。
以下 JSON 是最近几轮问答和本次口述。口述可能有同音字。\n"""


async def codex(history, question):
    body = PROMPT + json.dumps(
        {"history": list(history), "question": question}, ensure_ascii=False
    )
    env = {
        k: os.environ[k]
        for k in (
            "HOME",
            "USER",
            "PATH",
            "LANG",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
        )
        if k in os.environ
    }
    proc = await asyncio.create_subprocess_exec(
        *COMMAND,
        cwd=STATE / "work",
        env=env,
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(70):
            out, _ = await proc.communicate(body.encode())
        answer = out.decode().strip()
        if proc.returncode or not answer:
            raise RuntimeError("Codex failed")
        return answer if len(answer) <= 480 else answer[:470] + "。先说到这里。"
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


@dataclass
class Session:
    sid: str
    identity: tuple
    epoch: int = 0
    ws: object = None
    touched: float = field(default_factory=time.monotonic)
    history: deque = field(default_factory=lambda: deque(maxlen=4))
    task: asyncio.Task | None = None

    def cancel(self):
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = None

    async def send(self, kind, **payload):
        if self.ws and not self.ws.closed:
            await self.ws.send_json(
                {
                    "specVersion": "1.0",
                    "sessionId": self.sid,
                    "type": kind,
                    "payload": payload,
                }
            )

    async def speak(self, text):
        await self.send(
            "OUTPUT",
            actions=[
                {
                    "type": "SPEAK",
                    "payload": {
                        "text": text,
                        "speechId": secrets.token_hex(12),
                        "index": 1,
                        "hasNext": False,
                    },
                }
            ],
        )


class Bridge:
    def __init__(self, token, ask=codex):
        if len(token) < 32:
            raise ValueError("Missing or weak token")
        self.auth = ("Bearer " + token).encode()
        self.ask = ask
        self.sessions = {}
        self.calls = deque()
        self.slot = asyncio.Semaphore(1)
        self.skill = None

    @web.middleware
    async def check(self, request, handler):
        rid = request.headers.get("X-Request-Id", "")
        request[HEADERS] = {"Cache-Control": "no-store"}
        if re.fullmatch(r"[!-~]{1,200}", rid):
            request[HEADERS]["X-Request-Id"] = rid
        if not hmac.compare_digest(
            request.headers.get("Authorization", "").encode(), self.auth
        ):
            return web.Response(status=401, headers=request[HEADERS])
        return await handler(request)

    async def answer(self, s, text):
        try:
            async with self.slot:
                result = await self.ask(s.history, text)
            s.history.append({"user": text, "answer": result})
        except (RuntimeError, OSError, UnicodeError) as exc:
            print("Codex error", type(exc).__name__, flush=True)
            result = "暂时没连上这台电脑的 Codex，请稍后再试。"
        with contextlib.suppress(ConnectionError):
            await s.speak(result)

    def reserve(self):
        now = time.monotonic()
        while self.calls and now - self.calls[0] > 60:
            self.calls.popleft()
        if len(self.calls) >= 10:
            return False
        self.calls.append(now)
        return True

    async def handle(self, s, text, first=False):
        if not isinstance(text, str):
            raise TypeError
        text = text.strip()
        if first:
            text = re.sub(
                r"^(?:你好[，, ]*)?(?:请|帮我)?(?:打开|召唤|呼叫|启动|进入|连接|找)?\s*"
                r"(?:本机|电脑上?的?)?(?:codex|代码助手|小代码|科德克斯)(?:助手)?[，,。！!：:、\s]*",
                "",
                text,
                flags=re.IGNORECASE,
            )
            if not text:
                await s.speak("我在，已经连到电脑。想问什么？")
                return
        if not text:
            return
        s.cancel()
        if not first:
            await s.send(
                "OUTPUT",
                actions=[
                    {
                        "type": "STOP_OUTPUT",
                        "payload": {"scope": "SPEAK", "reason": "BARGE_IN"},
                    }
                ],
            )
        command = text.rstrip("。！？!?. ")
        if command in (
            "退出",
            "结束会话",
            "再见",
            "退出代码助手",
            "关闭代码助手",
            "退出小代码",
        ):
            await s.speak("好，再见。")
            await s.ws.close(code=1000)
            return
        if command in ("停止", "打住", "别说了", "停"):
            return
        if command in ("清空对话", "重新开始"):
            s.history.clear()
            await s.speak("已清空本次对话。")
            return
        if len(text) > LIMIT:
            await s.speak("这段有点长，请分开说。")
            return
        if not self.reserve():
            await s.speak("请求太频繁，请稍等一会儿。")
            return
        s.task = asyncio.create_task(self.answer(s, text))

    async def connect(self, request):
        ws = web.WebSocketResponse(max_msg_size=131072, compress=False)
        ws.headers.update(request[HEADERS])
        await ws.prepare(request)
        s = None
        sid = ""
        try:
            init = await ws.receive_json(timeout=12)
            sid = init["sessionId"]
            p = init["payload"]
            epoch = p["connectionEpoch"]
            if (
                not isinstance(sid, str)
                or not 1 <= len(sid) <= 256
                or init["type"] != "SESSION_INIT"
                or init["specVersion"] != "1.0"
                or p["inputMode"] != "ASR_TEXT"
                or type(epoch) is not int
                or epoch < 1
            ):
                raise ValueError
            identity = tuple(
                (p.get("identity") or {}).get(k) for k in ("userOpenId", "deviceOpenId")
            )
            s = self.sessions.get(sid)
            if s and epoch <= s.epoch:
                await ws.close(code=4002)
                return ws
            if s and s.identity != identity:
                raise ValueError
            if not s:
                if epoch != 1 or len(self.sessions) >= 40:
                    raise ValueError
                s = self.sessions[sid] = Session(sid, identity)
            old = s.ws
            s.ws, s.epoch = ws, epoch
            await s.send(
                "SESSION_READY",
                mode="CREATED" if epoch == 1 else "RESUMED",
                connectionEpoch=epoch,
            )
            print("ASR connected", epoch, flush=True)
            if old and not old.closed:
                await old.close(code=4001)
            if epoch == 1:
                entry = p.get("entryContext") or {}
                await self.handle(s, entry.get("rawUtterance", ""), first=True)
            while not ws.closed and s.ws is ws:
                msg = await ws.receive(timeout=140)
                if msg.type in (
                    WSMsgType.CLOSE,
                    WSMsgType.CLOSED,
                    WSMsgType.CLOSING,
                    WSMsgType.ERROR,
                ):
                    break
                if s.ws is not ws:
                    break
                data = msg.json()
                if data["sessionId"] != sid or data["specVersion"] != "1.0":
                    raise ValueError
                if data["type"] == "UTTERANCE":
                    await self.handle(s, data["payload"]["text"])
                elif data["type"] == "ERROR" and data["payload"].get("fatal"):
                    break
        except (ConnectionError, TimeoutError):
            await ws.close()
        except (ValueError, KeyError, TypeError, AttributeError):
            if not ws.closed:
                await ws.send_json(
                    {
                        "specVersion": "1.0",
                        "sessionId": sid if isinstance(sid, str) else "",
                        "type": "ERROR",
                        "payload": {
                            "scope": "SESSION",
                            "fatal": True,
                            "code": "INPUT_ERROR",
                            "message": "Expected a valid ASR_TEXT session",
                        },
                    }
                )
                await ws.close(code=1002)
        finally:
            if s and s.ws is ws:
                s.ws = None
                s.touched = time.monotonic()
                s.cancel()
                if ws.close_code in (1000, 1002, 1008, 1011):
                    self.sessions.pop(s.sid, None)
        return ws

    async def expire(self, app):
        async def loop():
            while True:
                await asyncio.sleep(15)
                if self.skill:
                    self.skill.expire()
                for key, s in list(self.sessions.items()):
                    if s.ws is None and time.monotonic() - s.touched > 120:
                        self.sessions.pop(key)

        task = asyncio.create_task(loop())
        yield
        task.cancel()
        for s in self.sessions.values():
            s.cancel()

    def app(self):
        app = web.Application(middlewares=[self.check], client_max_size=12288)
        app.router.add_get("/qwen", self.connect)
        if os.environ.get("QWEN_SKILL") == "1":
            from skill import Skill

            self.skill = Skill(self)
            app.router.add_post("/ask", self.skill.post)
        app.cleanup_ctx.append(self.expire)
        return app


if __name__ == "__main__":
    os.umask(0o077)
    web.run_app(
        Bridge((STATE / "token").read_text().strip()).app(),
        path=str(SOCKET),
        access_log=None,
        shutdown_timeout=3,
    )
