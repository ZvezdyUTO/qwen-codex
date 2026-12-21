import asyncio
import unittest
from unittest.mock import AsyncMock

from aiohttp import WSMsgType, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

from bridge import Bridge


def event(kind, **payload):
    return {"type": kind, "sessionId": "test", "specVersion": "1.0", "payload": payload}


class TestAgent(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ask = AsyncMock(return_value="收到")
        self.agent = Bridge("k" * 36, self.ask)
        self.client = TestClient(TestServer(self.agent.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def open(self, epoch=1, raw="打开代码助手", mode="ASR_TEXT"):
        ws = await self.client.ws_connect(
            "/qwen",
            headers={"Authorization": "Bearer " + "k" * 36, "X-Request-Id": "test123"},
        )
        self.assertEqual(ws._response.headers["X-Request-Id"], "test123")
        await ws.send_json(
            event(
                "SESSION_INIT",
                inputMode=mode,
                connectionEpoch=epoch,
                entryContext={"source": "VOICE_SKILL", "rawUtterance": raw},
            )
        )
        return ws

    async def action(self, ws, name):
        data = await ws.receive_json(timeout=2)
        self.assertEqual(data["type"], "OUTPUT")
        action = data["payload"]["actions"][0]
        self.assertEqual(action["type"], name)
        return action["payload"]

    async def test_auth(self):
        with self.assertRaises(WSServerHandshakeError) as e:
            await self.client.ws_connect(
                "/qwen", headers={"X-Request-Id": "abc", "Authorization": "Bearer bad"}
            )
        self.assertEqual(e.exception.status, 401)
        self.assertEqual(e.exception.headers["X-Request-Id"], "abc")

    async def test_entry_resume(self):
        ws = await self.open(raw="召唤 Codex，解释一下编译")
        self.assertEqual(
            await ws.receive_json(),
            event("SESSION_READY", mode="CREATED", connectionEpoch=1),
        )
        self.assertEqual((await self.action(ws, "SPEAK"))["text"], "收到")
        self.assertEqual(self.ask.call_args.args[1], "解释一下编译")
        new = await self.open(epoch=2, raw="不要重复这句")
        self.assertEqual(
            await new.receive_json(),
            event("SESSION_READY", mode="RESUMED", connectionEpoch=2),
        )
        await ws.receive(timeout=2)
        self.assertEqual(ws.close_code, 4001)
        duplicate = await self.open(epoch=2)
        await duplicate.receive(timeout=2)
        self.assertEqual(duplicate.close_code, 4002)
        self.ask.assert_awaited_once()
        await new.send_json(event("UTTERANCE", text="退出"))
        await self.action(new, "STOP_OUTPUT")
        await self.action(new, "SPEAK")
        await new.receive(timeout=2)
        self.assertEqual(new.close_code, 1000)

    async def test_invalid(self):
        for opts in ({"epoch": 4}, {"mode": "AUDIO"}):
            ws = await self.open(**opts)
            msg = await ws.receive_json()
            self.assertTrue(msg["payload"]["fatal"])
            self.assertEqual((await ws.receive()).type, WSMsgType.CLOSE)
            self.assertEqual(ws.close_code, 1002)

    async def test_interrupt(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def answer(history, question):
            if question == "等一下":
                started.set()
                try:
                    await asyncio.sleep(10)
                finally:
                    stopped.set()
            return "新的结果"

        self.agent.ask = answer
        ws = await self.open()
        await ws.receive_json()
        await self.action(ws, "SPEAK")
        await ws.send_json(event("UTTERANCE", text="等一下"))
        await self.action(ws, "STOP_OUTPUT")
        await asyncio.wait_for(started.wait(), 2)
        await ws.send_json(event("UTTERANCE", text="换个话题"))
        await self.action(ws, "STOP_OUTPUT")
        await asyncio.wait_for(stopped.wait(), 2)
        self.assertEqual((await self.action(ws, "SPEAK"))["text"], "新的结果")
        self.assertEqual(len(self.agent.sessions["test"].history), 1)
        await ws.close()


class TestSkill(unittest.IsolatedAsyncioTestCase):
    async def test_skill(self):
        import os
        from unittest.mock import patch

        ask = AsyncMock(return_value="四")
        with patch.dict(os.environ, QWEN_SKILL="1"):
            app = Bridge("s" * 40, ask).app()
        async with TestClient(TestServer(app)) as c:

            async def send(action="ask", user="one"):
                r = await c.post(
                    "/ask",
                    headers={"Authorization": "Bearer " + "s" * 40},
                    json={"user_id": user, "action": action, "question": "二加二"},
                )
                return await r.json()

            self.assertEqual((await send())["status"], "pending")
            self.assertEqual((await send("status", "two"))["status"], "empty")
            self.assertEqual((await send("status"))["text"], "四")
            await send()
            ask.assert_awaited_once()
