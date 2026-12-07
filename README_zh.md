# GND HIL

[English](README.md) · [架构](docs/ARCHITECTURE.md) · [真机基准](docs/BENCHMARKS.md) · [版本日志](CHANGELOG.md)

GND 取义硬件的公共地（Ground）与大模型的物理接地（Grounding）。它是面向 Claude Code、Codex、Cursor 等 Coding Agent 的常驻硬件在环调试微内核和独立物理验收设施。

## 解决的工程问题

| 故障形态 | GND 的做法 |
|---|---|
| 探针反复冷启动、端口争用 | 守护进程持有板级传输会话，用带截止时间的租约串行调度。 |
| UART 丢写、无换行提示符和日志刷屏 | 固定脚本和带游标的交互共享常驻串口。残余数据静默满 150 ms 后刷新，返回内容有上限。 |
| 静音死机和内存域故障靠猜测定位 | 通过 SWD 抓取寄存器和异常栈帧，再用 ELF 和链接映射定位到源码与物理内存域。 |
| 固件可自行上报奖励 | 独立验证器重新构建并烧录提交，读取物理状态并生成带哈希的证据回执。 |

## 架构

![Coding Agent 通过 MCP 和回环 IPC 访问常驻守护进程。守护进程统一持有硬件会话，并将证据交给独立验证器。](docs/assets/gnd_architecture.png)

传输池由守护进程统一管理。五个高阶 MCP 原语覆盖板卡检查、部署、交互、诊断和验收。固定 UART 序列走脚本端点，板级定式和独立门禁分别约束可用操作与证据。 [架构详解](docs/ARCHITECTURE.md)

## STM32H743VGT6 真机实测

| 指标 | 结果 |
|---|---:|
| DMA 物理 Reward，裸 CLI / GND MCP + Skills | **0 / 1** |
| 工具调用次数和响应体积 | **25 / 14** 次，**72,278 / 29,971 B** |
| GND MCP 完成耗时 | **486.402 秒**，含 7 次 GND MCP 调用 |
| 连续 UART 脚本 | **50/50** 次确认，**1.534 秒**，零断连 |
| 完整行唤醒延迟 | 中位数 **0.234 ms**，最大 **1.163 ms** |
| 六次逐条 UART / 一次 SWD 邮箱批处理 | **164.454 / 79.390 ms** |
| PC13 频点总切换间隔，原型 / 常驻会话 | **15.465 / 1.339 秒** |

DMA 对照每组运行一次。裸 CLI 组达到 540 秒上限，截止时保存的源码由同一个独立验证器补测。响应体积统计记录到的工具返回。完整基准包含验收条件和计时口径。 [真机基准](docs/BENCHMARKS.md)

## 五分钟快速上手

已验证台架使用 Windows、Python 3.11、STM32H743VGT6、ST-Link 和 USB UART。先安装 Arm GNU Toolchain 和匹配目标的 CMSIS Device Pack。连接 SWD 和公共地，USART1 使用 PA9/PA10。示例板级配置采用 64 MHz 复位时钟和 PC13 输出。

~~~powershell
conda create -n hil_stm32 python=3.11 cmake ninja -y
conda activate hil_stm32
python -m pip install -e ".[mcp,test]"
Copy-Item ./config.example.yaml ./config.yaml
~~~

在本地配置里填写实际 COM 口、探针 UID 和工具路径。启动守护进程前，可从探针标签或 `python -m pyocd list --probes` 获取 UID，再用 `gnd scan` 核对绑定。本地配置和原始运行记录请保留在台架。 [示例配置](config.example.yaml)

~~~powershell
gnd scan
gnd doctor --recipe mcu-cortex-m
python -m pytest tests/unit tests/fake_probe
gnd daemon
~~~

在激活相同环境的第二个终端中，为实际使用的客户端注册 GND。

~~~powershell
claude mcp add --transport stdio gnd -- (Get-Command python).Source -m gnd.mcp
codex mcp add gnd -- (Get-Command python).Source -m gnd.mcp
~~~

新建 Agent 会话后先调用 `inspect_bench`，板卡 ID 为 `stm32h743vgt6`。Cursor 可在 MCP 配置中使用相同的 Python stdio 入口。台架空闲时用 `gnd daemon --stop` 停止服务。 [MCP 和脚本用法](docs/MCP_SETUP.md)
