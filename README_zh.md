# GND HIL 通用硬件底座

`main` 维护 MCU、Linux SoC 传输与控制、只读观察和策略接口。
数据生产、评测固件和结果导出保留在 [harbor 分支](https://github.com/TodayisShy/gnd-hil/tree/harbor)。
两条分支请使用独立的台架目录，同一块板只运行一个守护进程。

## 快速开始

使用 Python 3.11 或更高版本。下面的初始化命令只生成外部配置。

```powershell
python -m pip install -e ".[mcp,test]"
gnd init --profile generic-elf-uart --output ../bench --board-id mcu-01
$env:GND_CONFIG = "../bench/config.yaml"
```

核对串口、探针、目标芯片、接线与安全限制后，再启动守护进程。
Linux 工位可使用 `linux-soc-ssh` 或 `linux-soc-uart`。
各客户端需使用相同的配置路径。

```powershell
gnd daemon start
gnd daemon status
gnd watch --board mcu-01
```

## 分通道配置与文件传输

用 `gnd facts check` 离线检查配置和本机工具。重复初始化会保护已有文件，仅在明确需要覆盖时使用 `--force`。
纯 SSH 工位可以省略 `serial`。指定 `ssh.host` 时直连该地址并忽略系统 SSH 配置。
使用别名时省略 `host`，填写 `ssh.alias`，在发现设备或执行命令后通过 `effective_target` 核对目标。修改配置后重启守护进程。

```powershell
gnd push .\model.bin models/model.bin --board linux-board-01 --timeout-s 300
gnd pull results/report.csv .\report.csv --board linux-board-01
```

SCP 相对路径以 `ssh.remote_root` 为基准。选择 `ssh.transfer_mode: nfs` 时以宿主机挂载目录 `ssh.nfs_root` 为基准。
两个方向均在目标目录暂存并原子替换。运行参数 `runtime.max_operation_timeout_s` 默认 600 秒，`runtime.ipc_margin_s` 默认 10 秒。

`gnd daemon status` 按板列出链路、租约和健康度。超过 60 秒未重新验证时，健康度标为 `stale`。
状态查询不会主动探测硬件。守护进程每 100 毫秒检查一次快照变化，IPC 不可用时客户端会标记缓存结果。

## 使用边界

- MCU 使用外部编译的 ELF。仅配置 `boot_regex` 时等待启动握手。
- 串口放权后，外部程序应在 `gnd uart acquire` 前关闭自己的句柄。
- `verify_gate` 的 `memory-crc32` 直接读取已声明内存区域，不会自动部署固件。
- 自定义构建和验收通过 `gnd.policies` 入口点挂载。只安装可信插件。

详见 [命令示例及插件注册](README.md)、[架构](docs/ARCHITECTURE.md) 和 [MCP 接入](docs/MCP_SETUP.md)。
