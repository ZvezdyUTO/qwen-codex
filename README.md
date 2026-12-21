# qwen-codex：千问眼镜 G1 对话本机 Codex

## 是什么

千问 AI 眼镜 G1 的「自定义 Agent」（ASR_TEXT 模式）由千问云端通过 WebSocket 连到这台电脑上的 `bridge.py`。bridge 常驻一个 `codex app-server` 子进程，用本机 Codex 的 ChatGPT 账号额度回答，并逐句流式播报。不调用 OpenAI API。

- 每个眼镜会话对应一个 Codex thread，多轮上下文由 Codex 维护。连接意外断开后，会话保留 10 分钟，期间可以恢复（RESUMED）。
- 说话即可打断正在播报的回答。本地指令：「停止 / 打住 / 别说了」「清空对话 / 重新开始」（新开 thread）「退出 / 再见」。
- Codex thread 设置：只读沙箱，不弹审批，不落盘（ephemeral）。关闭 shell、MCP、hooks、apps、plugins、memories 和网页搜索，并用语音助手提示词替换默认的编程提示词。Codex 不能读写这台电脑上的文件。
- app-server 退出后自动重启（1 秒起指数退避，最长 60 秒）。日志只记连接、耗时、token 数和错误类型，不记对话内容。千问只传语音转写的文字。

| 文件 | 作用 |
| --- | --- |
| `bridge.py` | 千问 WebSocket 协议、会话、逐句切分、插话 |
| `appserver.py` | `codex app-server` 子进程与 JSON-RPC |
| `qwen-codex` / `qwen-codex.service` | 管理脚本 / 用户级 systemd unit |
| `check.py` | 对运行中的服务做真实冒烟（调用 4 次 Codex） |
| `test_bridge.py` + `fake_app_server.py` | 离线单测，不耗额度 |

## 安装

需要 Python 3.11 及以上、[uv](https://docs.astral.sh/uv/)，以及已用 ChatGPT 账号登录的 Codex CLI（`codex login`）。下面假设仓库位于 `~/qwen-codex`；放在其他位置时，要同步修改 `qwen-codex.service` 里的两处路径。

```bash
git clone https://github.com/ZvezdyUTO/qwen-codex ~/qwen-codex && cd ~/qwen-codex
uv venv --python 3.13 && uv pip install -r requirements.txt
.venv/bin/python -m unittest                        # 离线测试
systemctl --user link ~/qwen-codex/qwen-codex.service
systemctl --user enable --now qwen-codex            # 开机自启并立即启动
loginctl enable-linger "$USER"                      # 可选：不登录桌面也常驻
./qwen-codex status                                 # 看到「返回 401，正常」即在监听
.venv/bin/python check.py                           # 可选：真实冒烟，消耗 4 次 Codex 调用
```

服务默认监听 `127.0.0.1:8765`，路径 `/qwen`。公网入口由 Tailscale Funnel 转发到这里，例如 `tailscale funnel --bg 8765`。转发后，后端收到的路径必须仍然是 `/qwen`。

管理命令：`./qwen-codex start|stop|restart|status|logs|token`。配置项用环境变量设置，写在 unit 文件的 `Environment=` 里，改完执行 `systemctl --user daemon-reload` 和 `./qwen-codex restart`。

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `QWEN_CODEX_LISTEN` | `127.0.0.1:8765` | 监听地址 |
| `QWEN_CODEX_MODEL` | `gpt-6-luna` | Codex 模型，可选值见 Codex 里的 `/model` |
| `QWEN_CODEX_EFFORT` | `low` | 推理强度 |
| `QWEN_CODEX_BIN` | PATH 里的 `codex`，找不到时用 `~/.local/bin/codex` | codex 可执行文件 |

令牌保存在 `~/.local/state/qwen-codex/token`（权限 600）。只在文件不存在时生成，重启服务不会改变令牌。要换令牌，删掉这个文件再重启服务，然后到控制台更新。

## 千问控制台怎么填

1. 在[技能平台](https://device.qianwen.com/aistudio/skill-dev)完成本人认证，确认设备和固件[支持自定义 Agent](https://device.qianwen.com/docs/qwen/6909016)，并在设备管理里绑定眼镜。
2. 应用 → 创建应用 → 创建 Agent。名称可填「代码助手」。描述可填：「用户说打开代码助手、召唤 Codex 或问一下本机 Codex 时，连接个人电脑上的 Codex 回答问题，支持连续追问。」
3. 按[接入指南](https://device.qianwen.com/docs/qwen/6897682)依次选择自定义接入、ASR 文本、Bearer 鉴权：
   - 地址：`wss://<机器名>.<tailnet>.ts.net/qwen`，即 Funnel 的公网域名加上 `/qwen`。
   - 令牌：`./qwen-codex token` 输出的字符串，不要加 `Bearer ` 前缀。
   - 不开放拍照、定位等设备能力。
4. 先做连通性测试，再到[真机测试](https://device.qianwen.com/docs/qwen/6681505)里开启开发者模式。唤醒眼镜后说「打开代码助手」，再说「记住七十三」和「刚才的数字加二」，应听到七十五。

## 排错

先看日志：`./qwen-codex logs`，或 `./qwen-codex logs -n 100` 看最近 100 行。

| 现象 / 日志 | 原因和处理 |
| --- | --- |
| 眼镜说「Codex 没有登录」；日志有 `codex account: NOT LOGGED IN` 或 `kind=unauthorized` | 在这台电脑上执行 `codex login`（ChatGPT 账号），然后 `./qwen-codex restart`。 |
| 眼镜说「额度用完了」；日志有 `kind=usageLimitExceeded` | ChatGPT 订阅额度用完了，等额度恢复。 |
| 眼镜说「暂时连不上」；日志有 `codex unavailable`、`kind=httpConnectionFailed` 等 | 网络或 Codex 服务问题，稍后再试。app-server 会自动重启，看 `restarting app-server` 和 `app-server ready`。 |
| `app-server failed: FileNotFoundError` | 找不到 codex，用 `QWEN_CODEX_BIN` 指定路径。 |
| `app-server failed: RpcError ...` 提到 model | 模型名不可用，改 `QWEN_CODEX_MODEL`。 |
| 日志里一直没有 `session ... CREATED` | 千问没连到本机。`./qwen-codex status` 应显示返回 401；在外网执行 `curl -i https://<机器名>.<tailnet>.ts.net/qwen` 也应返回 401。如果返回 404 或 502，检查 Funnel 的转发目标和路径。如果带上控制台里的令牌仍返回 401，说明令牌填错了。 |
| 第一句回答要等约 3 秒 | 正常。新会话的 Codex thread 没有提示词缓存，首字约 3 秒；同一会话的后续问题约 1 秒。 |
| 回答以「内容太长，先说到这里」结尾 | 单次回答超过 3000 字，服务会自动截断。 |

离线测试：`.venv/bin/python -m unittest`。千问消息格式见[协议文档](https://device.qianwen.com/docs/qwen/6897684)。
