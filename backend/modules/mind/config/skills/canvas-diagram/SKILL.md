---
name: canvas-diagram
intent: 示意图（流程 / 状态机 / 架构 / 脑图走画布，时序图走 mermaid）
display_name: 画布图示
description: 产出示意图并按图型选交付通道：业务流程、状态机（含多泳道与编号转移）、系统架构分层、思维导图走画布 JSON spec（只交拓扑，配色与排版由 UI 字模库主题决定，spec 里写颜色会被拒收）；**时序图走 mermaid sequenceDiagram 围栏**，因为画布 spec 没有 actor / Note over / alt / 激活条这些槽位，硬画会丢信息（mermaid 同样注入主题，不会跳风格）。不用于可比较的数据分布（那是图表）与需要真底图的地理关系。
category: report
starter: "把刚才查到的案例订单状态流转画成一张状态机：按主体分泳道，转移带编号，并在图下给出编号说明。"
requires_any: [render_diagram]
triggers: [画布, 流程图, 流程, 状态机, 状态流转, 状态图, 架构图, 系统架构, 时序图, 思维导图, 脑图, 泳道, 示意图, 画一张, 画个, 图示, 关系示意, 转移编号]
attach_scope: [画布, 流程图, 状态机, 状态流转, 架构图, 时序图, 思维导图, 脑图, 泳道, 示意图, 画一张, 画个, 图示]
display_name_en: "Canvas Diagrams"
description_en: "Produce schematic diagrams and pick the delivery channel by diagram type: business flow, state machines (lanes and numbered transitions), architecture layers and mindmaps go through the canvas JSON spec (topology only; colours and typography come from the UI style library theme); sequence diagrams go to a mermaid sequenceDiagram fence, because the canvas spec has no actor / Note over / alt / activation slots. Mermaid receives the same theme injection. Not for comparable data distributions or maps."
---

# 画布图示 Skill（流程 / 状态机 / 架构 / 脑图 = 画布；时序 = mermaid）

## 〇、先选通道，再写内容（一个技能、两套要求）

本技能管**示意图**，但示意图不等于只走画布。**不同图型的表达力天花板不同**，选错通道就会丢信息：

| 你要画的 | 走哪条通道 | 为什么 |
|---|---|---|
| 流程图 / 状态机（含多泳道、编号转移） | **画布** `render_diagram` | 节点尺寸、字号阶梯、编号圆徽、图例分排这些**排版语汇** mermaid 不吃旋钮，而它们正是“全系统看着像一个人画的”的决定因素 |
| 系统架构分层 / 对象关系图 | **画布** `render_diagram` | 分组带、节点盒统一、连线避障需要可控几何 |
| 思维导图 | **画布** `render_diagram` | tidy tree 展开与主题字号阶梯 |
| **时序图**（参与者 + 消息按时间下发） | **mermaid** ` ```mermaid ` 围栏写 `sequenceDiagram` | 画布 spec 只有节点/连线，**没有 actor（参与者小人）、Note over（挂在某一行的状态说明框）、activate（激活条）、alt/opt/loop（分支框）这些槽位**；用画布画时序图必然比 mermaid 简陋 |
| 类图 / ER / 甘特 / 象限等 mermaid 专有图型 | **mermaid** 围栏 | 画布没有对应语义档位 |

> 关键：走 mermaid **不是“退而求其次”**。`MermaidBlock` 与自绘画布共用 `diagramStyle()` 同一个入口，
> 会把字模库的图形令牌注入成 mermaid `themeVariables`（actorBkg / actorBorder / signalColor / noteBkgColor …），
> 所以 mermaid 图同样跟主题换装。两条通道只是**排版控制权**不同，不是风格不同。

### 其他适用边界

- 可比较的数据分布（趋势/占比/Top N）→ `render_chart`。画布不会替你算数，也不该用它画伪图表。
- 需要真底图的地理关系 → 图表通道（画布画不出地图，硬画就是伪图）。
- 示意图是**片段**：可与报告共存，不占主交付物名额。整份报告的主体仍走 `render_html` / `render_report`。

## 一、画布通道：交付方式

工具清单里有 `render_diagram` 才走本通道：调它拿回 `doc_id`，然后在回答正文输出一个引用块：

```report
{"doc_id": "<回执里的 id>", "body_kind": "diagram", "title": "案例订单状态流转"}
```

- 清单里没有这个工具 = 本会话出不了画布图。**不得**口头承诺"稍后补图"。
  此时按上面那张表改走 mermaid 围栏（它不依赖这个工具），或直接把拓扑写成文字列表。
- 用户只想快速看一眼结构（没要交付物）时，可以直接给 ` ```diagram ` 内联块（内容就是下面那份 spec）；正式交付一律走工具，因为服务端会校验并把错误原因回给你。
- 要改已交出的图：带原 `doc_id` 再调一次，不要另起第二份（同轮两份图必然对不上状态）。

## 二、画布通道：spec 只交拓扑，不交样式

```
{
  "kind": "state_machine",            // flowchart | state_machine | architecture | mindmap（时序图请走 mermaid，见 §四）
  "orientation": "TB",                // TB 自上而下 | LR 自左向右
  "lanes":  [{"key": "case", "label": "案例 Case · 案例状态"},
             {"key": "order", "label": "订单 Order · 订单状态"}],
  "groups": [{"key": "edge", "label": "接入层"}],      // 架构图用分组代替泳道
  "nodes":  [{"key": "draft", "label": "仅表单", "sub": "创建未扫描",
              "kind": "start", "lane": "case"}],
  "edges":  [{"from": "draft", "to": "todo", "num": 1, "label": "开始处理"},
             {"from": "ordered", "to": "uploaded", "style": "dashed", "num": 5}],
  "legend": [{"num": 1, "text": "开始处理：本地端开始处理案例"}],
  "notes":  ["案例与订单为 1:N；订单内容是发送时刻的快照，之后案例变化不影响已发送订单"]
}
```

节点 `kind` 取 `start | normal | decision | pending | terminal | error`——这是**语义档位**，不是颜色：哪档用什么描边、什么形状，由主题包的 `stateKinds` 决定（系统色板的既有分工：主色=入口、橙=进行中、紫=判定、绿=完成、红=异常，与看板状态列同一套语义）。

**spec 里出现以下任何东西都会被拒收**：`color` / `fill` / `stroke` / `background` / `fontSize` / `width` / `height` / `style`（连线只允许 `solid|dashed`）、以及任何 `#hex`、`rgb()`、`hsl()`、`var(--x)` 字面值。理由不是洁癖：一旦图里存了色值，改字模库就不会让存量图跟着变，等于开了第二套样式真值源。

服务端还会拒：端点悬空（连线指向没登记的节点）、节点超 60 / 连线超 120、泳道或分组未声明就被引用。收到错误**读原因改完重调**，回执里没有 `doc_id` 就是没生成，不得声称已生成。

## 三、画布通道：排版范式（“好看”与“不遮挡”的真正来源）

几何由平台算，但**拓扑形状是你定的**——下面几条直接决定画出来会不会糊成一团：

1. **一张图只讲一件事，节点控制在 14 个以内**。超过 20 个节点、或连线数超过节点数 1.5 倍，必然交叉遮挡（服务端上限 60/120 是硬门，不是建议容量）；宁可拆成“主流程 + 异常分支”两张。
2. **一个节点的出边 ≤ 4 条**。超过就是在让读者顺着线找箭头；把分支条件改写成 `legend` 文字或拆节点。
3. **跳层长边要慎用**。从第 1 列直接连到第 5 列会横穿整张图。能改成“逐级相邻连”就改；确实需要跳层时，把这条边写进 `legend` 而不画线（宁可少一条线，也不要一条穿模的线）。
4. **双向关系只画一条**，方向写在 `label` 里（如“主治医生 / 患者”是两条对向边，合成一条带双向说明即可）。
5. **状态机按主体分道**（案例一条道、订单一条道），跨道的动作（“发送订单”）用虚线连过去并在 legend 里说明。
6. **编号转移必须配 legend，而且这是把图变清爽的开关**。关键转移给连续的 `num`（1..N），legend 逐条写**三段式**：
   「① 动作名：业务含义；状态：执行后进入的档位」。第三段就是“过程的状态说明”——
   画布把动作名从线上摘了，若不把它补进 legend，这部分信息就真丢了（只靠图上几个字是说不清的）。
   平台的规矩是：**一条边只要同时有 `num` 且该 `num` 已在 legend 里，线上就不再重复写动作名，只留编号圆徽**（线间因此能收紧，不再字叠字）；
   反过来，只给 `label` 不给 `num`/legend 的边，文字一定会压在线上占位。所以：状态/流程图的转移一律 `num + label + legend` 三件齐；
   只有跨对象、跨层那种“不属于主链”的关系边才单独留 `label`（它需要在线上被读到）。图上出现编号而图例查不到，是这张图没画完（服务端会警告）。
7. **不要拿画布画时序图**。`kind: "sequence"` 技术上仍接受（存量文档要能渲），但 spec 没有参与者类型、
   `Note over`、激活条、alt/opt 分支这些槽位，产出来必然比 mermaid 简陋；服务端会回 warning 指路。
   **新画的时序图一律走 §四 的 mermaid 通道。**
8. **架构图（`kind: architecture`）用 `groups` 表达“一层一条横向带”**：同一组里的并列成员会被排成一排，
   组与组上下叠。所以分组要按层次分（接入层/服务层/数据层），不要按“逻辑相关但不同层”凑一组。
9. **节点文案分层**：`label` 是业务名（尽量 ≤8 字），`sub` 是一句话口径（≤14 字）。整句说明放 `notes`，不要塞进节点把它撑成一大块。
10. **方向**：状态机/流程默认 `TB`（每道一条横向链，道与道上下排）；架构图按层 `TB`；脑图 `LR`。
11. **收尾用 notes**：基数关系（1:N）、口径边界、“不参与合计”这类说明写在 notes，而不是画成节点或塞进标题。
12. 决策分支（`kind: decision`）只画“是/否”两条出边并给 label，不要把条件表达式写全——条件细节交给正文或 legend。

## 四、mermaid 通道：时序图怎么写（拿回图一那种信息量）

直接在回答里输出 ` ```mermaid ` 围栏（不需要 `render_diagram`，也不产 `doc_id`）：

```
sequenceDiagram
    actor 诊所医生
    actor 组织管理员
    participant 平台 as 平台（云服务）
    participant 本地端软件
    诊所医生->>平台: 登记案例
    Note over 平台: 案例创建，归属诊所与诊断医生；案例状态：仅表单（创建未扫描）
    本地端软件-->>平台: 完成扫描
    activate 平台
    alt 需要拆牙
        平台->>技工所: 提交切牙请求
    else 直接履约
        平台->>诊所医生: 通知取件
    end
    deactivate 平台
```

该用的语法一个都别省（这些正是画布 spec 给不了的）：

- `actor` 画参与者小人，`participant` 画服务/系统方框——**不要全用 participant**，角标与人的区分就是图一一眼能读的原因。
- `Note over X[,Y]: …` 放“此刻的业务状态与口径”（如“案例状态：仅表单（创建未扫描）”）。这就是过程状态说明的正确位置，
  而不是丢到图下方的文字列表里去。
- `activate` / `deactivate`（或 `+` / `-`）标处理周期；`->>` 请求、`-->>` 应答/返回（虚线）。
- `alt / else / opt / loop / par` 画分支与并发；分支条件写在标签里，不要拆成额外参与者。
- `autonumber` 可给消息自动编号（与画布通道的“编号 + 图例”同一阅读习惯）。

**配色红线（与画布通道同源）**：不要自己写 `---
config: …
---` front matter，也不要写 `%%{init: {"theme":"…","themeVariables":{…}}}%%`。
平台会把字模库的图形令牌注入成 mermaid `themeVariables`；你写了 front matter，注入会被**整段跳过**（不合并两处 config，否则要么吃掉你的、要么产出非法 YAML），
图就固定在一套颜色上、切主题不再跟着变。确实需要调样式时只写与颜色无关的键（如 `actorMargin`、`mirrorActors`），并接受主题色由平台定。

## 五、主题与风格（两个通道共用一套：系统自己的）

- 画布的观感不是外部参照图，而是**从系统主题派生**：卡片底/描边取 `card`，线色取图表色板的“次要灰”（`chart-8`），语义强调取各自的图表色档（`chart-2/3/5` 与 `primary/destructive`），字号沿用主题包的标题/节点/副标题阶梯。换句话说：画布里的图应该看起来像同一套看板里拆出来的一张。
- 配色、字号阶梯、节点圆角、线宽、编号圆徽、图例分栏**全部来自 UI 字模库主题包的 `diagrams` 段**。用户切主题或管理员改字模，这张图即时跟着变——这是设计意图，不要为了"固定观感"往 spec 里塞色值。
- 用户点名某套图形样式时传 `style` = 字模的**业务名**（当前内置只有「图形·紧凑排版」，用于报告正文里的小插图），不是 id；不可用会回可用清单，**不得猜名字**，也不得为了“更像某张参考图”而承诺系统没有的风格。
- 两条通道读的是**同一份** `diagrams` 段：画布直接拿令牌自绘，mermaid 经 `mermaidThemeVariables` 转成 themeVariables（actor/消息线/Note 底/信号色…）。
  所以脑图/架构/时序的字号与间距在主题包里已按图型分别配过，**两个通道都不需要你在内容里调**。

## 六、导出与交付

画布卡自带缩放、全屏、下载 SVG 与 PNG。用户要"图片放进 PPT/文档"时，指向卡片上的**下载 PNG**，不要再另出一个 ` ```artifact ` 图片文件——同一份内容两种形态，改一次就要同步两次，必然对不上。
mermaid 围栏块同样有导出入口（MermaidBlock 与画布同源），不要为了“能导出”而把该走 mermaid 的时序图改塞进画布。

## 七、自检清单（交付前逐条过）

**通道选择**
- 这张图是不是时序图（或需要 actor / Note over / alt / 激活条）？是 → 走 mermaid 围栏，**不要**调 `render_diagram`。
- 走 mermaid 时：有没有自己写 front matter 或 `%%{init}%%` 配色？（有就删掉，它会让主题注入整段被跳过）

**画布通道（render_diagram）**
- spec 里有没有任何颜色/尺寸字面值？（有就删掉，让主题决定）
- 节点数是否 ≤14、单节点出边是否 ≤4？（超过就是遮挡的根源）
- 有没有横跳多列的长边？（能拆成逐级就拆，否则写进 legend 不画线）
- 每条连线的 from/to 都在 nodes 里登记了吗？
- 带 `num` 的转移都有对应 legend 吗？编号连续吗？legend 是三段式（动作名 + 业务含义 + 状态）吗？
  （漏 legend = 动作名会被画到线上，整张图变挤；漏第三段 = “过程状态说明”丢了）
- 跨泳道的动作画线了吗（还是只在文字里提了）？
- 这张图表达的是流程/结构，而不是数据分布吗？（数据分布改用 render_chart）
