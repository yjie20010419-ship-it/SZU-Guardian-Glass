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

认证页显示“已在线”，网页却一直打不开，这时重复登录往往只会收到同样的回复。v1.2.0 会分别核对校园网认证、物理网卡直连与普通应用访问。**认证明确失效时直接登录。教学或办公区持续假在线时，先尝试一次普通刷新，确认无效才考虑注销本机，再查离线、重登并复测国内访问。**

“**主动注销后重新登录**”默认开启，支持在设置里关闭。正常运行、门户响应及时、凭据可用且安全检查全部通过时，目标是从实际断网起 **5 分钟内提交重新登录**。它可能短暂中断连接。学校出口故障、远程连接、身份不明、服务限流或仍有可用路径时，守护会延后或取消操作。请看[适用条件和时间线](VALIDATION.md)与[新版说明](RELEASE-v1.2.0.md)。

如果校园直连可用，只有应用代理持续异常，卫士会在状态页提醒检查 FlClash。它保留官方版的全部设置，不控制代理。

## ✨ 功能一览

<table>
<tr>
<td width="50%" valign="top">

### 🌐 校园网
- 支持教学或办公区深澜 SRun 和宿舍区 ePortal。宿舍区保留原普通登录流程
- 正常时定期检测。出现持续故障时根据实际探测耗时安排复查
- 在状态页选择“安全重登”可请求同一套安全复核。“暂停”可取消尚未提交的动作
- 支持网卡地址变化、睡眠唤醒及“立即检测”

</td>
<td width="50%" valign="top">

### 🖥️ UU 远程
- UU 只在后台待机，连续核验通过后可以重登。有人使用、刚连接或无法核实时暂缓
- “重连后重启 UU 远程”是另一项设置。普通登录后复测通过，才会按该选项检查 UU
- 自动重启前须确认 UU 当前无外连且可以安全操作。手动重启需要暂停守护并再次确认

</td>
</tr>
<tr>
<td valign="top">

### 🛡️ 安全与抗干扰
- 直连模式绑定物理网卡，核对网关与这块网卡使用的域名解析服务（DNS）
- 教学或办公区只用原 SRun 认证地址，严格校验 HTTPS 证书，不跟随跳转
- 保存设置时用 Windows 当前用户的数据保护功能（DPAPI）分别加密账号与密码

</td>
<td valign="top">

### 📋 诊断与记录
- 记录设备数、地址匹配数、登录时间、故障持续时间及暂缓原因
- 正常时每小时只写一句汇总，出事时详细记录
- **掉线统计**显示今天掉线次数、总时长、最长一次和近 7 天的情况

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

<table>
<tr>
<td width="50%" align="center"><img src="docs/images/guard.png" alt="主动注销后重新登录设置"><br><sub>设置里的重登选项</sub></td>
<td width="50%" align="center"><img src="docs/images/proxy.png" alt="直连可用，提示检查代理"><br><sub>只有应用路径异常时的提示</sub></td>
</tr>
</table>

主页圆环显示状态和下次检测倒计时。下方显示今日在线率、掉线次数和 UU 后台程序的对外网络连接数。待机通信也可能计入这个数字，判断是否有人远控还要看其他信号。

鼠标放到顶部“灵动岛”会展开小圆环和“立即检测 / 暂停”按钮。设置页有 6 个预设主题色和自定义色相条。掉线时界面变成淡红色，恢复后回到原来的颜色。

<div align="center">
<img src="docs/images/themes.png" width="820" alt="灵动岛和主题配色示意">
<br><sub>早期版本的灵动岛和主题配色示意</sub>
</div>

<kbd>1</kbd> <kbd>2</kbd> <kbd>3</kbd> 切换状态、记录和设置页。<kbd>R</kbd> 立即检测，<kbd>P</kbd> 暂停守护，<kbd>U</kbd> 打开 UU 手动重启确认框。

托盘上的小圆点用绿色表示正常，红色表示掉线，橙色表示正在处理或有提醒，灰色表示暂停。

## 🚀 快速开始

1. 到 [Releases](https://github.com/yjie20010419-ship-it/SZU-Guardian-Glass/releases/latest) 下载 `SZU-Guardian-Glass-v1.2.0.exe` 和同页的校验文件，按下方命令核对后使用。
2. 把 exe 放到一个**长期保留**的位置，双击运行。
3. 打开左侧“**设置**”，填写**学号**和**统一身份认证密码**，选择所在的网络区域，点“**保存**”。
4. 建议保持“**检测与认证强制直连**”开启。安全重登适用时，正常巡检最多等待 45 秒。其他模式使用设置里的检测间隔。
5. 回到“**状态**”页，点击“**开始守护**”。关掉窗口后，程序会留在托盘里继续运行。
6. 按需要开启“**重连后重启 UU 远程**”。如果还需要重启后台服务，在“UU 远程”里点“**授权完整重启**”并确认 Windows 提示。依靠 UU 维持关键远程连接时，建议关闭自动重启选项。

**从旧版升级**　先在本机确认没有正在使用的远程会话，从托盘正常退出程序，备份原 exe 和配置文件夹，再将新版放回原位置并保留文件名。原来没有主动重登选项的配置按开启处理，已明确关闭的选择会保留。首次保存设置会写入新版加密格式。若需回退，退出新版后同时恢复旧程序和原设置，保留日志和重登保护记录。

> [!IMPORTANT]
> 先把 exe 挪到最终位置，再打开“开机启动”。开机启动记录的是 exe **当前**的路径，之后再挪动就会失效。

> [!TIP]
> 运行前可用以下命令核对下载文件，并与同一发布页的 `SHA256SUMS-v1.2.0.txt` 比较。
> ```powershell
> Get-FileHash .\SZU-Guardian-Glass-v1.2.0.exe -Algorithm SHA256
> ```

## 🔍 工作原理

### 教学或办公区如何判断

| 实际观察 | 卫士的处理 |
| --- | --- |
| 认证服务明确报告本机已掉线 | 走普通登录。无需先注销 |
| 只有境外站点异常、单站异常、部分可达、解析失败或出口无法确认 | 保留现有会话。检查校园出口、域名解析或代理 |
| 物理直连可用，应用路径持续失败且可核实代理归属 | 至少三轮且满 120 秒后提示。连续两轮应用访问通过后消警。每次故障最多一次托盘通知，通知之间至少隔 30 分钟 |
| 应用仍能联网，物理直连异常 | 提示直连待核实，保留会话 |
| 已确认本机独占的 SRun 会话仍在线，国内两路持续全断 | 按下方步骤限次修复。FlClash 常驻和 UU 稳定待机本身不会阻止重登 |
| 账号、设备、网络、设置有变化，或有人远控、状态不明 | 停止本次动作。记录原因，等待新的有效证据 |

1. **持续观察。** 绑定当前物理网卡，验证地址、网关、该网卡的 DNS 和认证路由。分别对三个直连目标和两个国内应用目标发起新连接。任何可用备选地址都能阻止误注销。核验不完整时不会按全部失败处理。
2. **尝试普通刷新。** 安全重登启用时，同一网卡和会话至少连续 3 轮、持续 60 秒，间隔不足 20 秒不增加计数，间断超过 210 秒重新观察。提交前再次检查。只有实际发出普通登录并收到明确“已在线”回复，随后分别等待 2、4、8 秒复测仍全断，才进入下一步。关闭安全重登后，在线普通刷新仍需至少 3 轮且满 5 分钟。
3. **保护本机和远程连接。** 刷新后还需新的独立复核，距离上一轮失败确认至少 20 秒。核对唯一在线设备、账号、会话标识、登录时间、当前出口、凭据和远控信号。确认认证入口和登录所需的挑战值有效。在已校验证书的连接发出请求前，分别在完整国内复测前后核对同一本机会话，末次身份查询超过 1 秒时，再用新连接排除等待期间恢复的情况。短查询超时不增加断网证据。最后检查出口和远控状态。先持久保存本轮状态和 6 小时冷却，再发送请求。只调用当前本机地址的普通注销流程，不解绑或强制其他终端下线。
4. **先查离线，再登录。** 注销回复丢失也要先查状态。只有原网络和用户未变且已明确离线，才允许配对登录。提交前，在一次完整的国内路径复测前后分别核对本机仍然离线。已离线又遇到短暂采集失败或仅一路短时恢复时，先暂缓补登。仍可访问时不发送。若该路径再次中断，原会话确已离线且全部保护条件满足，才可继续原事务。最多用 300 秒重新核对，最多两次登录准备，真正的登录请求只发送一次。提交结果不明时只读复查。不要靠重启程序或删除记录重试。
5. **独立验网。** 确认新会话并测通国内两条路径才报告本次重登成功。如果只恢复一路，状态页会说明哪一路可用。若恢复窗口过期，按提示在学校认证页手动登录。尚未发出登录的同一事务也可点击“安全重登”，确认后只复核补登条件。

**限频持续有效。** 普通刷新失败后依次至少等待 10、30、60 分钟。单次持续故障每 6 小时最多刷新 3 次，跨故障每 6 小时最多 6 次。配对登录使用独立的 6 小时注销冷却，与普通认证共用每小时 4 次的上限。明确拒绝后暂停使用这组凭据，直到更新账号或密码。重复点击、重启和切换设置不能清空已使用的额度。

### 模块关系

```mermaid
flowchart LR
    UI[ui.py<br/>主界面 / 托盘] <-->|事件队列| M[monitor.py<br/>后台监控循环]
    NW[net_watch.py<br/>网卡变化监听] -->|立即检测| M
    M --> N[network.py<br/>检测与认证流程]
    M --> R[recovery.py<br/>连续计时与重试限制]
    N --> R
    N --> P[paths.py / flclash.py<br/>国内两路访问与代理识别]
    N --> G[relogin.py<br/>注销与配对登录]
    G --> O[remote_guard.py / windows_state.py<br/>远控和系统信号]
    R --> J[safety.py<br/>限频与进行中状态]
    G --> J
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
├─ Config\   config.json（保存后加密账号和密码）、appearance.json、log_location.json
├─ Logs\     guardian-YYYY-MM-DD.log，保留 7 天
└─ Cache\    exe 运行时的解压目录，正常退出后自动清空
```

| 内容 | 由什么决定 | 修改后 |
| --- | --- | --- |
| 配置 | 用户环境变量 `SZU_GUARDIAN_DATA_DIR` | 立即生效，旧设置一起搬过去 |
| 日志 | 配置文件夹里的 `log_location.json` | 立即生效，旧日志一起搬过去 |
| 缓存 | 用户环境变量 `SZU_GUARDIAN_CACHE` | 下次启动生效 |

以上三个位置可以在设置页修改。单文件程序每次启动会先解压。异常退出后，残留缓存会在下次启动时清理，也可在设置页手动清理。旧版数据目录仍支持迁移。

另有独立的本机保护记录 `%LOCALAPPDATA%\SZUNetworkGuardian\Recovery\actions.json` 和 `actions.lock`。它们记录时间、步骤、限额和不含明文身份的核对值，迁移设置时留在原位。若损坏、丢失或系统时钟回拨，自动操作会暂缓。请检查本机时间和存储权限，保留原文件，必要时先通过学校认证页登录。

## ❓ 常见问题

<details>
<summary><b>为什么显示“已在线”却没有立即重登？</b></summary>

短暂抖动、部分检测地址不可达、多台设备同时在线或无法核实本机会话时，重新登录可能无效，还可能影响现有连接。可以在“记录”页查看本轮跳过的原因和下一次允许尝试的时间。
</details>

<details>
<summary><b>开着 Clash / FlClash 会有影响吗？</b></summary>

建议保留物理直连。普通应用的请求另走可核实的 Windows 手动系统代理或虚拟网卡（TUN）。本版本只检测并提醒，不控制 FlClash，不需要控制器密钥，也不会修改代理、规则、节点或网卡。若提示“直连可用，请检查代理”，可以自行暂停代理后复测国内网页，检查节点和 TUN。自动代理脚本、非标准安装、多实例或出口未知时，卫士无法代替所有应用判断路径。

</details>

<details>
<summary><b>怎么保护正在使用的 UU 远程连接？</b></summary>

**重登前**，程序分开检查 UU 主控和被控状态。交叉核对进程代次、服务、监听和活动连接、读写变化、官方签名工具的只读设备状态、视频活动、Windows 远程桌面和已识别的远程转发。主控为空、流量低或只有一个后台连接都不足以单独放行。UU 运行时至少稳定观察 60 秒。近期风险会保护至少 120 秒，观测间隔超过 240 秒须重新积累。缺少必要信号也会暂缓。

**自动重启 UU** 另受用户开关、30 分钟冷却和三次间隔约 10 秒的独立检查保护。只在普通登录后测通网络并确认 UU 离线、空闲时尝试。停止前端和处理服务前都会复核。配对重登不会顺带重启 UU，也不增加授权。

Windows 的检查与执行之间总有短暂间隙，未识别的远控工具、刚接入的连接或特殊传输可能漏判。依赖关键远程连接时，请在本机关闭两项自动操作或暂停守护。

</details>

<details>
<summary><b>再次双击 exe 会开两个吗？</b></summary>

不会。程序只允许运行一个实例，再次打开时会直接切换到已经在运行的窗口。
</details>

<details>
<summary><b>密码安全吗？</b></summary>

保存后，账号与密码由 Windows DPAPI 加密保存在本机。旧版配置可能仍有明文账号。教学或办公区的 SRun 使用 HTTPS 并校验证书。原宿舍区 ePortal 登录入口仍使用 HTTP，无法提供相同的传输保护，请只在可信的校园网络中使用。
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
  relogin.py         本机注销、确认离线、配对登录和验网
  safety.py          断电或重启后仍生效的操作记录
  paths.py           国内物理直连和普通应用路径
  flclash.py         只读核验系统代理和安装归属
  advisory.py        代理提醒与消警
  remote_guard.py    UU 与其他远程连接保护
  windows_state.py   Windows 网卡、路由和进程状态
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

- 源码和 exe 里没有预设任何账号或密码，测试和截图里的 IP 都是示例地址。
- 新的认证诊断只记录设备数量、地址匹配数量和登录时间等信息。早期日志可能含设备地址，分享前请先检查并脱敏。
- 请勿公开配置文件、操作记录、个人日志或本机备份。

## 🙏 致谢

- [ackness/szu-autoconnect](https://github.com/ackness/szu-autoconnect)、[Sleepstars/SZU-login](https://github.com/Sleepstars/SZU-login)、[vidar-team/srun-login](https://github.com/vidar-team/srun-login)：校园网认证流程和 SRun 协议的参考实现。

第三方组件和许可说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 和 [COMPONENTS.md](COMPONENTS.md)。

## 📄 许可证

[MIT License](LICENSE)。仅用于维护本人账号的正常校园网连接，请遵守学校的网络管理规定。
