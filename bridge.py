"""Qianwen G1 custom agent (ASR_TEXT over WebSocket) -> one long-lived local `codex app-server`."""

import asyncio
import contextlib
import hmac
import logging
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

from aiohttp import WSMsgType, web

from appserver import AppServer, RpcError, error_kind

log = logging.getLogger("qwen-codex")
STATE = Path.home() / ".local/state/qwen-codex"
LISTEN = os.environ.get("QWEN_CODEX_LISTEN", "127.0.0.1:8765")
MODEL = os.environ.get("QWEN_CODEX_MODEL", "gpt-6-luna")
EFFORT = os.environ.get("QWEN_CODEX_EFFORT", "low")
CODEX = os.environ.get("QWEN_CODEX_BIN") or shutil.which("codex") or str(Path.home() / ".local/bin/codex")
HEADERS = web.RequestKey("headers", dict)
RESUME_TTL, TURN_TIMEOUT, MAX_INPUT = 600, 120, 2000
MAX_SPEECH = 3000  # runaway guard per answer, in characters
MIN_CHUNK = 8  # shorter sentences are merged into the next one
CHARS_PER_SEC = 4  # rough TTS pace, used to guess whether the glasses are still talking
SENTENCE_END = re.compile(r"[。！？；!?;\n]+")
WAKE = re.compile(
    r"^(?:你好[，, ]*)?(?:请|帮我)?(?:打开|召唤|呼叫|启动|进入|连接|找)?\s*"
    r"(?:本机|电脑上?的?)?(?:codex|代码助手|小代码|科德克斯)(?:助手)?[，,。！!：:、\s]*",
    re.IGNORECASE,
)
EXIT = {"退出", "结束会话", "再见", "退出代码助手", "关闭代码助手", "退出小代码"}
STOP = {"停止", "打住", "别说了", "停"}
CLEAR = {"清空对话", "重新开始"}
SORRY = {
    "unauthorized": "电脑上的 Codex 没有登录，请先在电脑上登录。",
    "usageLimitExceeded": "Codex 的额度用完了，等额度恢复后再试。",
    "other": "电脑上的 Codex 暂时连不上，请稍后再试。",
}
PROMPT = """你是用户通过千问 AI 眼镜语音对话的助手，运行在用户自己的电脑上。
用户的话来自语音识别，可能有同音错字，按最合理的意思理解。
你的回答会被逐句朗读：用自然、简洁的中文口语直接回答，先说结论，一般不超过一百字；用户要求详细时再展开。
不要用 Markdown、列表符号、表格、代码块、链接或表情；数字和符号写成适合朗读的形式。
你不能操作电脑、读写文件或上网，不要声称做过任何操作。"""


def frame(sid, kind, payload):
    return {"specVersion": "1.0", "sessionId": sid, "type": kind, "payload": payload}


def clean(text):
    return " ".join(re.sub(r"[*#`>|]+|^\s*[-•]\s+", "", text, flags=re.M).split())


class Speech:
    """One answer = one speechId. Holds back one chunk so that the last one can carry hasNext=false."""

    def __init__(self, session):
        self.s, self.id, self.index, self.gen = session, secrets.token_hex(12), 0, session.gen
        self.buf = self.cur = self.held = ""
        self.total, self.first, self.done = 0, None, False

    async def emit(self, text, more):
        if self.gen != self.s.gen:  # barged in: this answer must stay silent after STOP_OUTPUT
            return
        self.index += 1
        self.s.speak_until = max(time.monotonic(), self.s.speak_until) + len(text) / CHARS_PER_SEC
        await self.s.output("SPEAK", text=text, speechId=self.id, index=self.index, hasNext=more)

    async def push(self, chunk):
        if chunk := clean(chunk):
            if self.held:
                await self.emit(self.held, True)
            self.held = chunk

    async def feed(self, delta):
        self.first = self.first or time.monotonic()
        self.total += len(delta)
        self.buf += delta
        while m := SENTENCE_END.search(self.buf):
            self.cur, self.buf = self.cur + self.buf[: m.end()], self.buf[m.end() :]
            if len(clean(self.cur)) >= MIN_CHUNK:
                await self.push(self.cur)
                self.cur = ""

    async def finish(self, tail=""):
        """Flush everything, last chunk with hasNext=false. Returns whether anything was said."""
        self.done = True
        rest, self.cur, self.buf = clean(self.cur + self.buf), "", ""
        if self.held and rest and len(rest) < MIN_CHUNK:
            self.held, rest = self.held + rest, ""
        await self.push(rest)
        await self.push(tail)
        if self.held:
            await self.emit(self.held, False)
            self.held = ""
        return self.index > 0


@dataclass
class Session:
    sid: str
    identity: tuple
    epoch: int = 0
    ws: object = None
    gone: float = 0.0
    thread: str | None = None
    turn: str | None = None
    finished: asyncio.Future | None = None  # resolved by turn/completed
    speech: Speech | None = None
    speak_until: float = 0.0
    usage: dict = field(default_factory=dict)
    gen: int = 0  # bumped by every utterance; stale answer tasks give up
    task: asyncio.Task | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def generating(self):
        return self.finished is not None and not self.finished.done()

    async def send(self, kind, **payload):
        if self.ws is not None and not self.ws.closed:
            with contextlib.suppress(ConnectionError):
                await self.ws.send_json(frame(self.sid, kind, payload))

    async def output(self, action, **payload):
        await self.send("OUTPUT", actions=[{"type": action, "payload": payload}])

    async def say(self, text):
        await Speech(self).finish(text)


class Bridge:
    def __init__(self, token, cmd=None, backoff=1.0, heartbeat=30):
        if len(token) < 32:
            raise ValueError("Missing or weak token")
        self.auth = ("Bearer " + token).encode()
        self.heartbeat, self.sessions, self.threads, self.tasks = heartbeat, {}, {}, set()
        thread = {"model": MODEL, "cwd": str(STATE / "work"), "baseInstructions": PROMPT}
        self.codex = AppServer(cmd or [CODEX, "app-server"], thread, self.on_notify, self.on_reset, backoff)

    async def on_notify(self, method, p):
        """Runs on the app-server reader: never await an RPC here, its reply could not be read."""
        if method == "error":
            log.warning("codex error kind=%s willRetry=%s", error_kind(p.get("error")), p.get("willRetry"))
        s = self.threads.get(p.get("threadId"))
        sp = s and s.speech
        if method == "item/agentMessage/delta" and sp and not sp.done:
            await sp.feed(p.get("delta", ""))
            if sp.total > MAX_SPEECH:
                log.warning("answer over %d chars, cut off", MAX_SPEECH)
                await sp.finish("内容太长，先说到这里。")
                self.spawn(self.interrupt(p["threadId"], p["turnId"]))
        elif method == "item/completed" and sp and not sp.done and p.get("item", {}).get("type") == "agentMessage":
            await sp.feed("\n")  # sentence boundary between consecutive agent messages
        elif method == "thread/tokenUsage/updated" and s:
            s.usage = p["tokenUsage"]["last"]
        elif method == "turn/completed" and s and s.generating() and s.turn in (None, p["turn"].get("id")):
            s.finished.set_result(p["turn"])

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def on_reset(self):
        """app-server is gone: every thread is lost, running turns fail, new threads come on demand."""
        self.threads.clear()
        for s in self.sessions.values():
            s.thread = None
            if s.generating():
                s.finished.set_exception(ConnectionError("app-server exited"))

    async def interrupt(self, thread, turn):
        with contextlib.suppress(RpcError, ConnectionError, TimeoutError):
            await self.codex.call("turn/interrupt", {"threadId": thread, "turnId": turn}, timeout=5)

    async def ask(self, s, text, gen):
        async with s.lock:  # one turn per thread: turn/start on a busy thread would steer the old turn
            if gen != s.gen:
                return
            speech = s.speech = Speech(s)
            t0 = time.monotonic()
            try:
                if not self.codex.logged_in and not await self.codex.check_login():
                    return await speech.finish(SORRY["unauthorized"])
                if not s.thread:
                    s.thread = await self.codex.new_thread()
                    self.threads[s.thread] = s
                thread = s.thread
                if gen != s.gen:
                    return
                s.finished = asyncio.get_running_loop().create_future()
                prompt = [{"type": "text", "text": text, "text_elements": []}]
                start = await self.codex.call("turn/start", {"threadId": thread, "input": prompt, "effort": EFFORT})
                s.turn = start["turn"]["id"]
                if gen != s.gen:  # barge-in arrived while turn/start was in flight
                    await self.interrupt(thread, s.turn)
                turn = await asyncio.wait_for(s.finished, TURN_TIMEOUT)
                status, kind = turn.get("status"), error_kind(turn.get("error"))
                first = f"{speech.first - t0:.2f}s" if speech.first else "-"
                tokens = "/".join(str(s.usage.get(k)) for k in ("inputTokens", "cachedInputTokens", "outputTokens"))
                log.info("turn %s first_delta=%s total=%.2fs chars=%d tokens(in/cached/out)=%s%s", status, first,
                         time.monotonic() - t0, speech.total, tokens, f" kind={kind}" if status == "failed" else "")
                if not speech.done and status == "failed":
                    await speech.finish(SORRY.get(kind, SORRY["other"]))
                elif not speech.done and status == "completed" and not await speech.finish():
                    await speech.finish("这个问题我没有答案。")
            except (RpcError, ConnectionError, TimeoutError) as exc:
                log.warning("codex unavailable: %s: %s", type(exc).__name__, exc)
                if isinstance(exc, TimeoutError) and s.turn:
                    await self.interrupt(s.thread, s.turn)
                if not speech.done:
                    await speech.finish(SORRY["other"])
            finally:
                s.turn = s.finished = None

    async def stop(self, s):
        """Barge-in: STOP_OUTPUT only while an answer is generating or (probably) still playing."""
        live = s.generating() and not s.speech.done  # an already muted turn is just winding down
        if live or time.monotonic() < s.speak_until:
            await s.output("STOP_OUTPUT", scope="SPEAK", reason="BARGE_IN")
        s.gen, s.speak_until = s.gen + 1, 0
        if s.speech:
            s.speech.done = True
        if live and s.turn:
            await self.interrupt(s.thread, s.turn)

    async def handle(self, s, text, first=False):
        if not isinstance(text, str):
            raise TypeError
        text = WAKE.sub("", text.strip()) if first else text.strip()
        if first and not text:
            return await s.say("我在，已经连到电脑。想问什么？")
        if not text:
            return
        await self.stop(s)
        command = text.rstrip("。！？!?. ")
        if command in EXIT:
            await s.say("好，再见。")
            await s.ws.close(code=1000)
        elif command in CLEAR:
            s.thread = None  # the old thread is unsubscribed when the session ends
            await s.say("已清空本次对话。")
        elif len(text) > MAX_INPUT:
            await s.say("这段有点长，请分开说。")
        elif command not in STOP:
            s.task = asyncio.create_task(self.ask(s, text, s.gen))

    async def drop(self, s):
        self.sessions.pop(s.sid, None)
        if s.task:
            s.task.cancel()
        for tid in [t for t, owner in self.threads.items() if owner is s]:
            del self.threads[tid]
            with contextlib.suppress(RpcError, ConnectionError, TimeoutError):
                await self.codex.call("thread/unsubscribe", {"threadId": tid}, timeout=5)

    @web.middleware
    async def check(self, request, handler):
        rid = request.headers.get("X-Request-Id", "")
        request[HEADERS] = {"Cache-Control": "no-store"}
        if re.fullmatch(r"[!-~]{1,200}", rid):
            request[HEADERS]["X-Request-Id"] = rid
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), self.auth):
            return web.Response(status=401, headers=request[HEADERS])
        return await handler(request)

    async def connect(self, request):
        ws = web.WebSocketResponse(max_msg_size=131072, compress=False, heartbeat=self.heartbeat)
        ws.headers.update(request[HEADERS])
        await ws.prepare(request)
        s, sid = None, ""
        try:
            init = await ws.receive_json(timeout=12)
            sid, p = init["sessionId"], init["payload"]
            epoch = p["connectionEpoch"]
            if not (
                isinstance(sid, str) and 1 <= len(sid) <= 256 and init["type"] == "SESSION_INIT"
                and init["specVersion"] == "1.0" and p["inputMode"] == "ASR_TEXT" and type(epoch) is int and epoch >= 1
            ):  # fmt: skip
                raise ValueError
            identity = tuple((p.get("identity") or {}).get(k) for k in ("userOpenId", "deviceOpenId"))
            s = self.sessions.get(sid)
            if s and epoch <= s.epoch:
                await ws.close(code=4002)
                return ws
            if (s and s.identity != identity) or (not s and (epoch != 1 or len(self.sessions) >= 40)):
                raise ValueError
            s = self.sessions.setdefault(sid, s or Session(sid, identity))
            old, s.ws, s.epoch = s.ws, ws, epoch
            mode = "CREATED" if epoch == 1 else "RESUMED"
            await s.send("SESSION_READY", mode=mode, connectionEpoch=epoch)
            log.info("session %s %s epoch=%d", sid[:8], mode, epoch)
            if old and not old.closed:
                await old.close(code=4001)
            if epoch == 1:
                await self.handle(s, (p.get("entryContext") or {}).get("rawUtterance", ""), first=True)
            while s.ws is ws:
                msg = await ws.receive()
                if s.ws is not ws or msg.type not in (WSMsgType.TEXT, WSMsgType.BINARY):  # closed or error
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
                error = {"scope": "SESSION", "fatal": True, "code": "INPUT_ERROR", "message": "Expected ASR_TEXT"}
                await ws.send_json(frame(sid if isinstance(sid, str) else "", "ERROR", error))
                await ws.close(code=1002)
        finally:
            if s and s.ws is ws:
                s.ws, s.gone = None, time.monotonic()
                log.info("session %s disconnected code=%s", sid[:8], ws.close_code)
                self.spawn(self.hang_up(s, ws.close_code))  # the handler itself may be cancelled from here on
        return ws

    async def hang_up(self, s, code):
        await self.stop(s)
        if code in (1000, 1002, 1008, 1011):
            await self.drop(s)

    async def lifecycle(self, app):
        async def expire():
            while True:
                await asyncio.sleep(30)
                for s in list(self.sessions.values()):
                    if s.ws is None and time.monotonic() - s.gone > RESUME_TTL:
                        await self.drop(s)

        tasks = [asyncio.create_task(self.codex.run()), asyncio.create_task(expire())]
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def app(self):
        app = web.Application(middlewares=[self.check], client_max_size=12288)
        app.router.add_get("/qwen", self.connect)
        app.cleanup_ctx.append(self.lifecycle)
        return app


def load_token():
    """~/.local/state/qwen-codex/token: generated once, mode 600."""
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = STATE / "token"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with contextlib.suppress(FileExistsError), os.fdopen(os.open(path, flags, 0o600), "w") as f:
        f.write(secrets.token_urlsafe(36) + "\n")
    return path.read_text().strip()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    token = load_token()
    (STATE / "work").mkdir(mode=0o700, exist_ok=True)
    host, _, port = LISTEN.rpartition(":")
    log.info("listening on %s/qwen codex=%s model=%s effort=%s", LISTEN, CODEX, MODEL, EFFORT)
    app = Bridge(token).app()
    web.run_app(app, host=host.strip("[]"), port=int(port), access_log=None, print=None, shutdown_timeout=3)
