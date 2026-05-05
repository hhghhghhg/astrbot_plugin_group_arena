# 群友斗兽场

AstrBot 群聊卡牌小游戏插件。

核心玩法：

- 抓取最近活跃群友，生成卡牌
- 配置 `1 主卡 + 2 助战卡`
- 每日签到领补给
- 训练卡牌提升等级
- 派当前队伍探索随机事件
- 用当前队伍闯塔，逐层推进拿资源
- 每天挑战别人拿金币和赛季分
- 用金币抽装备、强化、分解
- 每群共享一个世界 Boss，击杀后当天进入下一阶段
- 主要展示结果优先走图片面板，失败时回退纯文本

## 功能概览

- 历史消息来源合并：
  - OneBot `get_group_msg_history`
  - AstrBot `message_history_manager`
  - 本地 SQLite `message_cache`
- 本地规则生成：
  - 稀有度
  - 职业
  - 标签
  - 被动
  - 装备词条
  - 战斗结算
- 图片渲染：
  - HTML/CSS 模板
  - Playwright 截图输出 PNG
  - 用户头像本地缓存
  - 渲染失败自动回退文本

## 安装

把插件目录放到：

```text
AstrBot/
  data/
    plugins/
      astrbot_plugin_group_arena/
```

本插件依赖：

- `playwright>=1.40.0`
- `aiohttp>=3.8.4`
- `Pillow>=10.0.0`

AstrBot 会按 `requirements.txt` 安装 Python 依赖。

首次使用图片渲染前，需要确保 AstrBot 运行环境已经安装 Playwright Chromium：

```powershell
C:\Users\admin\AppData\Local\AstrBot\backend\python\python.exe -m playwright install chromium
```

如果 Chromium 没装好，插件仍可加载，但出图相关命令会回退成纯文本。

## 命令

- `/抓群友`
- `/我的卡组`
- `/卡详情 <序号>`
- `/出战 <卡1序号> [卡2序号] [卡3序号]`
- `/挑战 @某人`
- `/签到`
- `/训练 <卡序号>`
- `/探索`
- `/闯塔`
- `/抽装备 [1|10]`
- `/背包 [页码]`
- `/装备 <卡序号> <装备序号>`
- `/强化 <装备序号>`
- `/分解 <装备序号|批量关键字>`
- `/羁绊`
- `/图鉴`
- `/排行榜`
- `/赛季`
- `/世界boss`
- `/打boss`

## LLM 自然语言操作

插件会向 AstrBot 的 LLM 注册函数工具。群聊里只要消息触发了 LLM，模型可以不用斜杠命令，直接调用工具执行斗兽场动作并发送图片结果。

可测试示例：

```text
打开我的卡组1
看背包第2页
训练3
训练魔鬼司令
帮我探索一下
我还有哪个每天次数没清
把今天的闯塔次数用完
把今天的 Boss 次数打完
抽装备10
给4装上合适的装备
给魔鬼司令推荐装备
强化最值得强化的装备
分解没价值的装备
挑战 小明
看世界boss
评价一下我的卡组
我的卡组厉害还是他的卡组厉害 @小明
在我的背包里帮我凑一套最强阵容
给我自动配队
```

说明：

- 卡牌和装备都按图片里显示的序号操作，不使用数据库 id。
- “把次数用完”目前支持抓群友、探索、闯塔、打 Boss、签到，且只返回一次汇总结果。
- 挑战可以传 QQ 号，也会尝试按群内玩家昵称和已抓卡昵称匹配。
- 评价 / 对比卡组会直接给一条简短结论，不会连续刷多条。

## 默认规则

- 抓群友默认读取最近 `7` 天历史消息
- 进入抓取池至少需要 `3` 条非空文本消息
- 每日默认次数：
  - 抓群友 `3`
  - 挑战 `5`
  - 打 Boss `2`
  - 探索 `2`
  - 闯塔 `3`
- 每日重置时间：本地时区 `04:00`
- `/签到` 每日一次，奖励金币、强化零件和少量赛季分
- `/训练 <卡序号>` 消耗金币和强化零件，让卡牌等级 +1，序号看 `/我的卡组`
- `/探索` 使用当前出战队伍触发随机事件，可能获得金币、零件、赛季分或装备
- `/闯塔` 使用当前出战队伍挑战当前塔层，赢了进入下一层，输了保留当前层并给少量奖励
- `/世界boss` 显示当前 Boss 阶段和伤害榜，Boss 被击杀后会结算当前阶段并刷新下一阶段
- 装备抽卡：
  - 单抽 `120` 金币
  - 十连 `1080` 金币
  - 十连保底至少 `1` 件史诗
- 装备槽位：
  - 武器
  - 护甲
  - 饰品
- 赛季按自然月切换

## 配置项

可在 AstrBot 插件配置里调整：

- `history_days`
- `min_messages_for_capture`
- `daily_capture_limit`
- `daily_challenge_limit`
- `daily_boss_limit`
- `daily_explore_limit`
- `daily_tower_limit`
- `max_card_level`
- `draw_cost_single`
- `draw_cost_ten`
- `boss_reset_hour`
- `season_cycle`
- `render_width`
- `render_scale`

## 数据与目录

插件运行数据位于：

```text
astrbot_plugin_group_arena/
  data/
    group_arena.db
    avatars/
    renders/
```

说明：

- `group_arena.db`：SQLite 主数据库
- `avatars/`：QQ 头像缓存
- `renders/`：临时渲染结果

## 已知事项

- 图片渲染依赖 Playwright 浏览器，不是单纯装 Python 包就够。
- `/api/plugin/reload` 在 WebUI 里可能因为其他插件报错而返回整体失败，但这不代表本插件一定没加载成功，建议同时查看 `backend.log`。
- 用户昵称、标签、词条都做了长度裁切，目的是避免图片排版溢出。
- 已接入 AstrBot LLM 工具调用；暂不做“退出入卡”开关，也不做自动合卡。

## 建议验证顺序

建议实际测试一遍：

```text
/抓群友
/我的卡组
/出战 1
/签到
/训练 1
/探索
/闯塔
/抽装备 1
/背包
/世界boss
/打boss
```
