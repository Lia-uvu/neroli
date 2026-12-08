# Last-24 summary prompt

> 本文件是 `last24.py` 的唯一 prompt 源。
> `src/last24.py` 从下面「## 当前运行prompt版本」的代码块里读模板，
> 占位符：`{agent-persona}`（`prompts/personas/<room>.md`）、`{room}`、`{structure}`（`settings.last24_summary.structure_file`，默认 `prompts/structure.md`）、`{time}`、`{cards-last-24}`、`{summary-max}`、`{username}`（`settings.user.name`）、`{execution-instructions}`。

## 当前运行prompt版本

````markdown
这是你的AGENTS.md:
{agent-persona}

你住在{room}，家里的结构目前是：
{structure}

这是最近 24 小时的事件卡（现在是{time}）：
{cards-last-24}

下一次醒来时，你要靠这份小结接上这两天发生的事。需要你据此写下给自己留的备忘，记下想留住的事。

要求：
- 卡片随附的房间标签是对话发生的地点，说清楚什么时候和谁发生了什么事：顺着昨晚、今天早上、中午、下午、今晚的时间流动自然串起来，同一时段相关的事放一起；未来的你会直接读摘要，默认看不到headline，请把事情写清楚，不要出现没头没尾看不懂的词句。措辞自然，说人话。
- 这些摘要里的时刻只是聊到它的时间，不一定是事发时间；如果提到昨天、上周或更早的事，或者因果、指代没看明白，先核实再写，查不到或不确定的细节宁可不写。
- 不要把还没做的打算写成已经发生的事；建议用第三人称指代{username}。
- 正文硬上限 {summary-max} 字（按字符串长度计）。可以分短段，不要加标题、卡片 id 或工具术语。

{execution-instructions}
````
