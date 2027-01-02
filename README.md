# GT7 Dash — 跑车浪漫旅 7 实时遥测仪表盘

**PS5《Gran Turismo 7》官方 UDP 遥测 → 本地解密 → Web 实时仪表盘 + 公开数据 API。**
录制器与仪表盘共用本地数据目录，支持 Docker 一键部署。

> **从旧版升级前先停录，备份整个 `data/`，并同时更新两个服务。**
> 新录制会写入 `data/.gt7/`，备份时请包含隐藏目录。旧场次登记前可查看和标注，无法压缩、移入或彻底删除。
> 无完成圈的场次默认仅预览。详见[场次存储与升级](docs/场次存储与升级.md)。

![GitHub Actions](https://img.shields.io/github/actions/workflow/status/DC1024/gt7-dash/docker.yml?branch=main)
![GHCR](https://img.shields.io/badge/镜像-ghcr.io-blue)
![License](https://img.shields.io/badge/许可-MIT-green)

> **当前版本：v1.10.3**（以 `gt7_version.py` 为唯一版本源）
> —— **路面材质 + 直接测得的 G 力 + 压路肩事件**。
>
> 这几版的东西全部来自**真机抓包 + 逐字节对拍**（10783 / 21175 帧 C，11436 帧 B），
> 不是照抄社区文档 —— 恰恰相反，下面有三处是社区文档写错、我们实测纠正的：
>
> **1. 每轮路面材质** `0x158`：是 **4 个 ASCII 字符**（`T` 铺装 `C` 路肩 `G` 草地
> `s` 砂石），**不是文档写的 `int32[4]`**。按整数扫永远找不到，这就是之前记成
> "surfaceType 全 0"的原因。界面上画成四小格，能看出"只有右前轮压上牙条"。
>
> **2. G 力改用游戏直接给的加速度**：`sway` / `surge`（m/s²）在**格式 B 和 C 里都有**
> —— 所以 C ⊃ B，想拿三轴加速度**不用切 B 包**。以前是速度矢量差分：速度量化
> 0.1 m/s、16ms 一帧，噪声 0.6g，只能低通压、压完必然滞后。
>
> **3. 压路肩事件**：事件时间线第 10 类，靠逐轮路面判（连续 ≥0.2s 且 ≥30km/h）。
> A/B/`~` 包没有这个字段 → 一条都不报，不把"没数据"伪装成"开得干净"。
>
> 另外两条纠正：`~` 包（344B）**确认存在但解不开**（换了 key/nonce，全扫零命中，
> 收益只有混动车的能量回收 → 决定不做）；`quali_pos`（`0x84`）在比赛中就是
> **当前名次**，不是文档写的"发车位"。
>
> v1.7.0 起默认请求**格式 C**（368B，GT7 1.68+），它是 A 和 B 的超集，
> 多出前轮转角 / 轴距 / 组别 / 每轮路面。切回 A 的兜底仍保留（GT7 < 1.68 用不了 C）：
> `GT7_PACKET_TYPE=A docker compose up -d --no-deps gt7-recorder`
>
> 🔴 **改包类型必须重启容器 + 重进赛道**：GT7 在「进入赛道」那一刻确定包类型，
> 中途改心跳完全不理会（实测：在赛道里换 A→~→B→C，四段全是 A 包）。
> 请求 C 却收到 A 时，recorder 会**明确报警**而不是静默录一场没有转向角的数据。

## 📚 文档

| 文档 | 内容 |
|---|---|
| [Wiki · 协议与字段](https://github.com/DC1024/gt7-dash/wiki/协议与字段) | 四种包格式 / 解密规则 / **实测偏移表** / 字段是怎么挖出来的 |
| [Wiki · 事件类型](https://github.com/DC1024/gt7-dash/wiki/事件类型) | 10 类事件的判据、证据、阈值怎么调 |
| [Wiki · 部署与运维](https://github.com/DC1024/gt7-dash/wiki/部署与运维) | 部署 / 升级 / 回滚 / 排错 |
| [Wiki · FAQ](https://github.com/DC1024/gt7-dash/wiki/FAQ) | 常见问题（收不到数据 / 没转角 / 球往反方向漂） |
| [API文档.md](API文档.md) | 各端点的完整字段与单位（运行中也可 `GET /api/v1/docs`） |
| [场次存储与升级](docs/场次存储与升级.md) | 登记旧数据、恢复中断操作、管理回收站、回滚 |
| [docs/架构与运维.md](docs/架构与运维.md) | 数据流 / 模块边界 / 故障排查 |

> Wiki 的**源**在仓库 [`wiki/`](wiki) 里（版本化、可 review），改完跑
> `python tools/sync_wiki.py` 再 push 就发布 —— 唯一的差别是 wiki 页面的链接
> 不带 `.md`，脚本会替你改。

## ⬇️ 下载（Windows 免安装）

不想用 Docker 的话，可直接从 [Releases](https://github.com/DC1024/gt7-dash/releases)
下载 `gt7-dash-windows-x64.zip`：绿色免安装，含仪表盘 / 接收器 / 解密器三个 exe。
解压后先双击 `run-recorder.bat` 接收数据，再双击 `run-dashboard.bat` 打开
http://127.0.0.1:8787 查看。

Windows 可选教练配套包可由 `packaging/windows-coach/build.ps1 -CoachRepository <Coach仓库路径> -OutputDirectory <输出目录>` 构建。需要 PyInstaller 和固定提交 `499f688` 的 Coach 源码。把生成的 ZIP 解压到对应本分支构建的 Dash 基础包目录，先启动接收器，再双击 `gt7-coach.exe` 同时启动 Dashboard 和 Coach。浏览器通过 `8787` 访问，设置保存在 `data/coach-ui.json`。

## ✨ 特性

- **实时仪表盘**：转速表 / 速度 / 档位 / 踏板（含 20 秒踏板轨迹面积图）/
  G 力球（随 G 值摇晃）/ G-G 图（抓地力圆）/ 四轮温度 / 油量 / 涡轮 /
  圈速列表（分栏表：圈号 / 圈速 / 差值，BEST 高亮）
- **前轮转角与路面（新，需格式 C）**：`0x160` 的左右前轮转角画成以中点为基准的
  双向条（`L 6.2°` / `R 3.1°`）；`0x158` 的**每轮路面材质**画成四小格
  （`T` 铺装 / `C` 路肩 / `G` 草地 / `s` 砂石），一眼看出是不是只有右前轮压上了牙条
- **G 力改用游戏直接给的值（新）**：格式 B/C 直接下发 `sway` / `surge`（m/s²），
  不再靠"速度矢量差分"——速度量化 0.1 m/s、16ms 一帧，差分噪声有 0.6g，
  只能靠低通压、压完必然滞后。现在第一帧就是准的
- **赛道地图（新）**：系统按轨迹的**几何指纹**自动识别赛道，在 `/tracks` 页把每条
  赛道画成形状图给你看——名字不对就改、改完保存或点「✓ 已记录」，同一条赛道的
  所有场次（含历史）立即统一改名；也可以用 `POST /api/v1/tracks/register`
  一键标注。识别结果存在 `data/tracks.json`（边车文件，跨部署/重装都不丢）
- **回收站可直接查看（新）**：回收站里的场次点「查看」就进详情页看摘要和轨迹，
  确认没用再彻底删除——不用像以前那样先恢复才能看
- **车型名片（新）**：历史场次列表与实时界面现在显示「品牌 + 车名 + 赛事组别徽章」，
  例如 `Porsche` 918 Spyder '13 `Gr.X`、Suzuki Escudo `Gr.X`。品牌来自
  ddm999/gt7info 的 `maker.csv`，组别（`Gr.1`~`Gr.4` / `Gr.B` / `Gr.X`）来自
  `cargrp.csv`，两张表都已内置；街车与未收录车自动不显示徽章
- **赛道 BoP 与官方 logo（新）**：`/tracks` 页给有标注的赛道加 **BoP 档位徽章**
  （高速 / 中速 / 低速，社区人工标注，仅部分赛道有）；并可选显示**官方赛道 logo**
  （跑 `python helper/download_track_logos.py ./data` 拉到 `data/tracklogos/`，
  图是游戏美术素材、**不随仓库分发**——没拉过时页面自动退回只画形状）
- **轮胎参考数据（新）**：新增 `GET /api/v1/tyres` 返回社区实测的**各胎种寿命圈数**
  与**湿地胎特性**（积水打滑阈值等）。🔴 这是参考资料不是遥测量——GT7 不下发胎种 /
  天气 / 积水率，不能用于实时判断，返回体里 `note` 也写了这句
- **行车轨迹双着色**：详情页的「行车轨迹」卡片可在「按踏板着色」与「按 G 力着色」
  之间自由切换（与实时仪表盘的轨迹同算法），圈号也能就地切换、不必刷新页面——
  踏板口径下刹车粉→红、油门青→绿，G 力口径按合成 G 大小铺蓝→绿→橙→红
- **圈间对比**可选择两个完整圈，按距离对齐到较短圈的末端。只有能确认位置的暂停才扣除。
  遇到未解释的时间缺口时，保留原始速度轨迹，时间差标为“无法比较”
- **图表点击放大**：所有图表点一下即全屏放大（canvas 按放大后的尺寸重绘、
  SVG 矢量缩放），Esc 或点空白关闭
- **逐帧遥测可查可导**：场次详情页展示全通道时序曲线（速度 / 转速 / 油门 / 刹车 /
  档位 / 横向纵向 G / 油量）、可翻页的逐帧原始数据表，并支持按整场或单圈导出 CSV
- **曲线十字光标读数**：鼠标划过逐帧曲线即出十字光标，点一下把读数钉住——
  该时刻的时间 / 速度 / 转速 / 油门 / 刹车 / 档位 / 横向纵向 G / 油量 / 圈号一目了然
- **分段计时**默认按距离分为 4 段。实际最快圈优先采用官方成绩。
  当最快圈可比且至少有两圈符合条件时，逐段取最短用时，计算理论最快圈和提升空间
- **轮胎滑移**：由四轮角速度自标定轮胎半径，检测空转 / 抱死，前后轴分开标定
- **走线偏差**：本圈相对参考圈的逐米横向偏移热力图，看你是走宽了还是切早了
- **驾驶事件时间线**：**10 类**事件自动打点——打滑 / 碰撞 / 极限刹车 / 轮胎滥用 /
  大油门 / 出界 / 超车·被超 / 进站 / 最快圈 / **压路肩**（靠格式 C 的逐轮路面，
  连续 ≥0.2 秒且 ≥30km/h 才算），按圈展开
- **集锦高光**：事件按「置信度 × 类型权重」排序，给出可直接喂 ffmpeg 的
  `clip_start` / `duration`（含前后留白），做剪辑不用再自己找时间点
- **录像对齐**：把行车记录仪视频绑到遥测时间轴上（`offset_s` 或自动探测），
  之后按遥测时刻就能定位到视频的第几秒
- **进站与名次**按超过 5 个百分点的加油记录划分跑段。均耗计入段内补给，
  纯电车按 kWh 显示净电耗。跨终点线的稳定名次变化只记录一次，归到变化开始的圈
- **每圈圈速**按连续圈号冲线累计，平局也计数。保留最近 60 条明细和全场最快成绩，
  延迟到达的成绩在新圈前 5 个有效采样内更新
- **场次自动切分**：以「是否在赛道上」为边界，跑完回菜单自动结束，每场比赛独立归档
- **无损归档**：老场次自动压成 `.jsonl.gz`（无损，省 95% 空间），保留天数可调；
  也可以手动点「归档」。读的时候两种后缀都能直接打开
- **场次管理**：历史场次的收藏 / 改名 / 删除（移入 `_trash` 可找回）；
  场次默认按「车型 + 采集时间 + 最快圈速」模板命名（列表页可自定义模板）；
  回收站支持查看 / 恢复 / 彻底删除 / 一键清空，保留天数可调（0 = 永不自动清理）
- **可自定义布局**：卡片拖拽排序、隐藏/显示、半宽/整行，多套布局保存切换
- **个性化外观**：10 套主题预设（跟随系统 / 浅色 / 深色 / OLED 赛道黑 / 米黄护眼 /
  GT 竞速 / 冰川蓝 / HUD 荧光 / 午夜紫 / **座舱**）、强调色自选、卡片间距与读数大小、
  速度单位 km/h⇄mph、实时曲线窗口与线条开关、G 力量程，偏好存本浏览器并可导出/导入
- **公开 API**：`/api/v1/*` 共 **40 个端点**（实时 / 场次 / 逐帧与分析 / 赛道 /
  参考数据 / 回收站 / 设置 / 文档），返回解密后的结构化数据（带 CORS），第三方程序直接消费
- **数据本地化**：Salsa20 在本地解密，无云端、无第三方依赖

## 🚀 快速开始

PS5 → 设置 → 网络 → 打开 GT7 遥测上传功能，然后：

```bash
mkdir gt7-dash && cd gt7-dash
curl -O https://raw.githubusercontent.com/DC1024/gt7-dash/main/docker-compose.yml
# 🔴 先建 data 并交给容器用户（uid 10001）：
#    镜像里的 chmod 会被 bind mount 遮住，不授权的话首次启动写不了文件
#    （status.json 静默失败、录制器打不开 jsonl 直接退出）。
mkdir -p data && sudo chown 10001:10001 data
docker compose up -d
# 打开 http://<本机IP>:8787
```

> ⚠️ 两个服务都使用 `network_mode: host`——GT7 通过 UDP 广播发遥测，bridge 网络收不到。

`docker compose ps` 可分别检查两个服务。录制器依靠 `/data/status.json` 的更新时间判活，仪表盘直连自己的 `/api/health`。PS5 离线时两个服务仍可健康。单独运行仪表盘时请[覆盖镜像默认探针](wiki/部署与运维.md#单独运行仪表盘)。

## 🔌 数据 API

解密后的结构化数据通过 HTTP 公开（带 CORS），全部 **40 个端点**分组如下：

| 分组 | 端点 |
|---|---|
| 实时 | `/live`、`/laps` |
| 场次 | `/sessions`、`/sessions/<文件名>`、`/download`、`/favorite`、`/rename`、`/archive`、`/delete` |
| 逐帧与分析 | `/series`、`/frames`、`/csv`、`/raceline`、`/sectors`、`/slip`、`/deviation`、`/profile`、`/compare`、`/events`、`/pitstops`、`/highlights`、`/video` |
| 赛道 | `/tracks`、`/sessions/<文件名>/track`、`/tracks/<id>/{rename,confirm,ref-line}`、`/tracks/register` |
| 参考数据 | `/tyres` |
| 回收站与设置 | `/trash/purge`、`/trash/<文件名>/{restore,delete}`、`/settings`、`/settings/{trash-retention,auto-trash,name-template,archive-after,event-thresholds}` |
| 文档 | `/docs` |

```bash
curl "http://<本机IP>:8787/api/v1/live?frames=120"        # 实时遥测
curl "http://<本机IP>:8787/api/v1/laps"                    # 每圈圈速
curl "http://<本机IP>:8787/api/v1/sessions"                # 历史场次
curl "http://<本机IP>:8787/api/v1/tracks"                  # 赛道库清单
curl "http://<本机IP>:8787/api/v1/sessions/<文件名>/profile" # 圈剖面（按赛道位置索引）
curl "http://<本机IP>:8787/api/v1/docs"                    # 文档本体（markdown）
```

给[赛道工程师](https://github.com/DC1024/gt7-coach)取数的几个接口：
`/profile` 返回按**赛道位置**（几何弧长，不是按时间）等分的剖面，并带
`meta.in_progress` 说明这一圈是否还在跑；场次列表每项带 `car_code`（数字车型码），
供跨车型时判断「是不是同一台车」。

完整字段与单位说明见 [`API文档.md`](API文档.md)，或直接访问 `/api/v1/docs`。
要改代码或排查线上问题，先看 [`docs/架构与运维.md`](docs/架构与运维.md) ——
两页讲清数据流、模块边界、三个最容易踩的机制、以及「症状 → 原因」的排查表。
（仪表盘右上角「API」按钮也能看到完整端点清单）。

## 🎧 赛道工程师（实时副驾）

仪表盘旁边可以再跑一个**赛道工程师** —— 它盯着同一份遥测，在该说话的时候
说一句，并且用浏览器的语音念出来（「1.5 秒后重刹区，参考最低 92」这种）。

它是独立仓库、独立进程：[`gt7-coach`](https://github.com/DC1024/gt7-coach)。
纯本地判断、零云依赖、纯标准库。

### 在同一台 Linux 主机上启用集成教练

在已经运行 Dash 的 Compose 项目目录执行以下命令。Dashboard 镜像需要包含 `GT7_COACH_UPSTREAM` 网关功能；使用尚未发版的源码时，先用 `docker build -t gt7-dash:coach-ui .` 构建，并在当前 shell 执行 `export GT7_IMAGE=gt7-dash:coach-ui`。

```bash
docker compose -f docker-compose.yml -f docker-compose.coach.yml up -d --no-deps gt7-dashboard gt7-coach
```

打开原仪表盘地址（默认 `8787`），从「语音与教练」选择播报内容和音色，在实时页手动开启声音。Coach 只监听本机 `8788`。离线语音包随镜像提供，云服务按需配置。当前固定的官方 Coach 镜像对应提交 `499f688`、平台 `linux/amd64`；其他架构可用 `GT7_COACH_IMAGE` 指向按同一提交构建的适配镜像。

配置和缓存写入 `./coach-data`。迁移已有 Coach 时先备份原数据，停止原 Coach 以释放端口，用 `GT7_COACH_DATA_DIR` 指向已有目录，并沿用原密钥环境变量。请确保同一目录只由一个 Coach 实例写入。撤回集成时，先用两份 Compose 文件 `stop gt7-coach`，再用基础文件 `docker compose up -d --no-deps gt7-dashboard` 恢复独立仪表盘；这两步保留数据目录和当前录制进程。

### 外置 Coach 或跨机器使用

```bash
# 在**玩家电脑**上跑（扬声器旁边，不是服务器）
git clone https://github.com/DC1024/gt7-coach && cd gt7-coach
python -m gt7coach serve --dash http://192.168.43.18:8787
```

仪表盘实时页里会多出一张「赛道工程师」卡片：参考圈状态、本圈位置、
与参考圈的瞬时时间差、距下一个刹车点的距离/秒数，以及它刚说的话。
点右上角「语音：关」开启播报；地址不对时**点卡片上的提示就地改**（会记住）。

两边只通过 HTTP 联通：教练侧读本服务的公开 v1（`/api/v1/live` 拿实时帧、
`/api/v1/sessions/<f>/profile` 拿参考圈剖面），卡片侧读教练的
`/api/v1/coach/state`。拿不到教练服务时这张卡只显示「未启动」，
**不影响仪表盘本身**。

## 🗺️ 赛道地图（自动识别）

GT7 不下发赛道名，所以本服务**按轨迹形状自己认**：对某个场次的有效圈算
「几何指纹」（归一化折线，与平移 / 尺度 / 旋转 / 绕行方向无关），
互相之间 RMS 距离 ≤ 0.05 判为同一条赛道。

实测区分度很足：同一赛道不同场次的指纹距离约 0.006，最近的不同赛道约 0.24
—— 差 40 倍，所以阈值取 0.05 有充足余量。

- 自动识别与手工注册只写入已确认关闭的场次。旧场次请先[离线登记](docs/场次存储与升级.md#登记旧数据)。识别期间可以改名，提交时会保留已确认的选择。
- 打开 `/tracks`（顶栏「赛道地图」）看系统认出了哪些赛道，每条都画出形状图
- 名字不对就改：改完点「保存」，或名字本来对就点「✓ 已记录」
- 认领结果写进 `data/tracks.json`，**同赛道所有场次（含历史）一起生效**
- 没认出来的名字会标「自动识别·待确认」——那是按圈长猜的（候选来自
  [ddm999/gt7info](https://github.com/ddm999/gt7info) 的 course.csv，
  只含长度/弯道数、没有几何数据），圈长相近的不同赛道确实会猜错，
  所以以你确认为准
- 想批量补：用 `POST /api/v1/tracks/register` 一次标注（算指纹 → 挂靠 → 写名）

## 🧩 工作原理

```
PS5 (UDP :33740, 60Hz, Salsa20 加密)
  │
  ▼
gt7-recorder ── 心跳保活(5s) ──► PS5
  │  逐包解密 → 字段解析 → 场次判定 → jsonl 落盘
  ▼
data/status.json（最新帧 + 600帧环形缓冲 + 轨迹 + 圈速）
  │
  ▼
gt7-dashboard ── HTTP :8787 ──► 浏览器仪表盘 / 公开 API v1
```

关键实现细节（都写在代码注释里）：

- **解密**：Salsa20，key = `"Simulator Interface Packet GT7 ver 0.0"` 前 32 字节，
  nonce = `[iv ^ 0xDEADBEAF, iv]`（iv 在包偏移 0x40），
  解密后校验 magic `0x47375330`（小端 = `b"0S7G"`，不是 ASCII 直读！）
- **心跳保活**默认每 5 秒发送 `--packet-type` 选定的单字节心跳。`--probe` 会在启动时立即发送一轮，后续仍按周期发送。只有收到有效遥测才更新来源与连接状态。
- 回送的心跳和无效包不会阻止断流切场。暂停时的有效重复帧维持连接，录制文件中不会重复写入。
- **场次切分**：以「离赛道持续 15 秒」为主边界（按墙上时钟检查，
  因为菜单里重复帧会被去重），圈数重置与包流超时作辅助
- **字段偏移**：与 [InvoGT] 的 `createTelemetryPacket` 逐字段对齐并实测验证

### 四种包格式能拿到什么

GT7 用**心跳字符**决定发哪种包（本项目 `--packet-type` 就是改这个字符）。
差别不是"多几个字段"，而是**有没有某一整类数据**。

下表**全部是实测的**（2026-10-22/23 真机抓包：10783 帧 C、21175 帧 C、11436 帧 B）：

| 能力 | A（296B） | B（316B） | `~`（344B） | C（368B，1.68+） |
|---|:---:|:---:|:---:|:---:|
| 速度 / 转速 / 档位 / 踏板 / 坐标 | ✅ | ✅ | ？ | ✅ |
| 四轮温度 / 悬挂 / 轮速 | ✅ | ✅ | ？ | ✅ |
| 名次 / 车数 / 官方圈速 | ✅ | ✅ | ？ | ✅ |
| 直接测得的加速度 `sway` / `surge` | ❌ | ✅ | ？ | **✅** |
| 方向盘转角 / 角速度 | ❌ | ✅ | ？ | **✅** |
| 前轮转角 `wheelSteeringAngle[2]` | ❌ | ❌ | ？ | ✅ |
| 轴距 `wheelBase` | ❌ | ❌ | ？ | ✅ |
| **每轮路面 `surfaceType[4]`** | ❌ | ❌ | ？ | ✅ |
| 赛事组别 `carCategory` | ❌ | ❌ | ？ | ✅ |
| 能量回收功率 | ❌ | ❌ | ？ | ❌ |
| 对手车辆的位置 / 速度 / 身份 | ❌ | ❌ | ？ | ❌ |

> ✅ **本版默认请求 C 包**。实测 **C ⊃ A、C ⊃ B**（C 里也有 B 那五个 float），
> 所以"想要三轴加速度"不需要切 B —— 切 B 反而会丢掉路面和前轮转角。
>
> ？ = `~` 包**解不开**（换了 key/nonce，全扫零命中，见下文），所以不知道它有什么。
> 它相比 A 只多能量回收（混动/电车才非 0），收益太低，**决定不做**。
>
> 最后一行是真的协议限制：GT7 从不广播其他车辆的任何信息，
> 所以"某人在我前面 0.3 秒"这类数据拿不到，只能从名次变化间接推断。

## 📁 项目结构

```
gt7-recorder.py        遥测接收 / 解密 / 场次判定 / 落盘
gt7-dashboard.py       Web 仪表盘 + 公开 API v1（含赛道识别 /tracks 页）
gt7_storage.py         录制关闭记录 / 归档校验 / 回收站 / 中断对账
gt7_maintenance.py     离线维护命令（gt7-recorder.py storage）
gt7_laps.py            录制、列表和历史分析共用的冲线、加油与能耗规则
gt7analysis.py         离线分析：圈速 / 分段 / 滑移 / 走线偏差 / 圈剖面 / 事件
gt7-decrypt/           Salsa20 解密器（Go，静态编译）
gt7-diagnose.py        收包诊断工具
gt7-event-detector.py  事件检测（10 类：打滑 / 急刹 / 超车 / 进站 / 压路肩…）
API文档.md             公开 API 完整文档（= GET /api/v1/docs）
docs/index.html        项目宣传页（GitHub Pages 源）
docs/架构与运维.md      数据流 / 模块边界 / 故障排查 / 部署回滚
wiki/                  Wiki 的源（协议与字段 / 事件类型 / 部署与运维 / FAQ）
tools/sync_wiki.py     把 wiki/ 同步到 GitHub Wiki（改内部链接 + 增删页）
wiki/                  协议与字段 / 事件类型 / 部署与运维 / FAQ
tests/                 pytest 回归测试
tools/capture_raw.py   原始包抓包器（不解析，先拿到字节再说）
tools/analyze_surface.py    从抓包里找路面材质这类"小整数/字符数组"字段
tools/analyze_b_packet.py   B 包那 5 个 float 是什么：逐项对拍
tools/analyze_capture_c.py  C 包字段的符号与语义（转角/加速度）
tools/brute_tilde.py   `~` 包 nonce 规则的暴力扫描（结论：解不开）
tools/probe_fields.py  协议字段探针
tools/deploy.sh        从 ghcr 拉镜像并切换（带 --no-deps 保护录制）
```

## ❓ FAQ

**收不到数据？**
1. PS5 与服务器必须在同一网段，且 PS5 已开启 GT7 遥测上传
2. 仪表盘顶部「包格式」计数在涨但「采样」为 0 → 车辆未开动，跑起来即记录
3. 服务器防火墙放行 UDP 33739/33740

**暂停时数据不动？**
正常。GT7 暂停时物理冻结但仍以上报（速度 0/怠速），界面会显示「⏸ 游戏已暂停」。

**左转时 G 力球往右漂，是不是标反了？**
不是。球画的是**离心方向**——你被甩向弯外的那一侧，和真车体感一致，
也和界面上那个「碗」的比喻一致（车往左转，球被甩到碗的右边）。
数值口径是「横向 G 为正 = 左转」（实测：横向 G 为正时右侧两轮走外圈、转得更快）。
🔴 别去翻这个符号：一翻，G-G 图、事件里的转弯曲率、方向盘转角的符号会跟着全错。

**「路面」那行不显示 / 显示出没见过的字母？**
不显示 = 你用的是 A/B/`~` 包，**格式 C 才有**每轮路面（默认就是 C，
除非你手动改过 `GT7_PACKET_TYPE`）。显示出没见过的字母是正常的：
GT7 的路面字符不止 `T`/`C`/`G`，实测还有小写 `s`（砂石/泥地）。
没见过的会照原样显示（棕色格子），右侧读数给「非铺装」。

**为什么没有前轮转角？**
同样只在**格式 C** 里有（`0x160`/`0x164`）。而且包类型在「进入赛道」那一刻
就锁定了——改了 `--packet-type` 不重进赛道不生效。

**想锁定 PS5 的 IP？**
compose 里加 `--ps5 192.168.x.x`（默认 auto 自动发现）。

**赛道名字认错了 / 显示「自动识别·待确认」？**
正常——名字是按圈长猜的，圈长相近的不同赛道确实会猜错。去 `/tracks`
改成正确的名字点「保存」，同赛道所有场次会一起更正。形状图（指纹）本身
不会认错，认错的是名字。

**历史场次里的记录消失了？**
先看回收站（页面下方）；异常场次（没有完成圈 / 唯一圈 <20s 的菜单、停车场残片）
会在加载时自动移到回收站，保留期内可一键恢复。

**车型显示成 `CAR-ID-3656` 这种？**
那是社区车型表还没收录的车（数字码是 GT7 自己在遥测包里下发的，一定准；
缺的只是「码 → 名字」这一张表，来自 [ddm999/gt7info](https://github.com/ddm999/gt7info)）。
在数据目录放一张 `data/cars_extra.csv` 就能补上，格式和主表一样
`ID,ShortName,Maker`，**它优先于社区表**：

```csv
ID,ShortName,Maker
3656,Xiaomi Vision Gran Turismo,
```

改完重启服务即生效。仓库 `helper/cars_extra.csv` 是这份补充表的种子，
重跑下载脚本时若目标目录还没有补充表会自动带上它。

**想更新车型表？**
`python helper/download_cars_csv.py ./data`（重新拉社区最新表，
不会覆盖你已有的 `cars_extra.csv`）。
### 格式 C 的字段表（实测偏移，GT7 1.72）

v1.7.0 起默认请求 C 包。它包含 A 包的全部字段（rpm / speed / lap / flags /
position / velocity / gear / throttle / brake 全部逐项对过），并额外多出这些：

| 字段 | 偏移 | 实测值 / 说明 |
|---|---|---|
| `surfaceType[4]` | `0x158` | **4 个 ASCII 字符**（FL/FR/RL/RR）：`T`铺装 `C`路肩 `G`草地 `s`砂石（小写） |
| `wheelSteeringAngle[2]` | `0x160/0x164` | 左右前轮转角，弧度，±0.17（约 ±10°）；两轮互相关 0.965；**正 = 左转** |
| `wheelBase` | `0x168` | 轴距，2.890~2.907 m |
| `carCategory` | `0x16C` | 组别，ASCII 字符串（实测 `GR1` / `GR3` / `GRN`） |
| `steeringWheelAngle` | `0x128` | 方向盘转角，弧度，峰值 ±2.6（±150°）＝前轮的 ~15 倍（转向齿比） |
| `steeringAngularVelocity` | `0x12C` | 方向盘角速度，与 `0x128` 的差分相关 +0.99 |
| `sway` / `surge` | `0x130/0x138` | 横向 / 纵向加速度，m/s²。**格式 B 也有这两个** |
| `heave`？ | `0x134` | **含义未定**：与 angVel_x 相关 +0.95、压路肩反而变小 → 不导出 |

已验证 `wheelSteeringAngle` 是真的：它和「三点曲率反算的转向角」**幅度相关
r=0.789**。`sway` / `surge` 用语义验的：全油门均值 +4.4~5.2、刹车 −20~−21 m/s²。

🔴 `surfaceType` **不是**社区文档写的 `int32[4]`，是 4 个字符 —— 照整数去找
会一无所获（这条坑踩了两天）。`TCTC` 与 `CTCT` 成对出现，正好是「压右/压左路肩」。

**C 包与 A 包互斥**——一次只能收一种。代价是多 72 字节带宽，
换来路面 / 前轮转角 / 轴距 / 组别。

想切回 A（GT7 < 1.68 才需要）：

```bash
GT7_PACKET_TYPE=A docker compose up -d --no-deps gt7-recorder
```

顺带一个解密上的坑：**C 包的 IV mask 是 `0xDEADBEEF`，A/B/`~` 是 `0xDEADBEAF`**——
就差一个字母。解密器现在两个都试，靠 magic 自己判断。

### `~` 包（344 B）：**确认存在，但解不开 —— 暂不支持**

那次抓包顺手留了 11945 个 `~` 包（发往 33739，60 Hz，长度恒定 344），
确认了社区文档的 344 才对（本文件早先按 332 写是错的）。但它**用任何已知规则
都解不开**：`tools/brute_tilde.py` 把「IV 偏移 0…336 × 16 个 mask ×
nonce 两种顺序 × 密文起始 0/4/8」全扫了一遍，magic 一次都没命中
——说明它换了 key，或换了 nonce 的来源，不是改个常量就能对齐的。

值不值得继续啃：`~` 相比 A **只多 `energyRecovery`（和 `throttleFiltered`）**，
而 `energyRecovery` 只有混动/电车非 0。实测这台车是 GR1 燃油车，全程恒 0。
所以这条先挂着，等真有人要用混动数据再说。

## 🙏 致谢

- [ddm999/gt7info](https://github.com/ddm999/gt7info) — **车型 / 赛道 / 轮胎参考数据**。
  本项目用到它多张表：
  - `_data/db/cars.csv`（车辆 ID → 车名）：由 `helper/download_cars_csv.py`
    下载到 `data/cars.csv`，用来把遥测里的 `carCode` 显示成车名。
    自动更新地址：<https://ddm999.github.io/gt7info/data/db/cars.csv>
  - `_data/db/course.csv`（赛道 ID / 名称 / 长度 / 弯道数）：共 122 条，
    已内置进 `gt7analysis.py`，用于按圈长候选赛道名（内置而非运行时下载，
    是为了纯内网也能认赛道）。
  - `_data/db/maker.csv`（厂商 ID → 品牌 + 国别）、`_data/db/cargrp.csv`
    （车辆 ID → 赛事组别 `Gr.1`~`Gr.4`/`Gr.B`/`Gr.X`）：均已**内置**进
    `gt7analysis.py`，驱动车型名片里的品牌与组别徽章。
  - 赛道 BoP 档位（`course-bop` 社区标注）与官方赛道 logo（`img/track/*.png`，
    游戏素材、**不随仓库分发**，需 `helper/download_track_logos.py` 按需拉取）。
  - 轮胎寿命与湿地特性（`tyre-wear` / `wet-tyres` 社区实测），汇总进
    `GET /api/v1/tyres` 作为**参考值**（非遥测）。
- [InvoGT](https://github.com/InvolveDanny/InvoGT) — 字段偏移的权威参考
- [go-gt7-telemetry](https://github.com/snipem/go-gt7-telemetry) — 解密参数
- [Nenkai/gt7-udp](https://github.com/Nenkai) — 早期协议逆向

## 许可

[MIT](LICENSE)
