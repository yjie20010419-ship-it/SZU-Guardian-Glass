# 离线测试与构建自检

测试使用模拟的时钟、网络响应、账号、网卡、进程及连接表。无需真实校园网账号，也不需要手动断网、登出或重启 UU 远程。涉及 Windows 的检查应在 64 位 Windows 上运行。

## 在源码目录运行测试

安装 [README](README.md) 中的构建依赖后，可在 PowerShell 运行以下命令。

```powershell
.\.venv-build\Scripts\python.exe -B -m unittest discover -s tests -v
```

| 测试文件 | 重点检查 |
| --- | --- |
| `test_recovery.py` | 短暂波动、长时间断网、认证已失效、已在线回复、外网复测、限频、拒绝与恢复 |
| `test_guarded_routes.py`、`test_direct_network.py` | 物理网卡、DNS、网关、代理返回的虚拟地址、认证目标与证书校验 |
| `test_uu_interlock.py`、`test_uu_generations.py` | 正在使用的连接、迟到的新连接、进程号复用、查询不全、超时与取消 |
| `test_cache_and_instance.py` | 同时启动时保护新解压目录，测试实例用独立的临时名称通信 |

## 检查打包后的界面

构建后，可以用 `--ui-smoke` 在临时目录渲染六个演示页面。这个模式会跳过正常的登录和监控启动流程。请在单独的 PowerShell 窗口中执行，以免临时环境变量影响其他命令。

```powershell
$preview = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $preview | Out-Null
$env:QT_QPA_PLATFORM = 'offscreen'
$env:SZU_GUARDIAN_CACHE = $preview
$env:SZU_GUARDIAN_DATA_DIR = $preview
& .\dist\SZU-Guardian-Glass.exe --ui-smoke $preview | Out-Null
Get-ChildItem -LiteralPath $preview -Filter '*.png'
```

模拟测试能检查何时尝试登录、何时跳过和怎样判断恢复。它无法证明校园网认证服务一定会刷新已在线的会话，也无法消除最后一次查连接到系统停止程序之间的短暂间隔。
