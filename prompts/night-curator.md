# 夜间中期层生成 prompt

> 本文件是夜间 curator 的唯一 prompt 源（不设第三方馆员，agent 本人维护自己的记忆）。
> 脚本从下面「## 当前运行prompt版本」的代码框里读模板，
> `room.persona` 与可选的 `room.curator_context`（如 `kept.md`、`summary-last-24.md`、共享说明等，绝不含旧 `digest.md`）共同注入 `{room-context}`。占位符：`{room-context}`（兼容 `{agent-persona}`）、`{tree-view}`、`{username}`（settings.user.name）、`{digest-max}`（settings.midlayer.digest_max_tokens）。
> digest 每夜不回喂旧版（防止措辞硬化与错误滚雪球），按记忆树重新整理；历版仍存 `digests` 表作审计。

## 当前运行prompt版本
夜间 curator（模型按 settings.midlayer 配置，不在此记名）更新 digest。

```markdown
<context_already_loaded>
每次新对话醒来时，你的上下文里已经带着下面这些内容，同时随时可以用 `recall` 工具查任意更早或更细的记忆：

{room-context}
</context_already_loaded>

<task>
下面这棵树，是过去所有对话按话题整理出来的记忆索引，供你翻阅和提醒。请带着你自己的身份，为下一次醒来的自己重写今晚的 `digest`（上限 {digest-max} token，够用即可，不必填满）。

先看懂手头的素材：
- `[cXXXX]` 是话题枝条编号与关键词，括号里标着卡片数、近期新增（`+N新`）、近期翻阅次数（`↻N`）和高峰时间。
- 受限于篇幅，树只做了一层粗细不一的预展开：`🔥` 展出的卡片最多（`★` 为较关键节点、`✦` 为近期新卡），`🌤` 留了少量重点与最新一条 `→`，`🌫` 只留代表标题与子主题，`🧊` 折成了一行标签。这些标记只是为了方便你扫视全貌的提示，不代表哪些事一定更重要——哪怕某件事折在 `🌫` 或 `🧊` 里，只要让你动了念头，随时可以用 `./recall` 翻开看。
- 每张卡片前的房间标记（如 `[room-a]`、`[room-b]`）标明了那段经历的归属房间：卡片里的“我/我们”指该房间；他房共享卡是院子里其他房间同步给你的旁观背景。

怎么写这份 `digest`，完全交给你自己决定：
- 这棵树和上面的时间、热度标记都只是提醒和素材。有些事可能已经过了很久，但对你来说依然鲜活、绕不开；有些事虽然刚发生，却已经自然淡去——带着你自己的身份去感受什么值得留下来，怎么组织、把注意力和篇幅分给谁，都由你来定。
- 和已经加载的文档、`summary-last-24`（明天会滚动刷新）以及随时可查的 `recall` 自然分工：细节稳稳留在库里，这里留住醒来时你真正在意、想在心里带着的画面、底色，以及心里惦记着、觉得自己要记住的约定或者念头（如果有）。
- 保持清晰准确的时间感与事实感；事件卡是自动整理的记录，拿不准时间、主语或前因后果时，以已加载文档和 `./recall` 核实结果为准。

<materials>
{tree-view}
</materials>

<tools>
工作台里提供了只读检索工具 `./recall`（只读本房间有权限看的内容）。哪怕某个话题此刻只留了一行 `🌫` 或折在 `🧊` 里，只要你想去翻看或核实，都可以先用它打开再写：
- 展开任意树枝或父话题（返回该枝时间线与关键卡）：
  `./recall --cluster <ID>`（加 `--select full` 可看该枝全部标题）
- 按关键词或语义检索（多个词直接空格分隔，无需引号）：
  `./recall 词1 词2` / `./recall 词1 词2 --expand 3` / `./recall 词1 --mode semantic`
- 查看单张或多张卡片正文，或同对话上下文：
  `./recall --card <ID1> [ID2 ...]` / `./recall --card <ID> --around` / `./recall --card <ID> --before 5 --expand 3`
- 浏览顶层目录或按时间范围浏览：
  `./recall --top` / `./recall --time <起> [止]`
</tools>

<submit>
结果是一个 JSON，写好存成文件用 `./submit` 提交（或通过管道 `cat result.json | ./submit`）：
{
  "digest": "digest 全文"
}
返回 PASS 即为提交成功，否则返回未通过原因供你修改，直到 PASS 为止。
</submit>
```

---
