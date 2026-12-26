<div align="center">

<img src="docs/images/logo.png" width="96" alt="校园网守护图标">

# 校园网守护 · Glass 版

**深圳大学校园网自动重连与 UU 远程连接保护**

[![Release](https://img.shields.io/github/v/release/yjie20010419-ship-it/SZU-Guardian-Glass?label=下载&color=1f6feb)](https://github.com/yjie20010419-ship-it/SZU-Guardian-Glass/releases/latest)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Windows](https://img.shields.io/badge/Windows-10%20%7C%2011-0078D4?logo=windows11&logoColor=white)](https://www.microsoft.com/windows)
[![Qt](https://img.shields.io/badge/UI-PySide6-41CD52?logo=qt&logoColor=white)](https://doc.qt.io/qtforpython-6/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

[下载](#-快速开始) · [功能](#-功能一览) · [工作原理](#-工作原理) · [常见问题](#-常见问题) · [从源码构建](#-从源码构建)

<img src="docs/images/status.png" width="760" alt="状态页：校园网已连接，正在守护">

</div>

---

## 💡 它解决什么问题

电脑连着校园网，偶尔会遇到认证页显示“已在线”，外网却一直打不开。v1.1.3 会同时检查认证状态和实际联网能力。认证明确失效时仍会尽快重连。教学或办公区的会话仍在线时，只有直连复核确认外网持续整体中断、且能确认这是账号唯一的本机会话，才会限次尝试重新登录。

**这不能保证恢复。** 如果学校出口故障，或认证服务始终只回复“已在线”，程序会继续检测并延后尝试。它不会主动登出或强制其他设备下线。

## ✨ 功能一览

<table>
<tr>
<td width="50%" valign="top">

### 🌐 校园网
- 支持教学或办公区（深澜 SRun）和宿舍区（ePortal）
- 认证在线时的重试限于 SRun。本机至少连续 3 次确认整体异常，且持续满 5 分钟，提交前再复核
- 检测异常后按 30、60、120 秒的节奏复查，不超过设置的正常间隔
- 网卡地址变化、睡眠唤醒或点击“立即检测”可以提前检测

</td>
<td width="50%" valign="top">

### 🖥️ UU 远程
- 提交过登录请求且外网恢复后，按开关检查 UU
- 已有连接、查询不完整或无法确认空闲时，保留当前进程
- 确认离线且复核通过时，本轮最多自动重启一次，并检查是否重新连上服务器
- 手动重启需要先暂停守护并确认，会中断正在使用的远程连接

</td>
</tr>
<tr>
<td valign="top">

### 🛡️ 安全与抗干扰
- 直连模式绑定物理网卡，核对网关与这块网卡使用的域名解析服务（DNS）
- 教学或办公区只用原 SRun 认证地址，严格校验 HTTPS 证书，不跟随跳转
- 使用 Windows 的 DPAPI 加密保存密码

</td>
<td valign="top">

### 📋 诊断与记录
- 记录设备数、地址匹配数、登录时间、故障持续时间及暂缓原因
- 正常时每小时只写一句汇总，出事时详细记录
- **掉线统计**：今天掉了几次、共多久、最长一次，以及近 7 天的情况

</td>
</tr>
</table>

## 📸 界面

下方图片展示界面布局，使用演示数据。请以下载版本的实际界面和版本号为准。

<table>
<tr>
<td width="50%" align="center"><img src="docs/images/records.png" alt="记录页"><br><sub><b>记录页</b>：掉线统计 + 当天完整日志（重启程序也不会丢）</sub></td>
<td width="50%" align="center"><img src="docs/images/settings.png" alt="设置页"><br><sub><b>设置页</b>：账号密码、主题色、守护选项、UU 远程和各个文件夹</sub></td>
</tr>
</table>

**主页是一个大圆环**：环里写着当前状态，圆环本身就是到下次检测的倒计时，检测时会转圈。下面三张卡片是今日在线率、今日掉线次数和 UU 远程的连接数，最底下一行轮流播报最近的事件。

**顶部的“灵动岛”** 平时是一条小胶囊，显示状态和倒计时；鼠标移上去或者状态变化时，它会弹性展开，露出小圆环和“立即检测 / 暂停”按钮。

**颜色可调**：设置页里有 6 个预设主题色，也可以拖动色相条选任意颜色，背景光斑、按钮、标题渐变和鼠标光晕会一起变。掉线时整个页面会过渡成淡红色。鼠标在卡片上移动时，卡片会跟着亮起一片柔光。

<div align="center">
<img src="docs/images/themes.png" width="820" alt="灵动岛展开、薄荷绿主题、掉线状态和设置页">
<br><sub>灵动岛展开 · 薄荷绿主题 · 掉线时的样子 · 设置页</sub>
</div>

键盘快捷键：<kbd>1</kbd> <kbd>2</kbd> <kbd>3</kbd> 切换状态/记录/设置页，<kbd>R</kbd> 立即检测，<kbd>P</kbd> 暂停守护，<kbd>U</kbd> 重启 UU 远程。

托盘图标上的小圆点也表示状态：🟢 正常 · 🔴 掉线 · 🟠 检测中 · ⚪ 已暂停。

## 🚀 快速开始

1. 到 [Releases](https://github.com/yjie20010419-ship-it/SZU-Guardian-Glass/releases/latest) 下载 `SZU-Guardian-Glass-v1.1.3.exe`（单文件，约 30 MB，不用安装）。
2. 把 exe 放到一个**长期保留**的位置，双击运行。
3. 打开左侧“**设置**”，填写**学号**和**统一身份认证密码**，选择所在的网络区域，检测间隔建议 3～5 分钟，点“**保存**”。
4. 如果开着代理软件，保持“**检测与认证强制直连**”开启。
5. 回到“**状态**”页，点击“**开始守护**”。关掉窗口后，程序会留在托盘里继续运行。
6. 按需要开启“**重连后重启 UU 远程**”。如果还需要重启后台服务，在“UU 远程”里点“**授权完整重启**”并确认 Windows 提示。依靠 UU 维持关键远程连接时，建议关闭自动重启选项。

**从旧版升级** 请在托盘右键菜单点“退出程序”，等它正常退出。备份旧文件后，用新版替换原位置的程序并保留原文件名，再启动一次。无需删除已有设置或日志。

> [!IMPORTANT]
> 先把 exe 挪到最终位置，再打开“开机启动”。开机启动记录的是 exe **当前**的路径，之后再挪动就会失效。

> [!TIP]
> 运行前可用以下命令核对下载文件，并与同一发布页的 `SHA256SUMS-v1.1.3.txt` 比较。
> ```powershell
> Get-FileHash .\SZU-Guardian-Glass-v1.1.3.exe -Algorithm SHA256
> ```

## 🔍 工作原理

### 教学或办公区如何判断

| 检测结果 | 程序会怎么做 |
| --- | --- |
| 认证明确失效 | 核实网卡、网关和认证地址后，按原流程尽快尝试登录 |
| 认证在线且外网正常 | 微软、华为、vivo 三家中至少两家按预期响应，按日常间隔继续监控 |
| 只有部分地址可达 | 继续检测，不刷新已在线会话。仅有一家或一个 HTTPS 检测通过也会阻止刷新 |
| 认证在线且外网持续整体中断 | 检查下方所有条件，通过后才尝试正常登录，不先下线 |
| 状态不明、证书异常、网卡变化或无法确认校园网 | 暂缓登录，记录原因并复查 |

**在线时必须同时满足以下条件。**

1. 已启用“检测与认证强制直连”。物理网卡、网关、网卡 DNS、校园认证服务及本机地址都能核实。服务报告的账号与已保存账号匹配，在线设备只有本机，登录时间可确认。
2. 三家 HTTP 检测和华为、vivo 的 HTTPS 复核均超时或被原校园认证入口拦截。首次异常和提交前都重新建立连接复查。仅有 DNS 错误、虚拟地址或可疑返回时不尝试。
3. 至少连续 3 次、持续满 5 分钟。间隔不足 20 秒的重复请求不增加次数，间断超过 210 秒或实际网卡、会话变化后重新计时。立即检测不会跳过等待限制。
4. 仍有重试额度。在线刷新失败后，最早分别隔 10、30、60 分钟再试，之后至少间隔 60 分钟。一次持续故障每 6 小时最多 3 次，跨故障每 6 小时最多 6 次，全部自动认证每小时最多 4 次。明确拒绝后暂停该凭据的自动尝试，直到更新凭据。计时和限额保存在当前进程内。

登录服务回复“已在线”或“成功”后，仍以实际外网复测为准。若服务连登录需要的挑战值也没有提供，程序不会拼凑请求，稍后按限制重试。宿舍区不使用这套在线刷新逻辑。

### 模块关系

```mermaid
flowchart LR
    UI[ui.py<br/>主界面 / 托盘] <-->|事件队列| M[monitor.py<br/>后台监控循环]
    NW[net_watch.py<br/>网卡变化监听] -->|立即检测| M
    M --> N[network.py<br/>检测与认证流程]
    M --> R[recovery.py<br/>连续计时与重试限制]
    N --> R
    N --> S[srun.py<br/>SRun 协议]
    N --> D[direct_network.py<br/>网卡绑定 + 直连 DNS]
    M --> UU[uu_remote.py<br/>UU 重启与上线确认]
    M --> LG[local_log.py / log_policy.py<br/>日志与精简]
    LG --> OS[outage_stats.py<br/>掉线统计]
```

## 📁 文件位置

程序和数据可以分开存放。数据默认放在 `E:\Apps\SZU-Guardian`（没有本地 E 盘时放在 `%LOCALAPPDATA%\SZUNetworkGuardian`）：

```text
E:\Apps\SZU-Guardian\
├─ Config\   config.json（密码已加密）、appearance.json、log_location.json
├─ Logs\     guardian-YYYY-MM-DD.log，保留 7 天
└─ Cache\    exe 运行时的解压目录，正常退出后自动清空
```

| 内容 | 由什么决定 | 修改后 |
| --- | --- | --- |
| 配置 | 用户环境变量 `SZU_GUARDIAN_DATA_DIR` | 立即生效，旧设置一起搬过去 |
| 日志 | 配置文件夹里的 `log_location.json` | 立即生效，旧日志一起搬过去 |
| 缓存 | 用户环境变量 `SZU_GUARDIAN_CACHE` | 下次启动生效 |

三个位置都可以在“设置”页修改。exe 是单文件程序，每次启动先解压到缓存目录；如果程序被强制结束，残留文件会在下次启动时自动清理，也可以在设置页手动清理。旧版本用过的位置（v1.0.0–v1.0.2 的 `E:\Apps\Cache|Config|Logs\SZU-Guardian`、C 盘的 `%LOCALAPPDATA%`）会在启动时自动迁移。

## ❓ 常见问题

<details>
<summary><b>为什么显示“已在线”却没有立即重登？</b></summary>

短暂抖动、部分检测地址不可达、多台设备同时在线或无法核实本机会话时，重新登录可能无效，还可能影响现有连接。可以在“记录”页查看本轮跳过的原因和下一次允许尝试的时间。
</details>

<details>
<summary><b>开着 Clash / FlClash 会有影响吗？</b></summary>

建议保持“检测与认证强制直连”开启。程序会使用物理网卡和它的 DNS。无法排除虚拟网卡或代理干扰时会暂缓刷新。
</details>

<details>
<summary><b>怎么保护正在使用的 UU 远程连接？</b></summary>

UU 的历史连接不会阻止校园网重连。提交过登录请求并测通外网后，程序才按开关检查 UU，30 分钟内不会重复操作。初步检查三次，每次相隔约 10 秒。查找启动路径、复核网卡和进程后，操作前再查一次连接。发现连接、进程身份改变、信息不完整或最后复核超过半秒，就跳过自动重启。

自动重启依赖 [Windows 提供的进程序号](https://learn.microsoft.com/en-us/windows/win32/api/winternl/nf-winternl-ntquerysysteminformation)，用来识别进程号被复用的情况。系统不支持或查询失败时跳过自动重启。最后检查和系统执行停止是两个操作，期间刚接入的远程连接仍可能受影响。需要持续远程访问时，可关闭自动重启。
</details>

<details>
<summary><b>再次双击 exe 会开两个吗？</b></summary>

不会。程序只允许运行一个实例，再次打开时会直接切换到已经在运行的窗口。
</details>

<details>
<summary><b>密码安全吗？</b></summary>

密码由 Windows DPAPI 加密保存在本机。教学或办公区的 SRun 使用 HTTPS 并校验证书。原宿舍区 ePortal 登录入口仍使用 HTTP，无法提供相同的传输保护，请只在可信的校园网络中使用。
</details>

## 🛠️ 从源码构建

需要 Windows x64 和 Python 3.10 以上（当前用 3.14 构建）。

```powershell
.\build.ps1               # 第一次：创建 .venv-build、安装依赖、跑测试、打包
.\build.ps1 -SkipInstall  # 之后：跳过安装依赖
```

打包配置在 `guardian.spec`：单文件、解压到 `%SZU_GUARDIAN_CACHE%`，并去掉用不到的 Qt 组件（软件 OpenGL、翻译文件、多余插件）。成品是 `dist\SZU-Guardian-Glass.exe`，约 30 MB。

只运行自动化测试，详见[测试说明](VALIDATION.md)。

```powershell
.\.venv-build\Scripts\python.exe -m unittest discover -s tests
```

<details>
<summary><b>项目结构</b></summary>

```text
szu_guardian/
  network.py         检测与认证流程、诊断信息
  recovery.py        连续异常计时、并发控制与重试限制
  srun.py            SRun 协议（含在线设备解析）
  direct_network.py  物理网卡绑定与直连 DNS
  monitor.py         后台监控循环
  net_watch.py       网卡地址变化监听
  uu_remote.py       UU 远程重启与上线确认
  log_policy.py      日志精简规则
  outage_stats.py    掉线统计
  local_log.py       本地日志
  cache_dir.py       运行时解压目录
  data_dir.py        配置文件夹
  single_instance.py 防止重复运行
  glass.py           主题色、背景、毛玻璃卡片、圆环、灵动岛等自绘控件
  motion.py          开关等动画控件
  ui.py              主界面
tests/               自动化测试
docs/images/         README 用的截图（界面演示数据，不含真实账号）
guardian.spec        打包配置
```
</details>

## 🔒 隐私

- 源码和 exe 里没有预设任何账号或密码；测试和截图里的 IP 都是示例地址。
- 新的认证诊断只记录设备数量、地址匹配数量和登录时间等信息。早期日志可能含设备地址，分享前请先检查并脱敏。
- 不要把 `config.json` 上传到公开的地方。

## 🙏 致谢

- [ackness/szu-autoconnect](https://github.com/ackness/szu-autoconnect)、[Sleepstars/SZU-login](https://github.com/Sleepstars/SZU-login)、[vidar-team/srun-login](https://github.com/vidar-team/srun-login)：校园网认证流程和 SRun 协议的参考实现。

第三方组件和许可说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 和 [COMPONENTS.md](COMPONENTS.md)。

## 📄 许可证

[MIT License](LICENSE)。仅用于维护本人账号的正常校园网连接，请遵守学校的网络管理规定。
