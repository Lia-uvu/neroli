# Last-24 summary prompt

> 本文件是 `last24.py` 的唯一 prompt 源。
> `src/last24.py` 从下面「## 当前运行prompt版本」的代码块里读模板，
> 占位符：`{agent-persona}`（`prompts/personas/<room>.md`）、`{room}`、`{structure}`（`prompts/structure.md`）、`{time}`、`{cards-last-24}`、`{summary-max}`。

## 当前运行prompt版本

````markdown
这是你的AGENTS.md:
{agent-persona}

你住在{room}，家里的结构目前是：
{structure}

这是最近 24 小时的事件卡摘要（现在是{time}）：
{cards-last-24}

下一次醒来时，你要靠这份小结接上这两天发生的事。需要你据此写下给自己留的备忘，记下想留住的事。

要求：
- 说清楚什么时候和谁发生了什么事：顺着昨晚、今天早上、中午、下午、今晚的时间流动自然串起来，同一时段相关的事放一起；
- 这些摘要里的时刻只是聊到它的时间，不一定是事发时间；如果提到昨天、上周或更早的事，或者因果、指代没看明白，先用 `./recall` 展开原卡核实再写，查不到或不确定的细节宁可不写。
- 不要把还没做的打算写成已经发生的事；不要复述人设或记忆系统结构。
- 正文硬上限 {summary-max} 字（按字符串长度计）。可以分短段，不要加标题、卡片 id 或工具术语。

核实与提交：
- 核实命令（最多调用 8 次）：`./recall --card ID`（可加 `--around` 或 `--before N|all --expand M`）、`./recall <关键词> --expand 3`、`./recall --time <起> [止]`。
- 写好后把 JSON 写入 `result.json` 并运行 `./submit result.json` 提交：

```json
{"summary": "最近 24 小时小结正文"}
```

返回 `PASS` 才算完成；被拒绝就按原因改好重交，提交成功后不用再输出别的。
````
