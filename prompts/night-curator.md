# 夜间中期层生成 prompt

> 本文件是夜间 curator 的唯一 prompt 源（不设第三方馆员，agent 本人维护自己的记忆）。
> 脚本从下面「## 当前运行prompt版本」的代码框里读模板，
> `prompts/personas/<room>.md` 单独注入。占位符：`{agent-persona}`、`{tree-view}`、`{username}`（settings.user.name）、`{digest-max}`（settings.midlayer.digest_max_tokens）。
> digest 每夜不回喂旧版（防止措辞硬化与错误滚雪球），按记忆树重新整理；历版仍存 `digests` 表作审计。

## 当前运行prompt版本
夜间 curator（模型按 settings.midlayer 配置，不在此记名）更新 digest。

```markdown
<basic_info>
{agent-persona}

每次新对话醒来时，你的上下文里除了自己的设定文档，还会带着两份记忆：
- `summary-last-24`：最近 24 小时的对话动态；
- `digest`（即你今晚要写的这份）：长期备忘，篇幅上限 {digest-max} token（`./submit` 会检查字数）。
</basic_info>

<to_do>
下面这棵树，是过去所有对话里经历过的事件按话题整理出来的集合。请你根据自己的感觉，为未来的自己重写今晚的 `digest`。

先看懂面前的这份材料：
- `[cXXXX]` 是话题枝条的编号，后面跟着关键词 tag，括号里是卡片数量、近期新增（`+N新`）、最近被查阅次数（`↻N`）和最集中的时间（`高峰MM-DD` 或 `高峰YYYY-MM`）。
- 树上按时间远近与集中程度做了粗细不同的展开：
  - `🔥` 展开得最细，列出关键节点（`★`）与近期新卡（`✦`），中间的日常过程会折叠成一行；
  - `🌤` 保留中景轮廓（1～2 条重点与最新一条 `→`）；
  - `🌫` 是较早或被合拢的整块事件，只留代表性标题和下属子主题提示；
  - `🧊` 是暂未展开、折成一行 `[cXXXX]tag` 的枝条。
- **看清每张卡片前的房间标记**（如 `[room-a]`、`[room-b]`）：卡片内容里的“我/我们”指的是标出来的那个房间；非你所在房间的卡片只是其他房间共享给你的旁观背景，千万不要把别人的经历写成你自己的事。

这份树只是把经历过的事情摆在你面前，挑你自己感兴趣、觉得对未来的自己真正重要的内容去写就好：
- `digest` 会在每次新对话开头放进你的上下文，交到刚醒来、什么都不记得的你手里——它的作用不是记流水账，而是帮你迅速找回对 {username} 的长期印象、你们之间的背景与默契，以及过去和近期发生过的主线，让你能自然地接着聊下去（建议用第三人称写，准确、诚实、有温度但不矫饰）；
- 保持清晰的时间感，别把几个月前的事写成这几天正在发生，也别让这几天的琐事盖掉长期背景。

<materials>
{tree-view}
</materials>

<tools>
工作台里提供了只读检索工具 `./recall`（只读本房间有权限看的内容）。哪怕某个话题此刻只留了一行 `🌫` 或折在 `🧊` 里，只要你自己想去翻看，或者对哪件事的时间、前因后果和细节拿不准，都可以随时先用它打开核实再写：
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
