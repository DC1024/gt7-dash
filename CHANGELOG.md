# 更新日志

> 本文件由 `python tools/gen_changelog.py` 从 git 历史生成，**不要手改**。
> 提交信息遵循 `type(scope): 描述`，脚本按 type 分组。
> 分段依据是 `gt7_version.py` 的版本变更（不是 tag —— tag 各机器不一致）。

## v1.10.3

### 新增
- add optional pinned Coach service with isolated data（`deploy`）
- integrate transport for the unified Coach dashboard
- integrate ui for the unified Coach dashboard
- integrate live-layout for the unified Coach dashboard
- build optional pinned offline Coach companion and verify frozen audio（`windows`）
- 在统一设置页编辑播报上限和打滑阈值（`coach`）
### 修复
- 主动心跳收到遥测时报告成功并返回零（`diagnose`）
- 归档与回收站保留天数拒绝布尔值并保留原设置（`settings`）
- expose health and readback endpoints for deployment checks（`coach`）
- ignore synthetic merge commits in PR checks（`changelog`）
- declare ARG VERSION inside gobuild stage（`docker`）
- 保护录制场次并修正实时遥测、圈速和能耗分析
### 文档
- describe unified Coach endpoints and polling semantics（`api`）
### 工程
- 准备 v1.10.3 补丁版本（`release`）
### 工程
- add Go decryptor checks, Docker smoke test, Dependabot, and Node 24 actions
- upgrade workflow actions and switch dependabot prefix to deps

## v1.10.2

### 新增
- 优先使用离线预设语音包 Web Audio 无缝拼接播报（`coach`）
- 新增独立语音 / TTS 设置页面 (/tts)（`coach`）
### 修复
- 移除 test_coach_xss.py 硬编码本机用户路径（`tests`）
### 文档
- 修正横向 G 的符号说明 —— 正值是左转，球往右漂是有意的
- 按当前状态重写 README / 宣传页，并新建 wiki/
- 重做宣传封面 —— 旧图里烤死的「38 个公开接口」已经过期（`promo`）

## v1.10.1

### 修复
- 路面遇到没见过的字符要照原样显示，别变成问号（`ui`）

## v1.10.0

### 新增
- 压路肩事件（B4c）—— 靠格式 C 的 surfaceType 逐轮判定（`events`）

## v1.9.0

### 新增
- 路面材质 + 改用游戏直接给的 G 力（一次抓包解决两个悬案）

## v1.8.1

### 修复
- 选 `~` / `B` 包时启动就说明"会没数据"（实测 ~ 解不开）（`recorder`）

## v1.8.0

### 新增
- 实时界面画出前轮转角（格式 C 独有）（`ui`）

## v1.7.0

### 新增
- 默认包类型从 A 换成 C —— C 是 A 的超集（实测验证）

## v1.6.1

### 新增
- 包类型可用 GT7_PACKET_TYPE 切换（默认 A）（`compose`）
### 修复
- docker.yml 把版本号烧进 Go 解密器（`ci`）
### 文档
- 把 CHANGELOG 的正确提交顺序写进报错和手册
### 工程
- v1.6.1 —— Dockerfile 多阶段构建修复（`release`）

## v1.6.0

### 新增
- 格式 C（368B）解密 + 三个新字段 —— 根因是 mask 差一个字母（`A7`）
### 修复
- Dockerfile 改为镜像内编译 Go —— 之前改了 .go 完全不生效（`build`）
- Dockerfile 用 Go 1.26（go.mod 要求），并加测试防脱节（`build`）

## v1.5.2

### 新增
- 抓包器 capture_raw.py —— 第 4 批的前置（不改 recorder）（`tools`）
### 修复
- 同一场次的 .jsonl 与 .jsonl.gz 被算成两场（`tracks`）
### 文档
- 版本横幅升到 v1.5.2（CI 的版本一致性门禁逮到的）（`readme`）
- 抓包器补两条实测结论（`tools`）

## v1.5.1

### 新增
- 参考走线 —— 从历史最快圈合成"你在这条赛道的典型走法"（`e2`）

## v1.5.0

### 新增
- 架构运维手册 + /api/state?full=1 + 修正 CORS/容差文档（`p3`）

## v1.4.3

### 修复
- 场次索引落盘，修复「历史场次」页冷启动转圈 25 秒（`sessions`）
- gen_changelog 在 Windows 上用 cp936 解码 UTF-8，中文提交直接崩（`release`）
- stdout 在 Windows 上是 cp1252，print 中文直接抛异常（`release`）

## v1.4.2

### 修复
- checkout 需要完整历史与 tag，否则 CHANGELOG 检查必然红（`ci`）
### 测试
- v1.4.2 之前的提交没有 CHANGELOG.md，跳过而不是报错（`changelog`）

## v1.4.1

### 新增
- 标定降级 / 赛道候选可点选 / 事件阈值可调（`v1.4.1`）

## v1.4.0

### 新增
- 补齐超车 / 进站 / 最快圈三类事件（6/10 → 9/10）（`v1.4.0`）

## v1.3.9

### 工程
- 修正协议认知错误、删除死代码、统一部署根目录（`v1.3.9`）

## v1.3.8

### 修复
- ruff.toml 的 extend-exclude 放错层级，lint 门禁 0 秒挂掉（`ci`）
- Go 版本注入在 PowerShell 下拿到空串，改为显式 bash（`release`）
### 工程
- G1/G3/G8 —— CI 门禁、版本单一真源、部署脚本化（`release`）

## 早期（无版本文件）

### 新增
- #J 教练面板加打滑三档预设下拉+阈值微调滑块（`ui`）
- #H 云措辞三框(base_url/key环境变量名/模型名)+服务商预设一键填入（`ui`）
- #G 播报面板分组下渲染细分小类开关（`ui`）
- 内置 GT7 赛道表自动命名 / 胎温卡选胎三色 / 参考圈来源可点跳转
- 四轮卡支持就地编辑胎温窗口并保存（`dash`）
- 历史场次列表新增「地图」列（每行缩略轨迹）（`dash`）
- 历史列表地图列性能优化（轻量分组+磁盘缓存）（`dash`）
- 赛道库一键标注端点（补齐 GT7 赛道库主入口）（`dash`）
- add track map manager and trash preview（`dash`）
- 圈速优先用 GT7 官方 last_lap_ms（P0/A1）（`analysis`）
- 距离基准改用几何弧长（A2）（`analysis`）
### 修复
- #C 复审 语音开关实心橙红+呼吸闪烁更显眼; #5 复审 服务无响应判定 300ms→1s 滤掉假抖动（`ui`）
- applyCloudPreset 只填端点与 key 变量名，模型名不预设由用户自填（`ui`）
- 教练卡「播报历史」默认收起 —— 修「教练连接后圈速列表被顶出屏幕」（`ui`）
- 修 render() 的 ReferenceError（avg 未定义）—— 圈速列表/曲线/轨迹/G-G 跑完首圈后全部冻结（`js`）
- 自动命名打「自动识别」标记 —— 圈长相近的不同赛道会认错（`track`）
- 前端 render 异常不再静默吞掉（`dash`）
- P0 三项——死循环 DoS / exe 缺事件检测器 / 跨站写入防护（`security`）
- 修正走线偏差 inside 判定的符号反转（`analysis`）
- 回收站保留期清理漏掉 .jsonl.gz（`recorder`）
- 修复帧缓存计数只增不减导致的缓存退化（`dashboard`）
- 用距离口径判定圈完整性，残圈不再被保留（`analysis`）
- 分析层接入距离判据，残圈不再成为最快圈/参考圈（`analysis`）
- 休眠/时钟跳变后切场，两场比赛不再写进同一文件（`recorder`）
- 回收站文件名两处转义补全（`web`）
- 给 ThreadingHTTPServer 加并发上限（`web`）
- 批内时间戳重建，G 力不再归零、距离不再丢段（`recorder`）
- 重复帧只刷新 last_rx_t，不再推进数据时刻 t（`recorder`）
- 后台 10Hz 刷新状态文件，慢速消费者不再拿到断档窗口（`dashboard`）
- 批内时间重建保证严格递增，修复圈长被放大约 40%（`recorder`）
### 性能
- 状态文件改为增量协议（schema 2），写入量降 13 倍（`status`）
- 实时页改为增量拉取并加请求背压（`web`）
- compare 只为参考圈/对比圈构建采样点（`analysis`）
- analyze_session 单趟聚合 + 按场次记忆化（`dashboard`）
- 帧缓存再加字节上限，避免 2.5M 帧吃掉 567MB（`dashboard`）
- 增量窗口 12→60 帧，兜住刷新延迟超过 200ms 的瞬时跳号（`recorder`）
### 重构
- 历史列表「地图」列改为赛道名文字（`dash`）
### 文档
- 首次部署必须先把 data 交给容器用户（`docker`）
### 测试
- 三处最快圈 + 公开 API 契约测试（B2/F1）（`contract`）
### 工程
- run_linux_selftest 用完清理远端临时目录（`tools`）
### 样式
- 「历史」按钮套用与「播报设置」同一档样式（此前是浏览器默认方框按钮）（`ui`）
- 参考 GT-CLASS 遥测面板重塑界面 —— 座舱底色/面板化卡片/踏板轨迹/圈速分栏表（`ui`）
### 其他
- GT7 Dash v1.0：实时遥测仪表盘 + 公开 API v1
- 场次筛选/下载、API 快速参考面板、示例 IP 改 localhost
- 顶栏导航重排（API 移至最右）+ 观感优化
- 圈间对比分析 + 车名映射 + 油量策略 + pytest 测试体系（借鉴 snipem/gt7dashboard）
- 移除误提交的 cars.csv.tmp（运行时数据，应由 helper 下载）
- 移除误提交的 cars.csv.tmp（运行时数据，应由 helper 下载）
- 回收站自动清理 + 历史场次页可调保留期
- 仪表盘新功能：引擎健康 / 比赛信息 / 换挡灯 / 悬挂展示
- 修四轮卡悬挂行挤成一串：布局移出内联样式
- 术语改名：赛道地图 → 行车轨迹，抓地力包络 → 抓地力圆
- 混动/纯电车能量统计：动力类型识别 + 电量显示 + 能量回收(扩展包)
- 修复假圈污染圈速与赛车线 + 参考圈可选 + 场次记录车型
- 文档：圈速/场次列表新增车型、圈速表、参考圈选择器说明
- 断连检测/发车位快照/加载提示/关键点对比重做 + 解析缓存
- 个性化设置面板：9 套主题预设 + 强调色/密度/单位/图表偏好
- 九项体验反馈修复：最快圈判定/图例/场次命名/回收站/曲线分面/导航/电车/暂停/表底
- 圈间差值曲线补坐标参考 + 修复赛车线断隔
- 历史场次页：异常场次标记 + 只看异常筛选 + 一键清理到回收站
- 历史场次：异常场次自动归档回收站，只看异常筛选移入回收站卡片
- 历史场次页：只看异常筛选移到回收站卡片右侧 + 补「异常」标签说明
- Windows 兼容：控制台 GBK 编码下 ⚠/emoji 打印会 UnicodeEncodeError 崩溃
- CI：新增 Windows EXE 构建 + 自动发布 Release 工作流
- 参考圈赛车线：改用踏板开度渐变色（刹车粉→红 / 油门青→绿）
- 图表点击放大 + 行车轨迹踏板/参考圈双视图 + 场次逐帧遥测可查可导
- 遥测逐帧数据：圈号菜单态哨兵归一为 0
- 遥测曲线：加十字光标读数；修油量刻度越界（100% 的量程被画成 -3~106）
- 行车轨迹双着色（踏板/G 力）+ 圈间对比自选两圈
- 文档：补 /raceline 对不存在圈号的行为（返回空 segments 而非报错）
- 测试：加内嵌 API 文档与 API文档.md 的逐字同步守卫
- 逐帧存储改列式 float64（内存降 48 倍）+ u16 哨兵归一
- 热路径：每场只算一次 O(n) 归算 + 摊平字段取值（修列式化引入的延迟回归）
- 详情页：整页渲染复用同一份圈分组（analyze_session / compare / raceline）
- 字段取值走快路：干净数字列就地取值（详情页再降 15%）
- 逐行导出走列直读（/csv 反超旧版 1.69×，整页再降 16%）
- 详情页遍历收敛：Frame 列表整场只建一次（修列式化遗留的整页 8% 回归）
- 分段计时/理论最快圈 + 轮速滑移：两个分析端点与详情页两张卡片
- 走线偏差：本圈相对参考圈的逐米横向偏移热力图
- 赛道自动识别：归一化形状指纹 + 赛道库（data/tracks.json）
- 事件检测器 bug 修复：为接入 dashboard 做准备
- 事件检测接入 dashboard：/events 端点 + 走线偏差出界段
- 详情页「事件时间线」卡 + 阈值对真实场次重标
- 进站与名次：进站检测 + stint 分析 + 实时名次时间线（详情页 + 实时页窗口）
- 修老账：u16 哨兵补漏与四轮角速度单位命名
- 性能与健壮性：memo 加锁、gzip/keep-alive、?cols=、XHR 切圈、存储归档
- 实时页断连文案改为「游戏未进入赛道」
- P0-1 胎温/悬挂进列式存储；P0-2 新增 /highlights 集锦时间轴
- tyre_abuse 胎温保留 1 位小数
- P1-1 录像与遥测时间轴锚点；P1-2 转向角探针与曲率替代
- P2 成片链路方案（文档，未开工）
- 赛道工程师（实时副驾）方案
- 新增 /profile 圈剖面端点，供赛道工程师取数（避免重复建图）
- 修「本圈已用时」口径 + 参考圈排除进行中那一圈
- 实时页新增「赛道工程师」卡片：状态 + 浏览器语音播报
- 工程师卡片：P0 语音抢占
- 实时页「赛道工程师」卡片：播报内容面板 + 纳入布局系统
- 工程师卡片「播报设置」里加云措辞模型输入框
- /profile 明说「这一圈还在跑」：meta.in_progress（给赛道工程师的判据）
- 场次列表带上 car_code：给赛道工程师的「同车判据」
- 版本号收敛到 APP_VERSION，为 v1.0.1 做准备
- README：对齐 v1.0.1
- 发行说明补上真实内容
- 修发行工作流：重推 tag 时说明不生效
- 修发行工作流：清旧 Release 那步在 Windows 上语法报错
- 发行说明：去掉 generate_release_notes，改为自己拼 compare 链接
- 发行说明：删旧 Release 不再吞错，且删完复核
- 仪表盘：语音开关按钮更显眼
- 修复 #E：服务无响应误报 + 圈速列表兜底
- 圈速兜底：用列表长度顺次编号，避免依赖 L.lap 时序错号
- coach 卡片: 删除「厂商预设 / 免费额度内」状态显示（2026-10-10 用户要求）
- 修复赛道地图页全部空白：漏调 drawAllTracks()
- 新增 tools/probe_steer_angle.py：用真实记录验证反算转角
- 补全 API 文档：接口一览列出全部 37 个端点
- 文档与宣传站同步到 v1.1.0
- 车型表外缺口可用手工补充表补：cars_extra.csv 优先于社区表
- README 致谢补上 ddm999/gt7info（车型表 + 赛道表都来自它）
- 接入 gt7info 车型/赛道/轮胎增强数据（v1.2.0）
- 修复历史场次一直转圈：frame 缓存 LRU 化 + coach fetch 超时兜底
- 修复同名假赛道：半圈识别自愈 + 0场赛道自动归档（2026-10-16 SUGO）
- gc 放宽：verified 的 0 场次空壳赛道也归档
- 宣传站嵌入 B 站实战演示视频（BV1FKnA6bEi6）
- 宣传视频上移到首屏 + 封面点击播放（非自动播放）
- 修复审查报告 P1 全部五项（XSS / 路径穿越 / selftest / CI 门禁 / coach）
