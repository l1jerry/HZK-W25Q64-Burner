# 中文字库烧写工具 · HZK → STM32 → W25Q64

把 HZK 点阵字库（默认 HZK12）通过串口烧进 W25Q64 SPI Flash，STM32F103C8T6 按区位码从 Flash 取模，在 OLED 上显示中文。

带图形界面（类似串口助手），纯 Python 标准库实现，**不需要 pyserial、不需要 .NET**；配套 STM32 固件含擦除、逐包回读校验和整文件 CRC32 校验。

![界面截图](docs/screenshot.png)

---

## 功能特性

- **图形界面**：串口自动枚举、波特率可选、字库文件浏览，开烧前自动算 CRC32
- **任意 HZK 点阵文件**：默认 12×12（24 字节/字），自动显示大小、CRC32、字模个数
- **可靠传输**：每包 CRC16 校验 + 失败重试 5 次，写后逐字节回读比对，结束整文件 CRC32 校验
- **实时反馈**：进度条、传输速度、耗时、彩色日志，支持中途停止
- **零依赖**：Windows + Python 3 即可运行（串口用 ctypes 调 Win32 API）

## 硬件清单

| 器件 | 说明 |
|---|---|
| STM32F103C8T6 最小系统板 | 江科大款或同类，64KB Flash / 20KB RAM |
| W25Q64 | 8MB SPI Flash（W25Q64JV/FV 均可） |
| USB 转 TTL | CH340 / CP2102，用于烧字库 |
| 0.96" OLED | SSD1306，软件 I2C（可选，用于验证） |
| ST-Link | 烧写 STM32 固件用 |

## 接线

**W25Q64 ↔ STM32（SPI1）**

| W25Q64 | STM32 |
|---|---|
| CS | PA4 |
| CLK | PA5 |
| DO (MISO) | PA6 |
| DI (MOSI) | PA7 |
| VCC | 3.3V |
| GND | GND |
| WP# / HOLD# | 3.3V（或悬空） |

**USB-TTL ↔ STM32（USART1）**

| USB-TTL | STM32 |
|---|---|
| TX | PA10 |
| RX | PA9 |
| GND | GND |

> ⚠️ **本工程的片选是 PA4，不是 PB12**。网上很多同款工程用 PB12，接错会读不到 Flash（JEDEC 读回 `0x000000`），这是最常见的坑。

**OLED（软件 I2C）**：SCL → PB8，SDA → PB9。

## 快速开始

**环境要求**：Windows 10/11 + Python 3（安装时勾选 *Add Python to PATH*）。工具只用标准库，`pip` 不需要装任何东西；固件编译需要 Keil 5 + ST-Link。

### 1. 烧写 STM32 固件

- 用 Keil 5 打开 `fw/Project.uvprojx`（工程已加 `STM32F10X_MD` 宏，AC5 编译）
- Debug 选 **ST-Link Debugger → SWD**，勾选 Reset and Run，编译并下载
- 或者直接烧 `fw/Objects/Project.hex`：双击 `tools/烧写固件.bat`（需安装 ST-LINK Utility）

### 2. 烧写字库

1. 双击 **`tools/字库烧写工具.bat`**
2. 选择串口（插拔后会变，点「刷新」）、波特率 **115200**
3. 选择字库文件（默认自动带出仓库里的 `font/HZK12`）
4. 点「开始烧写」，等日志出现：

```
成功: STM32 已确认整文件 CRC32 0x88CAD8F9，字库写入完成。
```

### 3. 验证

- 复位板子，OLED 应显示「请选择串口 / 正在发送」
- 或取消 `fw/User/main.c` 里 `Font_VerifyByCrc();` 的注释，重新编译烧录，开机显示 CRC 校验结果

## 字库格式

- 12×12 点阵，每个字 **24 字节**：12 行 × 2 字节，行优先，高位在左
- 区位码：区码 `0xA1`–`0xF7`，位码 `0xA1`–`0xFE`
- 字模地址：

```
offset = ((区码 - 0xA1) × 94 + (位码 - 0xA1)) × 24
```

- 仓库自带 `font/HZK12`：`196,272` 字节，共 8,178 个字，CRC32 `0x88CAD8F9`
- 换用其他字库时，只要按「24 字节/字、区位顺序」连续存放即可；换字号（如 16×16）需同步修改固件的取模步长与 `OLED_ShowChinese12x12`

## 串口协议

| 步骤 | 方向 | 内容 |
|---|---|---|
| 1 | PC → MCU | `0x53`（`'S'`）请求开始 |
| 2 | PC → MCU | 12 字节头：`"HZK1"` + 文件大小（u32 LE）+ CRC32（u32 LE） |
| 3 | MCU → PC | `'R'` 就绪（擦除完成后）/ `'E'` 拒绝 |
| 4 | PC → MCU | 数据包：`0xA5` + 序号（u16 LE）+ 长度（u16 LE，≤128）+ 数据 + CRC16（u16 LE） |
| 5 | MCU → PC | `0x06` + 序号 表示成功；`0x15` + 序号 表示需重发 |
| 6 | PC → MCU | `0x5A` 结束 |
| 7 | MCU → PC | `'D'` 整文件 CRC32 通过 / `'E'` 失败 |

- CRC16 为 **CCITT-FALSE**：多项式 `0x1021`，初值 `0xFFFF`，覆盖「序号 + 长度 + 数据」
- 固件收到文件头后擦除 `ceil(大小 / 4096)` 个 4KB 扇区，再回 `'R'`
- 每包写入后立即读回比对，不一致回 `0x15`；对重复的上一包只回 ACK，不重复写

## 目录结构

```
HZK-W25Q64-Burner/
├─ README.md
├─ docs/
│  └─ screenshot.png          # 界面截图
├─ font/
│  └─ HZK12                   # 12×12 点阵字库（196,272 字节）
├─ fw/                        # STM32F103C8T6 固件（Keil 工程）
│  ├─ Project.uvprojx
│  ├─ Hardware/               # w25q64.c / OLED.c / Key.c / LED.c
│  ├─ User/main.c             # 串口协议、下载器、字库显示
│  ├─ Start/ Library/ System/ # STM32 标准外设库
│  └─ Objects/Project.hex     # 可直接烧写的固件
└─ tools/
   ├─ 字库烧写工具.bat         # 双击启动图形工具
   ├─ hzk_tool.py             # 工具源码（tkinter，单文件、无依赖）
   └─ 烧写固件.bat             # 用 ST-LINK Utility 烧 Project.hex
```

## 常见问题

**Q：提示「接收超时: 需要 1 字节，只收到 0 字节」**

固件没烧或没运行。依次检查：固件是否真的下载成功、复位后 OLED 有无显示、CH340 的 TX 是否接 PA10（RX 接 PA9，必须交叉）、两块板是否共地、波特率是否 115200。

**Q：提示「包 0 校验失败」或「应答超时」**

先确认 W25Q64 的 **CS 接的是 PA4**（固件里片选就是 PA4，接 PB12 会完全不通）。其次把 SPI 分频从 `_4`（18MHz）降到 `_8` 或 `_16`（杜邦线长时 18MHz 不稳），并确认共地。

**Q：擦除只花了几毫秒，读 JEDEC 得到 `0x000000`**

典型片选错位：命令根本没到 Flash。检查 CS 线与固件定义是否一致，以及 Flash 是否 3.3V 供电。

**Q：COM 口号每次都变**

USB 转串口重新枚举导致，点工具里的「刷新」重新选即可。

**Q：烧完 OLED 显示乱码/空白**

字库没烧成功，或烧的不是 12×12 格式。重新烧写并确认最后出现 `D` 应答。

## 构建说明

Keil 工程已配置好（`USE_STDPERIPH_DRIVER, STM32F10X_MD`，AC5，-O1）。注意原版工程缺少 `STM32F10X_MD` 宏，直接编译会在 `stm32f10x.h` 报 `#error`。

命令行构建（可选）：

```bat
armcc -c --c99 --cpu Cortex-M3 -O1 -g --apcs=interwork --split_sections ^
      -D USE_STDPERIPH_DRIVER -D STM32F10X_MD ^
      -I Start -I Library -I User -I System -I Hardware ^
      -o Objects\main.o User\main.c
armlink --via=Objects\Project.lnp
fromelf --i32combined --output Objects\Project.hex Objects\Project.axf
```

## 许可证

代码以 MIT 协议开源；`font/HZK12` 字库版权归原作者所有，仅用于学习交流，请勿商用。