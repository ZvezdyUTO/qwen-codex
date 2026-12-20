"""Optional fallback for accounts limited to the HTTP Skill editor."""

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field

from aiohttp import web

LIMIT = 1600


@dataclass
class Job:
    question: str
    history: deque
    started: float = field(default_factory=time.monotonic)
    result: str = ""
    task: asyncio.Task | None = None

    def reply(self):
        if self.result:
            return response("done", self.result)
        return response("pending", "本机正在回答。稍后请说，查询代码助手结果。")


def response(status, text):
    return web.json_response(
        {"status": status, "text": text}, headers={"Cache-Control": "no-store"}
    )


class Skill:
    def __init__(self, agent):
        self.jobs = {}
        self.agent = agent

    async def compute(self, job):
        try:
            async with self.agent.slot:
                job.result = await self.agent.ask(job.history, job.question)
            job.history.append({"user": job.question, "answer": job.result})
        except (RuntimeError, OSError, UnicodeError):
            job.result = "电脑上的 Codex 暂时没有响应，请稍后重试。"

    def expire(self):
        for k, job in list(self.jobs.items()):
            if time.monotonic() - job.started > 300:
                job.task.cancel()
                del self.jobs[k]

    async def post(self, request):
        try:
            data = await request.json()
            uid = data["user_id"]
            action = data["action"]
            question = data.get("question") or ""
            if (
                not isinstance(uid, str)
                or not 1 <= len(uid.strip()) <= 256
                or not isinstance(question, str)
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError, web.HTTPBadRequest):
            raise web.HTTPBadRequest()
        self.expire()
        job = self.jobs.get(uid)
        if action == "status":
            return job.reply() if job else response("empty", "五分钟内没有提问。")
        if action != "ask" or not 1 <= len(question.strip()) <= LIMIT:
            return response("invalid", "请说一个简短的问题。")
        if job and (
            not job.task.done()
            or (job.question == question and time.monotonic() - job.started < 30)
        ):
            return job.reply()
        if len(self.jobs) >= 20 and not job:
            return response("busy", "请稍后再试。")
        if not self.agent.reserve():
            return response("busy", "请求太频繁，请稍后再试。")
        job = self.jobs[uid] = Job(question, job.history if job else deque(maxlen=4))
        job.task = asyncio.create_task(self.compute(job))
        return job.reply()
