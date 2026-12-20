import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import WSMsgType, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer

import bridge

TOKEN = "k" * 36
FAKE = [sys.executable, str(Path(__file__).with_name("fake_app_server.py"))]


def event(kind, sid="test", **payload):
    return bridge.frame(sid, kind, payload)


class Base(unittest.IsolatedAsyncioTestCase):
    account = "chatgpt"

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name) / "rpc.jsonl"
        self.enterContext(patch.dict(os.environ, FAKE_LOG=str(self.log), FAKE_ACCOUNT=self.account))
        self.enterContext(patch.object(bridge, "STATE", Path(tmp.name)))
        # Playback "ends" as soon as it is sent, unless a test slows it down.
        self.enterContext(patch.object(bridge, "CHARS_PER_SEC", 1e6))
        self.bridge = bridge.Bridge(TOKEN, cmd=FAKE, backoff=0.05)
        self.client = TestClient(TestServer(self.bridge.app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        await asyncio.wait_for(self.bridge.codex.ready.wait(), 5)

    async def connect(self, epoch=1, raw="打开代码助手", mode="ASR_TEXT"):
        ws = await self.client.ws_connect("/qwen", headers={"Authorization": "Bearer " + TOKEN})
        entry = {"source": "VOICE_SKILL", "rawUtterance": raw}
        await ws.send_json(event("SESSION_INIT", inputMode=mode, connectionEpoch=epoch, entryContext=entry))
        return ws

    async def open(self, epoch=1, raw="打开代码助手"):
        ws = await self.connect(epoch, raw)
        ready = await ws.receive_json(timeout=5)
        mode = "RESUMED" if epoch > 1 else "CREATED"
        self.assertEqual(ready, event("SESSION_READY", mode=mode, connectionEpoch=epoch))
        return ws

    async def action(self, ws):
        data = await ws.receive_json(timeout=5)
        self.assertEqual(data["type"], "OUTPUT")
        ((kind, payload),) = [(a["type"], a["payload"]) for a in data["payload"]["actions"]]
        return kind, payload

    async def answer(self, ws):
        """One whole answer: SPEAKs sharing a speechId, index 1..n, only the last one hasNext=false."""
        parts = []
        while not parts or parts[-1]["hasNext"]:
            kind, payload = await self.action(ws)
            self.assertEqual(kind, "SPEAK", payload)
            parts.append(payload)
        self.assertEqual({p["speechId"] for p in parts}, {parts[0]["speechId"]})
        self.assertEqual([p["index"] for p in parts], list(range(1, len(parts) + 1)))
        return [p["text"] for p in parts]

    async def ask(self, ws, text):
        await ws.send_json(event("UTTERANCE", text=text))
        return await self.answer(ws)

    def calls(self, method):
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [m.get("params") for m in map(json.loads, lines) if m.get("method") == method]

    def sent(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    async def until(self, condition):
        for _ in range(250):
            if condition():
                return
            await asyncio.sleep(0.02)
        self.fail("condition not reached")


class TestBridge(Base):
    async def test_auth_handshake_and_invalid_session(self):
        with self.assertRaises(WSServerHandshakeError) as e:
            await self.client.ws_connect("/qwen", headers={"X-Request-Id": "abc", "Authorization": "Bearer bad"})
        self.assertEqual((e.exception.status, e.exception.headers["X-Request-Id"]), (401, "abc"))
        (init,) = self.calls("initialize")
        self.assertEqual((init["clientInfo"]["name"], init["capabilities"]), ("qwen-codex", None))
        self.assertEqual(len(self.calls("initialized")), 1)
        for opts in ({"epoch": 4}, {"mode": "AUDIO"}):  # unknown session resuming, wrong input mode
            bad = await self.connect(**opts)
            self.assertTrue((await bad.receive_json(timeout=5))["payload"]["fatal"])
            self.assertEqual((await bad.receive(timeout=5)).type, WSMsgType.CLOSE)
            self.assertEqual(bad.close_code, 1002)
        ws = await self.open()
        self.assertEqual(await self.answer(ws), ["我在，已经连到电脑。想问什么？"])

    async def test_streaming_chunks_thread_params_and_server_request(self):
        ws = await self.open(raw="打开代码助手，审批之后回答")
        self.assertEqual(
            await self.answer(ws),
            ["好。这是本线程第1轮，上一句是无。", "第二句比较长一些，用来测试切分！最后一句"],
        )
        warm, start = self.calls("thread/start")
        self.assertEqual(warm, start)
        self.assertEqual(
            {k: start[k] for k in ("model", "sandbox", "approvalPolicy", "ephemeral", "baseInstructions")},
            {"model": bridge.MODEL, "sandbox": "read-only", "approvalPolicy": "never", "ephemeral": True,
             "baseInstructions": bridge.PROMPT},
        )  # fmt: skip
        self.assertEqual(start["config"]["mcp_servers"], {"notion": {"enabled": False}})
        self.assertEqual(start["config"]["web_search"], "disabled")
        self.assertFalse(any(start["config"]["features"][k] for k in ("hooks", "apps", "plugins", "memories")))
        (turn,) = self.calls("turn/start")
        self.assertEqual(turn["input"], [{"type": "text", "text": "审批之后回答", "text_elements": []}])
        self.assertEqual(turn["effort"], "low")
        (reply,) = [m for m in self.sent() if m.get("id") == "srv-1"]
        self.assertEqual(reply["error"]["code"], -32601)

    async def test_context_clear_and_exit(self):
        ws = await self.open()
        await self.answer(ws)
        self.assertIn("第1轮，上一句是无", (await self.ask(ws, "第一问"))[0])
        self.assertIn("第2轮，上一句是第一问", (await self.ask(ws, "第二问"))[0])  # also: no STOP_OUTPUT when idle
        self.assertEqual(await self.ask(ws, "清空对话。"), ["已清空本次对话。"])
        self.assertIn("第1轮，上一句是无", (await self.ask(ws, "第三问"))[0])
        self.assertEqual(len(self.calls("thread/start")), 3)  # warm-up + two session threads
        self.assertEqual(await self.ask(ws, "退出"), ["好，再见。"])
        self.assertEqual((await ws.receive(timeout=5)).type, WSMsgType.CLOSE)
        self.assertEqual(ws.close_code, 1000)
        await self.until(lambda: len(self.calls("thread/unsubscribe")) == 3)
        self.assertEqual(self.bridge.sessions, {})

    async def test_barge_in_interrupts_and_answers_new_question(self):
        ws = await self.open(raw="打开代码助手，慢慢讲")
        kind, first = await self.action(ws)
        self.assertEqual((kind, first["hasNext"]), ("SPEAK", True))
        await ws.send_json(event("UTTERANCE", text="换个问题"))
        while (kind := await self.action(ws))[0] == "SPEAK":
            pass
        self.assertEqual(kind, ("STOP_OUTPUT", {"scope": "SPEAK", "reason": "BARGE_IN"}))
        await self.until(lambda: self.calls("turn/interrupt"))
        old_turn = self.calls("turn/start")[0]
        self.assertEqual(self.calls("turn/interrupt")[0]["threadId"], old_turn["threadId"])
        parts = await self.answer(ws)
        self.assertIn("第2轮，上一句是慢慢讲", parts[0])

    async def test_stop_command(self):
        ws = await self.open(raw="打开代码助手，慢慢讲")
        await self.action(ws)
        await ws.send_json(event("UTTERANCE", text="停止"))
        while (kind := await self.action(ws))[0] == "SPEAK":
            pass
        self.assertEqual(kind[0], "STOP_OUTPUT")
        await ws.send_json(event("UTTERANCE", text="停"))  # old turn still winding down: nothing more to stop
        with self.assertRaises(TimeoutError):  # and the muted answer never speaks again
            await ws.receive_json(timeout=0.6)
        self.assertEqual(len(self.calls("turn/interrupt")), 1)
        self.assertEqual(len(self.calls("turn/start")), 1)

    async def test_stop_output_only_while_playing(self):
        ws = await self.open()
        await self.answer(ws)
        with patch.object(bridge, "CHARS_PER_SEC", 1):  # this answer is "still playing"
            await self.ask(ws, "问一个")
        await ws.send_json(event("UTTERANCE", text="停"))
        self.assertEqual((await self.action(ws))[0], "STOP_OUTPUT")
        await ws.send_json(event("UTTERANCE", text="停"))  # nothing playing now: no second STOP_OUTPUT
        with self.assertRaises(TimeoutError):
            await ws.receive_json(timeout=0.3)
        self.assertEqual(self.calls("turn/interrupt"), [])

    async def test_length_cap(self):
        with patch.object(bridge, "MAX_SPEECH", 60):
            ws = await self.open(raw="打开代码助手，超长")
            parts = await self.answer(ws)
        self.assertTrue(parts[-1].endswith("内容太长，先说到这里。"))
        self.assertLess(sum(map(len, parts)), 120)
        await self.until(lambda: self.calls("turn/interrupt"))

    async def test_quota_and_login_errors(self):
        ws = await self.open()
        await self.answer(ws)
        self.assertEqual(await self.ask(ws, "额度"), [bridge.SORRY["usageLimitExceeded"]])
        self.assertEqual(await self.ask(ws, "登录"), [bridge.SORRY["unauthorized"]])

    async def test_resume_keeps_thread(self):
        ws = await self.open()
        await self.answer(ws)
        await self.ask(ws, "记住七十三")
        await ws.close(code=4000)  # not a clean exit: session and thread stay for RESUMED
        await self.until(lambda: self.bridge.sessions["test"].ws is None)
        ws2 = await self.open(epoch=2, raw="不会再处理这句")
        self.assertIn("第2轮，上一句是记住七十三", (await self.ask(ws2, "刚才的数字"))[0])
        ws3 = await self.open(epoch=3)
        await ws2.receive(timeout=5)
        self.assertEqual(ws2.close_code, 4001)
        duplicate = await self.connect(epoch=3)
        await duplicate.receive(timeout=5)
        self.assertEqual(duplicate.close_code, 4002)
        self.assertEqual(len(self.calls("thread/start")), 2)
        await ws3.close()

    async def test_app_server_crash_restarts(self):
        ws = await self.open()
        await self.answer(ws)
        await self.ask(ws, "先问一句")
        self.assertEqual(await self.ask(ws, "崩溃吧"), [bridge.SORRY["other"]])
        self.assertIn("第1轮，上一句是无", (await self.ask(ws, "再问"))[0])  # new app-server, new thread
        self.assertEqual(len(self.calls("initialize")), 2)


class TestLoggedOut(Base):
    account = "none"

    async def test_not_logged_in(self):
        ws = await self.open(raw="打开代码助手，你好吗")
        self.assertEqual(await self.answer(ws), [bridge.SORRY["unauthorized"]])
        self.assertEqual(self.calls("turn/start"), [])


class TestSpeech(unittest.IsolatedAsyncioTestCase):
    async def test_merge_short_sentences_and_strip_markdown(self):
        class Sink:
            speak_until = gen = 0
            out = []

            async def output(self, action, **p):
                self.out.append((p["text"], p["hasNext"]))

        sink = Sink()
        speech = bridge.Speech(sink)
        for delta in ["嗯。", "好的。第一句完整的", "话在这里。\n- **重点**：别忘了"]:
            await speech.feed(delta)
        self.assertEqual(sink.out, [])  # a finished chunk is held until the next one exists
        for delta in ["带伞；短", "。"]:
            await speech.feed(delta)
        self.assertEqual(sink.out, [("嗯。好的。第一句完整的话在这里。", True)])
        await speech.finish()
        self.assertEqual(sink.out, [("嗯。好的。第一句完整的话在这里。", True), ("重点：别忘了带伞；短。", False)])


if __name__ == "__main__":
    unittest.main()
