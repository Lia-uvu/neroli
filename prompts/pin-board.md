# 首页图钉（pins）prompt

> 本文件是开启 `midlayer.pins_rooms` 的房间在夜间 curator 流程中的唯一图钉说明源，由 `src/curator.py` 每次运行现读（不缓存，改完即生效）。
> 常规夜取「## 常规运行prompt版本」并注入 `{pins-guide}`；仅在显式传入 `--cold-start` 时取「## 冷启动prompt版本」。已钉选卡片的全文展开区独立注入 `{pins-view}`（紧附在 `</tree>` 后）。
> 占位符：`{pins-max}`（`settings.midlayer.pins_max_cards`，硬上限）。

## 常规运行prompt版本

````markdown
<pins_guide>
树后面紧跟着的 `<pins>` 是你以前亲手钉在首页的记忆卡——系统不替你改写或总结，每晚都把它们的完整正文原样展开放在那里，这样你写 digest 时能直接看到自己挑出来的锚点，不用再绕回旧枝条反复翻找。

你最多可以同时钉 **{pins-max} 张**卡片（数量是硬上限，`<pins>` 标签上标着当前的 `count` / `max` / `remaining`）。如果今晚看树或 `./recall` 时遇到觉得值得长期留在首页的卡，直接钉上来就行；觉得哪张已经翻篇了、或者想腾位置给更在意的卡，随时拔掉。

如需调整图钉，在提交 JSON 里加一个可选字段 `"pin_ops"`（没改动可省略）：
```json
"pin_ops": {
  "pin": ["card_id_1"],
  "unpin": ["card_id_2"]
}
```
</pins_guide>
````

## 冷启动prompt版本

````markdown
<pins_guide>
这是你第一次为首页挑图钉卡片。为了让你可以平视整段过去，今晚下面 `<tree>` 里的记忆树关掉了时间衰减和比例折叠，按原树把标着 `★` 的关键卡（以及少数还没打分的卡）都摊开列出来了；全枝没有关键卡的枝条暂折在 `<cold>` 里。

你可以一边读这棵树（拿不准就 `./recall --card <ID>` 或 `--cluster <ID>` 翻看正文），一边从里面挑出最多 **{pins-max} 张**最想长期留在首页的卡片钉下来。以后每个常规夜，系统都会把你钉下来的这些卡片原样全文展开附在树后面，方便你直接拿着它们写 digest，不用再隔夜重新翻旧卡。

挑好之后，在提交 JSON 里带上 `"pin_ops"`（数量硬上限 {pins-max} 张，可以少挑、不用凑满）：
```json
"pin_ops": {
  "pin": ["card_id_1", "card_id_2"]
}
```
</pins_guide>
````
