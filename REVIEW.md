# 从眼镜提问到语音回传

用「打开代码助手，十七加二十五」走一遍。千问平台处理唤醒、语音识别和应用选择。仓库内第一个能看到用户问题的位置是 [首帧处理](bridge.py#L289-L291)。用户进入会话后下一句走 [UTTERANCE 分支](bridge.py#L303-L309)。两条路径汇入同一个处理函数。

```mermaid
sequenceDiagram
    participant G as G1
    participant Q as 千问平台
    participant T as localhost.run
    participant B as bridge.py
    participant C as Codex CLI
    participant O as OpenAI
    G->>Q: 唤醒并口述问题
    Q->>T: WSS /qwen + Bearer
    T->>B: SSH 隧道转发到 Unix 套接字
    B-->>Q: 鉴权通过，升级 WebSocket
    Q->>B: SESSION_INIT，首句在 rawUtterance
    B-->>Q: SESSION_READY
    Note over Q,B: 后续消息沿用同一条隧道
    alt 只说了召唤词
        B-->>Q: OUTPUT / SPEAK 固定开场白
    else 首句包含问题
        B->>C: 新建进程，stdin 写入提示词和 JSON
        C->>O: 请求推理
        O-->>C: 回答
        C-->>B: stdout 完整文本
        B-->>Q: OUTPUT / SPEAK 单个分片
    end
    Q-->>G: 合成语音并播放
    G->>Q: 追问
    Q->>B: UTTERANCE
    B-->>Q: STOP_OUTPUT
    B->>C: 新建进程，附最近四轮问答
    C->>O: 请求推理
    O-->>C: 回答
    C-->>B: stdout 完整文本
    B-->>Q: OUTPUT / SPEAK
    Q-->>G: 播放回答
```

## 按执行顺序看代码

| 步骤 | 源码 | 检查点 |
| --- | --- | --- |
| 1. 启动 | [glasses](glasses#L34-L65) | 校验 SSH 主机公钥指纹，生成随机令牌，分别启动桥接服务和两小时临时隧道。公网服务商终止 TLS，可以接触请求头和正文。 |
| 2. 入站 | [路由](bridge.py#L353-L372) · [校验](bridge.py#L159-L169) | 服务只监听私有 Unix 套接字。GET /qwen 在协议升级前校验 Bearer，失败返回 401。回传合规的 X-Request-Id。 |
| 3. 建立会话 | [connect](bridge.py#L245-L291) | 校验版本、ASR_TEXT、会话 ID 和连接代次。新连接回 CREATED，恢复回 RESUMED。相同或旧代次收到 4002，被替换的连接收到 4001。重连不重复提交首句。 |
| 4. 分流 | [handle](bridge.py#L191-L243) | 首句去掉召唤词。只有召唤词时播放固定开场白，不调用模型。后续语句会取消上一任务并发 STOP_OUTPUT。退出、停止和清空对话由本机处理。 |
| 5. 调度 | [answer 和 reserve](bridge.py#L171-L189) | 单句最多 1600 字符。全服务每分钟最多接收 10 个推理请求，共享一个推理槽位。等待槽位的时间不计入子进程超时。 |
| 6. 调用模型 | [参数](bridge.py#L22-L60) · [提示词和子进程](bridge.py#L61-L102) | 每轮以参数列表运行 codex exec。提示词和 JSON 共同写入标准输入，口述不拼成 Shell 命令。临时只读，忽略用户配置，推理强度 low。未固定模型或 service_tier，实际模型取决于 CLI 默认选择。 |
| 7. 处理结果 | [截断](bridge.py#L91-L102) · [会话](bridge.py#L105-L118) · [写历史](bridge.py#L171-L180) | 等进程结束再读取完整输出。提示词建议百字以内。超过 480 字符时保留前 470 字符并添加结束语。内存保留四轮，保存的也是截断后的文本。 |
| 8. 回传 | [send 和 speak](bridge.py#L120-L145) | 每次新建 speechId，index 为 1，hasNext 为 false。千问负责朗读。发送成功不能证明用户已听到。 |
| 9. 结束 | [清理逻辑](bridge.py#L310-L351) | 正常退出移除会话。异常断开会取消推理，保留历史供恢复。每 15 秒检查一次，清理断开超过 120 秒的会话。 |

## 复现一次信号

在仓库根目录运行以下命令。离线测试使用本地 WebSocket 服务与临时子进程，替身在临时目录记录合成输入，测试结束自动清理。不会读取登录凭据、调用模型或启动公网隧道。

```bash
.venv/bin/python -m unittest -v test_signal_path
.venv/bin/python -m unittest -v
```

- [首句、追问和长回复](test_signal_path.py#L59-L99) 覆盖真实管道读写，逐项断言 CLI 输入、历史和回传内容。
- [协议与故障测试](test_bridge.py#L46-L113) 覆盖鉴权失败、代次冲突、恢复、非法会话、退出和打断。
- [真实 CLI 检查](check.py#L13-L67) 需要运行中的服务，调用两次模型。它断言握手和退出状态，打印回答供人工核对。预期依次是七十三、七十五、再见。公共地址测试会经过隧道。
- [备用 HTTP 接口](skill.py#L52-L83) 只有以 `--skill` 启动才启用。G1 的 WebSocket 问答不经过此文件。

## 审阅时需要注意的边界

- [身份检查](bridge.py#L266-L278) 只对同一 sessionId 的重连核对身份，没有限定首连设备。令牌泄露会让其他人消耗模型额度。
- [错误处理](bridge.py#L82-L102) 丢弃 CLI 标准错误，避免直接记录对话，但难以区分登录失败、网络故障和用量限制。进程超时后终止进程组。
- [指令入口](bridge.py#L208-L243) 在检查新问题长度和频率前就取消上一任务。误识别和超长输入也能打断回答。
- [消息循环](bridge.py#L292-L309) 仅处理文字和致命错误。没有调用相机、接收照片或执行电脑操作的流程。
- 千问控制台的 Agent 描述、会话模式和真机绑定见 [部署步骤](README.md#首选方式)。厂商侧的语音识别、模型服务内部实现以及语音合成不在仓库内。参阅[千问消息协议](https://device.qianwen.com/docs/qwen/6897684)。
