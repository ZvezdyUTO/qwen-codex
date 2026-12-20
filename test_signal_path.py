"""Drive actual WebSocket and subprocess I/O with a local stand-in for the model."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

import bridge

# Exercise the real subprocess boundary without credentials, a tunnel or an API call.
STUB = """
import json
import sys
from pathlib import Path

raw = sys.stdin.read()
with Path("calls.jsonl").open("a") as f:
    print(json.dumps({"stdin": raw, "argv": sys.argv[1:]}), file=f)
print("甲" * 481 if "测试长回复" in raw else "四十二")
"""


def frame(kind, **payload):
    return {"specVersion": "1.0", "sessionId": "demo", "type": kind, "payload": payload}


class TestSignalPath(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = Path(tmp.name)
        work = state / "work"
        work.mkdir()
        self.calls = work / "calls.jsonl"
        self.enterContext(patch.object(bridge, "STATE", state))
        # Preserve all original CLI arguments, replacing only the executable.
        command = [sys.executable, "-c", STUB, *bridge.COMMAND[1:]]
        self.enterContext(patch.object(bridge, "COMMAND", command))
        self.client = TestClient(TestServer(bridge.Bridge("x" * 40).app()))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.ws = await self.client.ws_connect(
            "/qwen", headers={"Authorization": "Bearer " + "x" * 40}
        )
        self.addAsyncCleanup(self.ws.close)

    async def output(self, expected_type):
        reply = await self.ws.receive_json(timeout=5)
        self.assertEqual(reply["type"], "OUTPUT")
        self.assertEqual(reply["sessionId"], "demo")
        (action,) = reply["payload"]["actions"]
        self.assertEqual(action["type"], expected_type)
        return action["payload"]

    async def test_real_pipe_and_followup(self):
        await self.ws.send_json(
            frame(
                "SESSION_INIT",
                inputMode="ASR_TEXT",
                connectionEpoch=1,
                entryContext={
                    "source": "VOICE_SKILL",
                    "rawUtterance": "打开代码助手，十七加二十五",
                },
            )
        )
        self.assertEqual(
            await self.ws.receive_json(timeout=5),
            frame("SESSION_READY", mode="CREATED", connectionEpoch=1),
        )
        first = await self.output("SPEAK")
        self.assertEqual(first["text"], "四十二")
        self.assertFalse(first["hasNext"])

        await self.ws.send_json(frame("UTTERANCE", text="测试长回复"))
        await self.output("STOP_OUTPUT")
        second = await self.output("SPEAK")
        self.assertNotEqual(second["speechId"], first["speechId"])
        self.assertEqual(second["text"], "甲" * 470 + "。先说到这里。")

        calls = [json.loads(line) for line in self.calls.read_text().splitlines()]
        self.assertEqual(len(calls), 2)
        for call in calls:
            self.assertEqual(call["argv"], bridge.COMMAND[3:])
            self.assertTrue(call["stdin"].startswith(bridge.PROMPT))
            self.assertNotIn("x" * 40, call["stdin"])
        messages = [json.loads(c["stdin"].removeprefix(bridge.PROMPT)) for c in calls]
        self.assertEqual(messages[0], {"history": [], "question": "十七加二十五"})
        self.assertEqual(
            messages[1],
            {
                "history": [{"user": "十七加二十五", "answer": "四十二"}],
                "question": "测试长回复",
            },
        )
