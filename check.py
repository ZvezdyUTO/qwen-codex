"""Send simulated Qianwen frames via local socket or current temporary WSS tunnel."""

import asyncio
import re
import secrets
import sys

import aiohttp

from bridge import SOCKET, STATE


async def check(public):
    url = "http://localhost/qwen"
    connector = aiohttp.UnixConnector(path=str(SOCKET)) if not public else None
    if public:
        host = (STATE / "host").read_text().strip()
        assert re.fullmatch(r"[a-z0-9]+\.app\.lhr\.life", host)
        url = "wss://" + host + "/qwen"
    rid = secrets.token_hex(12)
    sid = secrets.token_hex(12)
    headers = {"X-Request-Id": rid}

    def event(name, **payload):
        return {
            "specVersion": "1.0",
            "sessionId": sid,
            "type": name,
            "payload": payload,
        }

    async with aiohttp.ClientSession(connector=connector) as client:
        try:
            await client.ws_connect(url, headers=headers)
            raise AssertionError("unauthenticated socket accepted")
        except aiohttp.WSServerHandshakeError as e:
            assert e.status == 401 and e.headers.get("X-Request-Id") == rid, e.status
        print("401 OK")
        headers["Authorization"] = "Bearer " + (STATE / "token").read_text().strip()
        async with client.ws_connect(url, headers=headers) as ws:
            assert ws._response.headers.get("X-Request-Id") == rid
            await ws.send_json(
                event(
                    "SESSION_INIT",
                    connectionEpoch=1,
                    inputMode="ASR_TEXT",
                    entryContext={
                        "source": "VOICE_SKILL",
                        "rawUtterance": "打开代码助手，记住数字七十三，只回复七十三。",
                    },
                )
            )
            msg = await ws.receive_json(timeout=15)
            assert msg == event("SESSION_READY", mode="CREATED", connectionEpoch=1), msg
            print("SESSION_READY OK")
            for text in (None, "刚才的数字加二，只回答结果。", "退出"):
                if text:
                    await ws.send_json(event("UTTERANCE", text=text))
                while True:
                    msg = await ws.receive_json(timeout=80)
                    action = msg["payload"]["actions"][0]
                    if action["type"] == "SPEAK":
                        print(action["payload"]["text"])
                        break
            await ws.receive(timeout=6)
            assert ws.close_code == 1000, ws.close_code
            print("close OK")


if __name__ == "__main__":
    asyncio.run(check("--public" in sys.argv))
