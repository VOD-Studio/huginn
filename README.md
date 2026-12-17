# huginn

Huginn 支持在 Telegram 私聊和群聊里与 AI 对话，也能记录 ArkClash 用户群的消息，用 OpenAI 总结，整理成 issue 草稿，确认后建到 [VOD-Studio/ArkClash](https://github.com/VOD-Studio/ArkClash)。只有 `TELEGRAM_OWNER_ID` 指定的一个账号能使用。

名字来自奥丁的渡鸦 Huginn（思想），和 [munin](https://github.com/VOD-Studio/munin) 是一对。

## 怎么用

### AI 聊天

- 私聊直接发文字，或发送 `/chat 帮我解释一下这段代码`。转发消息仍然进收件箱，回复 issue 草稿仍然用于修改草稿。
- 群里用 `@机器人用户名 问题`、`/chat 问题` 或直接回复机器人的消息来提问。**回答在原群、原话题公开可见**。开启隐私模式时可以用 `/chat@机器人用户名 问题`。
- 私聊、每个群和每个话题各自保留最近至多 12 轮问答，超出 `HUGINN_CHUNK_CHARS` 时会丢弃最早的整轮问答。发 `/new` 清空当前对话的上下文，不会删除 Telegram 消息或清空收件箱。
- 请用指定账号本人发言。其他成员、匿名管理员和以频道身份发送的消息都无法触发 AI 聊天或重置上下文。群里的 `/disable` 只关闭群消息记录。

### 总结和 issue

- **群聊**：你本人把机器人拉进群后，它开始记录之后的消息（Telegram 不给机器人读历史记录）。别人拉它进群会自动退出。
  - `/s`：总结最近 200 条。`/s 300` 指定条数，`/s 6h`、`/s 2d` 按时间。
  - 在群里回复某条消息发 `/s`：从那条消息开始总结。结果都发到私聊，群里的命令消息会被删掉（需要管理员权限）。
  - 私聊里发 `/s` 也可以，有多个群时会让你选。群里的 `/enable`、`/disable` 开关记录。
- **转发**：把任意聊天的消息多选转发给机器人，然后发 `/s` 总结，`/clear` 清空。
- **草稿**：每个候选 issue 一条消息，可以创建、重新生成或取消。回复草稿写修改意见，机器人会照着重写。
- `/status`：查看记录中的群、收件箱和配置。

机器人需要关闭隐私模式才能看到普通群消息：在 @BotFather 里 `/setprivacy` → Disable，然后把机器人移出群再拉回来。也可以把它设成群管理员。

## 隐私

AI 聊天只把当前问题和同一对话的历史问答发给模型，不会自动读取群记录、收件箱或附件。问答会经过打码，仅在内存中保留，服务重启后清空。

仓库是公开的，所以：

- 发给模型前，发言人换成"用户1""用户2"代号，订阅链接、节点链接、公网 IP、UUID、token、邮箱、手机号等先打码（`src/huginn/redact.py`）。群名不发给模型。
- 模型被要求不在 issue 里写任何身份信息，输出后再打一遍码。
- 每个 issue 都要你点确认才会创建。
- 数据库里不存用户名，只存 Telegram 数字 ID；消息默认保留 30 天。

## 开发

```sh
cp .env.example .env   # 填好
uv sync
uv run pytest
uv run --env-file .env python scripts/try_llm.py   # 用一段假聊天试模型和提示词
uv run --env-file .env huginn                      # 本地跑（服务器上的实例要先停掉，同一个 token 只能有一个在轮询）
```

## 部署

```sh
deploy/deploy.sh xungcp
```

它会把当前 HEAD 打包传到 `/opt/huginn`，用 uv 装依赖（服务器上没有 uv 会先装好），安装并重启 systemd 服务 `huginn`。配置放在服务器的 `/etc/huginn/huginn.env`（权限 600），数据库在 `/var/lib/huginn/huginn.db`。

日志：`ssh xungcp journalctl -u huginn -f`
