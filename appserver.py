"""Long-lived `codex app-server` child: stdio JSON-RPC, one JSON object per line, no "jsonrpc" field."""

import asyncio
import contextlib
import json
import logging
import os
import signal
import time

log = logging.getLogger("qwen-codex")
# Speech-only threads. shell_tool/unified_exec go too: a read-only sandbox can still read any file.
# Unknown feature names only raise a configWarning, so an upstream rename does not break startup.
FEATURES_OFF = ("hooks", "apps", "plugins", "memories", "shell_tool", "unified_exec")


class RpcError(Exception):
    pass


def error_kind(err):
    """turn.error -> codexErrorInfo name (usageLimitExceeded, unauthorized, httpConnectionFailed, ...)."""
    info = (err or {}).get("codexErrorInfo")
    if isinstance(info, dict) and info:
        name, detail = next(iter(info.items()))
        return "unauthorized" if isinstance(detail, dict) and detail.get("httpStatusCode") == 401 else name
    return info if isinstance(info, str) else "other"


class AppServer:
    def __init__(self, cmd, thread, on_notify, on_reset, backoff=1.0):
        self.cmd, self.thread, self.on_notify, self.on_reset = cmd, thread, on_notify, on_reset
        self.backoff, self.proc, self.pending, self.next_id = backoff, None, {}, 0
        self.mcp, self.logged_in, self.ready = [], False, asyncio.Event()

    async def run(self):
        """Keep one app-server alive, restarting with exponential backoff. Cancel to stop."""
        delay = self.backoff
        while True:
            started = time.monotonic()
            try:
                await self.start()
                self.ready.set()
                await self.reader
                log.error("app-server exited code=%s", await self.proc.wait())
            except (OSError, RpcError, TimeoutError, KeyError) as exc:
                log.error("app-server failed: %s: %s", type(exc).__name__, exc)
            finally:
                self.ready.clear()
                await self.stop()
                self.on_reset()
            if time.monotonic() - started > 60:
                delay = self.backoff
            log.info("restarting app-server in %.1fs", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def start(self):
        pipe, self.proc = asyncio.subprocess.PIPE, None
        self.proc = await asyncio.create_subprocess_exec(
            *self.cmd, stdin=pipe, stdout=pipe, stderr=pipe, start_new_session=True, limit=1 << 24
        )
        self.reader = asyncio.create_task(self.read(self.proc.stdout))
        self.stderr = asyncio.create_task(self.drain(self.proc.stderr))
        client = {"name": "qwen-codex", "title": None, "version": "2"}
        info = await self.request("initialize", {"clientInfo": client, "capabilities": None})
        self.send({"method": "initialized"})
        await self.check_login(self.request)
        self.mcp = sorted((await self.request("config/read", {}))["config"].get("mcp_servers") or {})
        # The first thread/start loads config and plugins (~1.5 s): pay it now, not on the first question.
        warm = await self.request("thread/start", self.thread_params())
        await self.request("thread/unsubscribe", {"threadId": warm["thread"]["id"]})
        agent = info.get("userAgent", "").split(" ")[0]
        log.info("app-server ready pid=%s %s model=%s mcp_off=%s", self.proc.pid, agent, warm.get("model"), self.mcp)

    async def read(self, stream):
        async for line in stream:
            await self.dispatch(line)
        self.fail_pending()

    async def drain(self, stream):
        async for line in stream:
            log.warning("app-server: %s", line.decode(errors="replace").rstrip()[:300])

    async def stop(self):
        proc = self.proc
        if proc and proc.returncode is None:
            with contextlib.suppress(OSError):
                proc.stdin.close()  # app-server exits on EOF
            try:
                await asyncio.wait_for(proc.wait(), 3)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        if proc:
            self.reader.cancel()
            self.stderr.cancel()
        self.fail_pending()

    def fail_pending(self):
        for fut in self.pending.values():
            if not fut.done():
                fut.set_exception(ConnectionError("app-server exited"))
        self.pending.clear()

    def send(self, msg):
        if not self.proc or self.proc.returncode is not None:
            raise ConnectionError("app-server not running")
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False).encode() + b"\n")

    async def dispatch(self, line):
        try:
            msg = json.loads(line)
        except ValueError:
            return log.warning("app-server: unparsable line (%d bytes)", len(line))
        if "id" in msg and "method" in msg:
            # Server-initiated request (approval, user input, ...): refuse it, or the turn waits forever.
            log.info("declined server request %s", msg["method"])
            self.send({"id": msg["id"], "error": {"code": -32601, "message": "not supported by qwen-codex"}})
        elif "id" in msg:
            fut = self.pending.pop(msg["id"], None)
            if fut and not fut.done() and "error" in msg:
                fut.set_exception(RpcError(str(msg["error"].get("message", msg["error"]))[:300]))
            elif fut and not fut.done():
                fut.set_result(msg.get("result") or {})
        else:
            method, params = msg.get("method"), msg.get("params") or {}
            if method == "account/updated":
                self.logged_in = bool(params.get("authMode"))
            elif method == "configWarning":
                log.warning("codex config warning: %s", str(params)[:300])
            try:
                await self.on_notify(method, params)
            except Exception:
                log.exception("notification handler failed for %s", method)

    async def request(self, method, params, timeout=30):
        self.next_id += 1
        rid = self.next_id
        fut = self.pending[rid] = asyncio.get_running_loop().create_future()
        try:
            self.send({"id": rid, "method": method, "params": params})
            return await asyncio.wait_for(fut, timeout)
        finally:
            self.pending.pop(rid, None)

    async def call(self, method, params, timeout=30):
        """Like request(), but waits for a (re)started server; ConnectionError if it does not come up."""
        try:
            await asyncio.wait_for(self.ready.wait(), min(timeout, 10))
        except TimeoutError:
            raise ConnectionError("app-server not ready") from None
        return await self.request(method, params, timeout)

    async def check_login(self, request=None):
        account = (await (request or self.call)("account/read", {})).get("account") or {}
        self.logged_in = bool(account.get("type"))
        plan = f"{account.get('type')} plan={account.get('planType')}" if self.logged_in else "NOT LOGGED IN"
        log.log(logging.INFO if self.logged_in else logging.ERROR, "codex account: %s", plan)
        return self.logged_in

    def thread_params(self):
        config = {
            "features": dict.fromkeys(FEATURES_OFF, False),
            "web_search": "disabled",
            # `mcp_servers: {}` keeps the user's servers; each one has to be disabled by name.
            "mcp_servers": {name: {"enabled": False} for name in self.mcp},
        }
        return {**self.thread, "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True, "config": config}

    async def new_thread(self):
        return (await self.call("thread/start", self.thread_params()))["thread"]["id"]
