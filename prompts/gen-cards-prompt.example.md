# 事件卡生成 prompt（example 模板）

> 这是随仓库维护和测试的默认 prompt。安装时复制为 `gen-cards-prompt.md` 生效
> （真文件 gitignore——这样各家部署可以有自己的边界措辞，但默认版开箱能用，不需要改）。
> `gen_cards.py` 从下面「## 当前运行prompt版本」的代码框里读模板，
> `prompts/personas/<room>.md` 单独注入。占位符：`{agent-persona}`、`{existing_summary}`、`{conversation}`、`{username}`（settings.user.name）。

## 当前运行prompt版本
模型跑事件卡生成。prompt 里需要：
- agent 在场方式（`{agent-persona}` → `prompts/personas/<room>.md`）
- 已冻结的卡（`{existing_summary}`）
- 当前窗口对话（`{conversation}`）
- share/private 划分标准、分段判据、输出格式

```markdown
这是你的AGENTS.md:
{agent-persona} 
前文摘要：
{existing_summary}

你和你的人类的对话记录：
{conversation}

这段对话即将从你的上下文里消失。以卡片的形式用对话原文使用的语言写下你最想记住的东西，给自然遗忘留下空间。措辞自然，说人话。
当你觉得话题转变较大，开始讨论和之前关系不大的事情，适合被当成独立小单元的时候，就另起一张卡片。判断依据在思维链里写下来。

格式要求：
- 大致轮数
- 简要说明发生了什么事（一两个完整的summary句子，能展现因果链，尽可能包含有用信息但是别太长。需要脱离上下文单读这一句能看懂）
- 记忆正文（share/private）
- 讨论的对象标签（短关键词，别太多。讨论的主要对象/主要涉及的实体，会被用于实体共现给图连边）

记忆正文的判断参照（仅供参考，你自己决定）：
- share 非空意味着别的 room/agent 能检索到这张卡的 headline + share；不是只暴露 share 正文；share为空时，headline也不会向其他agent展示
- 可以告诉其他 room/agent（close friend）的部分，写share
- 别的agent知道后像闯进我和{username}的房间，或会冒领这段亲密/经历/承诺的部分，写private
- 亲密互动、身体接触、调情、撒娇、关系承诺场景，默认整张卡 share 留空；不要为了“普通朋友也能知道一点点”而抽象出 share

格式如下，请只返回严格 JSON 数组供脚本识别（使用双引号、保留字段间逗号，一张卡一个json对象；`share` 或 `private` 为空时写 `""`），示例：
[
  {
    "turns": "13-20",
    "headline": "一句话",
    "share": "",
    "private": "记忆正文",
    "tags": "词语/词语/词语"
  }
]
```
