"""Smoke test a running bridge with real Codex (4 turns). Usage: python check.py [ws://127.0.0.1:8765/qwen]"""

import asyncio
import secrets
import sys
import time

import aiohttp

import bridge

SID = secrets.token_hex(8)


def event(kind, **payload):
    return bridge.frame(SID, kind, payload)


async def speech(ws, t0, stop_after_first=False):
    """Print one answer as it streams; returns its text. Optionally barge in with 停止 after the first chunk."""
    parts = []
    while True:
        msg = await ws.receive_json(timeout=90)
        for action in msg["payload"].get("actions", []):
            p = action["payload"]
            print(f"  {time.monotonic() - t0:5.2f}s {action['type']} {p.get('index', '')} {p.get('text', p)}")
            if action["type"] == "STOP_OUTPUT" and not stop_after_first:
                continue  # we spoke while the previous answer was still playing: expected barge-in
            if action["type"] == "STOP_OUTPUT":
                try:  # the interrupted answer must stay silent
                    extra = await ws.receive_json(timeout=2)
                    raise SystemExit(f"FAIL: output after STOP_OUTPUT: {extra}")
                except TimeoutError:
                    return "".join(parts)
            parts.append(p["text"])
            if not p["hasNext"] and not stop_after_first:
                return "".join(parts)
            if stop_after_first and len(parts) == 1:
                await ws.send_json(event("UTTERANCE", text="停止"))


async def main(url):
    async with aiohttp.ClientSession() as http:
        rid = secrets.token_hex(6)
        try:
            await http.ws_connect(url, headers={"X-Request-Id": rid})
            raise SystemExit("FAIL: unauthenticated socket accepted")
        except aiohttp.WSServerHandshakeError as e:
            assert e.status == 401 and e.headers.get("X-Request-Id") == rid, e.status
        print("401 without token: OK")
        token = (bridge.STATE / "token").read_text().strip()
        async with http.ws_connect(url, headers={"Authorization": "Bearer " + token}) as ws:
            t0 = time.monotonic()
            entry = {"source": "VOICE_SKILL", "rawUtterance": "打开代码助手，记住数字七十三，只回答好的。"}
            await ws.send_json(event("SESSION_INIT", connectionEpoch=1, inputMode="ASR_TEXT", entryContext=entry))
            assert (await ws.receive_json(timeout=10))["payload"]["mode"] == "CREATED"
            print("SESSION_READY: OK\n> 记住数字七十三")
            await speech(ws, t0)
            for text, stop in (("刚才那个数字加二是多少？", False), ("用五句话介绍一下杭州。", True),
                               ("清空对话", False), ("我刚才让你记住的数字是多少？", False)):  # fmt: skip
                print(f"> {text}" + ("（第一句后说「停止」）" if stop else ""))
                t0 = time.monotonic()
                await ws.send_json(event("UTTERANCE", text=text))
                await speech(ws, t0, stop)
            await ws.send_json(event("UTTERANCE", text="退出"))
            print("> 退出")
            await speech(ws, time.monotonic())
            await ws.receive(timeout=5)
            assert ws.close_code == 1000, ws.close_code
            print("close 1000: OK")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else f"ws://{bridge.LISTEN}/qwen"))
