"""Stand-in for `codex app-server` in tests: same stdio JSON-RPC shape, scripted by the question text.

Every client message is appended to $FAKE_LOG. Questions containing:
  慢 -> endless slow stream (for barge-in)   超长 -> fast endless stream (length cap)
  额度 / 登录 -> turn fails with usageLimitExceeded / unauthorized
  审批 -> server-initiated approval request first; streams only after the client answers it
  崩溃 -> the process exits mid-turn
anything else -> a few sentences that quote the thread's turn number and previous question.
"""

import asyncio
import json
import os
import sys

LOG = os.environ.get("FAKE_LOG")
threads, streams, waiting = {}, {}, {}
count = 0


def out(msg):
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def note(method, params=None, **kw):
    out({"method": method, "params": params or kw})


def next_id(prefix):
    global count
    count += 1
    return f"{prefix}-{count}"


async def turn(thread, tid, text):
    history = threads[thread]
    history.append(text)
    note("turn/started", threadId=thread, turn={"id": tid, "status": "inProgress"})
    if "崩溃" in text:
        os._exit(3)
    for word, info in (("额度", "usageLimitExceeded"), ("登录", {"httpConnectionFailed": {"httpStatusCode": 401}})):
        if word in text:
            error = {"message": "x", "codexErrorInfo": info, "additionalDetails": None}
            note("error", error=error, willRetry=False, threadId=thread, turnId=tid)
            return note("turn/completed", threadId=thread, turn={"id": tid, "status": "failed", "error": error})
    if "审批" in text:
        reply = waiting["srv-1"] = asyncio.get_running_loop().create_future()
        out({"id": "srv-1", "method": "item/commandExecution/requestApproval", "params": {"threadId": thread}})
        await reply
    if "慢" in text or "超长" in text:
        pieces = (f"第{i}句慢慢说的内容。" for i in range(10**6))
    else:
        prev = history[-2] if len(history) > 1 else "无"
        answer = f"好。这是本线程第{len(history)}轮，上一句是{prev}。**第二句**比较长一些，用来测试切分！\n最后一句"
        pieces = (answer[i : i + 3] for i in range(0, len(answer), 3))
    item = {"type": "agentMessage", "id": "item-1", "text": ""}
    note("item/started", threadId=thread, turnId=tid, item=item)
    for piece in pieces:
        note("item/agentMessage/delta", threadId=thread, turnId=tid, itemId="item-1", delta=piece)
        await asyncio.sleep(0.2 if "慢" in text else 0)
    note("item/completed", threadId=thread, turnId=tid, item=item)
    note("turn/completed", threadId=thread, turn={"id": tid, "status": "completed", "error": None})


async def main():
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        msg = json.loads(line)
        if LOG:
            with open(LOG, "a") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
        method, p, rid = msg.get("method"), msg.get("params") or {}, msg.get("id")
        if method is None:  # response to our server-initiated request
            waiting.pop(rid).set_result(msg)
            continue
        result = {}
        if method == "initialize":
            result = {"userAgent": "fake/0.0.0"}
        elif method == "account/read":
            account = None if os.environ.get("FAKE_ACCOUNT") == "none" else {"type": "chatgpt", "planType": "plus"}
            result = {"account": account}
        elif method == "config/read":
            result = {"config": {"mcp_servers": {"notion": {"command": "notion-mcp", "enabled": True}}}}
        elif method == "thread/start":
            thread = next_id("thr")
            threads[thread] = []
            result = {"thread": {"id": thread}, "model": p.get("model")}
        elif method == "turn/start":
            tid = next_id("turn")
            text = p["input"][0]["text"]
            streams[tid] = asyncio.create_task(turn(p["threadId"], tid, text))
            result = {"turn": {"id": tid, "status": "inProgress"}}
        elif method == "turn/interrupt":
            task = streams.get(p["turnId"])
            if task and not task.done():
                task.cancel()  # like the real server, the turn winds down a little after the reply
                done = {"id": p["turnId"], "status": "interrupted", "error": None}
                loop.call_later(0.3, note, "turn/completed", {"threadId": p["threadId"], "turn": done})
        if rid is not None and method != "initialized":
            out({"id": rid, "result": result})


asyncio.run(main())
