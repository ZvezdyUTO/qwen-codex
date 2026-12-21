# 千问眼镜调用本机 Codex

目标口令是按平常方式唤醒眼镜，再说「打开代码助手」或「召唤 Codex，解释一下什么是递归」。实际召回效果取决于千问平台、设备固件和真机绑定。没有修改硬件唤醒词。

从 [一次提问的完整路径](REVIEW.md) 开始审阅。当前实现面向 G1 的开发者模式，千问负责识别语音和播报，个人电脑运行桥接服务与 Codex CLI，OpenAI 执行推理。

## 本机准备

测试环境为 Ubuntu、Python 3.14、Codex CLI 0.178.0、用户级 systemd 和 OpenSSH。启动脚本依赖 curl、ssh-keyscan、ssh-keygen 和 journalctl。桥接服务调用 `~/.local/bin/codex`，需要在这台电脑上完成 Codex 登录。若安装在其他位置，请先调整 [命令路径](bridge.py#L23)。

```bash
uv venv --python 3.14
uv pip install -r requirements.txt
.venv/bin/python -m unittest -v
```

只有运行 `./glasses start` 才会开启临时公网隧道。先阅读下方的数据说明。已有千问应用时，在原应用更新地址和令牌即可。要恢复眼镜正式环境，可在[设备管理](https://device.qianwen.com/aistudio/device-manage)关闭开发者模式。

## 测试与停用

以下命令在仓库根目录运行。

| 命令 | 作用 |
| --- | --- |
| `./glasses status` | 查看本机进程和最近一次隧道地址。 |
| `./glasses stop` | 立即停止隧道及眼镜服务。 |
| `./glasses start` | 启动最多两小时的测试，新建地址和令牌。不会设置开机自启。 |
| `./glasses test` | 用真实 Codex 测试本机握手、问答、追问和退出。 |
| `./glasses test --public` | 模拟云端访问当前 WSS 地址，调用两次真实 Codex。 |
| `.venv/bin/python -m unittest -v` | 离线协议测试，不消耗 Codex 额度。 |

临时测试使用 [localhost.run](https://localhost.run/docs/faq) 的 SSH 反向隧道，固定校验 [SSH 主机密钥](https://localhost.run/docs/security)，只转发私有 Unix 套接字。该服务终止 TLS，能接触 Bearer 令牌及对话文本。免费地址可能轮换、限速或中断。只供临时测试，别发布到技能广场。关闭后移除控制台的测试绑定和失效配置。重新启动后地址和令牌都要更新。电脑须联网且未休眠。

## 首选方式

1. 在[技能平台](https://device.qianwen.com/aistudio/skill-dev)完成本人认证。按[设备与固件要求](https://device.qianwen.com/docs/qwen/6909016)确认支持自定义 Agent。在设备管理中绑定眼镜。
2. 进入应用 → 创建应用 → 创建 Agent。名称可填「代码助手」。描述可填「用户说打开代码助手、召唤 Codex 或问一下本机 Codex 时，连接个人电脑上的 Codex，回答本人提出的文字问题，支持连续追问。」
3. 按[接入指南](https://device.qianwen.com/docs/qwen/6897682)选择自定义接入、ASR 文本、Bearer。填入 `./glasses status` 显示的完整 WSS 地址。令牌存放在 `~/.local/state/qwen-codex/token`，只填入官方控制台的令牌栏，无需添加 Bearer 前缀。不开放拍照、定位或其他设备能力。
4. 做连通性测试，创建后在编辑页选择[真机测试](https://device.qianwen.com/docs/qwen/6681505)并启用开发者模式。先问「记住七十三」，再问「刚才的数字加二」。说「停止」打断，说「清空对话」清除本次上下文，说「退出」断开。仅限本人真机调试。

## 仅能创建 Skill 时

[API 工具限时三秒](https://device.qianwen.com/docs/qwen/6683675)，此方式分成提问和查询结果两步。运行 `./glasses stop` 后运行 `./glasses start --skill`。按[插件工具接入](https://device.qianwen.com/docs/qwen/6679330)新建 OpenAPI 插件，使用新地址的 HTTPS 域名，不含 /qwen，认证选 Bearer。新建工具 ask_codex，POST /ask，JSON 请求体三个字符串参数。

| 参数 | 来源 |
| --- | --- |
| user_id | 必填，系统上下文的用户千问 ID，不能由模型填写。 |
| action | 必填，模型抽取。提问为 ask，查结果为 status。 |
| question | 模型抽取，原问题。仅查询时可省略。 |

响应是包含 status 和 text 两个字符串的对象。运行 `.venv/bin/python -m zipfile -c local-codex.zip local-codex` 生成上传包。导入 local-codex.zip 后，在 SKILL.md 编辑器里用 @ 将两处 PLUGIN.ask_codex 替换为实际工具引用，调试通过后进行真机测试。同一账号按最近一次提问保留约五分钟，勿分享此插件。备用接口默认关闭。

## 数据与权限

[协议](https://device.qianwen.com/docs/qwen/6897684)只接收千问转写的文字，不向此电脑传音视频。独立的本机 Codex CLI 使用已有登录，仍需调用 OpenAI 在线服务。使用临时只读会话，禁用 Shell、插件、应用、网页搜索、记忆和电脑操作。没有续接桌面聊天。桥接服务在内存保留最近四轮问答，不把口述写进命令行或访问日志。平台、隧道与模型服务各自处理传输的数据，请勿口述密码或敏感信息。

只允许一个推理任务同时执行，每分钟最多十次。任何持有令牌的人都可以消耗 Codex 额度。出错可运行 `journalctl --user -u qwen-glasses -n 20`。测试结束后用 `./glasses stop` 关闭。

## G1 排查

- 若没进入代码助手，先确认千问 AI 穿戴 App 与当前 G1 已连接，检查眼镜固件。千问自定义 Agent 概览列出的 G1 最低固件是 `1.13.0-RS-20261207.1945`。确认支持后，唤醒并说完整的「打开代码助手」。
- 若进入后无声，先运行 `./glasses status` 确认服务和地址。在本机运行下方命令，仅查看连接状态和错误类型，再对眼镜发起新会话。看到 ASR connected 表示本机已收到会话，平台预览调试也会产生同类记录。
- 若临时地址失效，可重新启动临时测试并更新控制台配置。免费隧道可能延迟，语音反馈可能需要几秒。真机不依赖本机浏览器持续打开。

```bash
journalctl --user -u qwen-glasses -f -o cat | grep --line-buffered -E 'ASR connected|Codex error'
```
