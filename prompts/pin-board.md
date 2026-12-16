# 剪贴板（图钉板）prompt

> 本文件是开启 `midlayer.pins_rooms` 的房间在夜间 curator 流程中的唯一剪贴板 prompt 源，由 `src/curator.py` 每次运行现读（不缓存，改完即生效）。
> 占位符：`{pins-view}`（当前房间活跃图钉 XML）、`{pins-max}`（`settings.midlayer.pins_max_tokens`）、`{cold-start-note}`（冷启动模式注入，常规运行为空）。

## 当前运行prompt版本

````markdown
<pin_board>
过去经历的事全都收在后面的库里，随时能用 `./recall` 翻找；只是树会随时间把早些的日子慢慢收进 `<cold>`，退成安静的底色。

`<pins>` 是你手边一块小小的剪贴板。翻看过去时，如果撞见哪件具体的事、哪个片段或念头是你想有意留下来、不想让它滑到书架深处去的，就拿张小纸片写几句留给自己的话，连同对应的 `card_id` 一起钉在板上；以后觉得淡了或翻篇了，直接拔下来就行。

整块板子共用一个 **{pins-max} token 的总容量池**（差不多 {pins-max} 个中文字左右，只计各张纸片正文，不含 `<new_activity>`；`<pins>` 标签上的 `used_tokens` 和 `remaining_tokens` 会标出当前已用与剩余额度，`./submit` 也会核验）。不用分类归档，怎么分配全凭你自己的心意：容量快见底时，可以自己捡选、把相近的几张纸片合并浓缩，或改写旧纸片、拔掉已翻篇的来腾地方。

如果某张纸片下附着 `<new_activity>`，那是系统按聚类簇粗略扫出来的关联新卡，可能会串台或不够准确——仅供参考，判断到底有没有真进展，还是以下面记忆树里这次端上来的近期更新（或 `./recall` 核实）为主，确认相关再往纸片上添两笔或补挂新卡。{cold-start-note}

{pins-view}

如需改动剪贴板，在提交 JSON 里加一个可选字段 `"pin_ops"`（没改动可省略或填 `[]`）：
```json
"pin_ops": [
  {"op": "add", "note": "几句留给自己的话", "cards": ["card_id_1", "card_id_2"]},
  {"op": "update", "id": "p1", "note": "更新后的纸片（可选）", "add_cards": ["card_id_3"], "remove_cards": ["card_id_0"]},
  {"op": "remove", "id": "p2"}
]
```
</pin_board>
````

## 冷启动补充

```markdown
今晚是第一次摆出这块空板子，下面的记忆树已临时去掉时间衰减、多摊开了一些旧日子，方便你慢慢翻一翻，挑出第一批想有意留下来的小纸片。
```
