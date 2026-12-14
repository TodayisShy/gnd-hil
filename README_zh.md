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

## 使用边界

- MCU 使用外部编译的 ELF。仅配置 `boot_regex` 时等待启动握手。
- 串口放权后，外部程序应在 `gnd uart acquire` 前关闭自己的句柄。
- `verify_gate` 的 `memory-crc32` 直接读取已声明内存区域，不会自动部署固件。
- 自定义构建和验收通过 `gnd.policies` 入口点挂载。只安装可信插件。

详见 [命令示例及插件注册](README.md)、[架构](docs/ARCHITECTURE.md) 和 [MCP 接入](docs/MCP_SETUP.md)。
