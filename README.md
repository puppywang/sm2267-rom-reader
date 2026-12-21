# sm2267-rom-reader

在慧荣 SM2267 主控的 **ROM 模式**下，下载一个约 2.6 KB 的只读小程序，读出 NAND 颗粒的 ID 和一页数据。

这个工具来自 B 站系列《和 AI 一起修 SSD》。系列里讲的是：一个普通人加上几个 AI，自己修一块坏掉的 SSD、自己救数据。这个小程序就是视频里"塞进主控的 2.6 KB 小程序"。代码由作者和 AI（Codex、Claude Code）一起写成。

## 它能做什么

- 通过 JMS583 USB 硬盘盒，把小程序下载到 ROM 模式下的 SM2267 主控里运行；
- 对 CH0/CE0 发一次 READ ID，确认颗粒；
- 读 CH0/CE0 的 block0/page0 一页，取回：
  - 4 KiB 经过主控 ECC 引擎输出的样本，
  - 512 字节未经 ECC 的原始数据，
  - 一组寄存器状态（含 ECC 状态）。

## 它不能做什么（请先看完）

- **不是数据恢复工具**。它只读固定的一页，拿不回文件。读出的数据仍是加扰、带校验的原始内容，不是文件。
- 不做 ECC 纠错、解扰、逻辑到物理映射，也不解析文件系统。这些是"第二版"的内容，见文末。
- 不能开卡、量产、刷固件，也不写盘、不擦除。
- **只在一块盘上实际跑过一次**（2026-10-18）：
  - 盘：YMTC PC300 1TB，主控 SM2267AB，颗粒 ID `9B C4 28 49 20`；
  - 硬盘盒：JMS583，USB 2；
  - 主机：Linux（ARM64）。
  - 其他主控、颗粒、硬盘盒都没有测过。工具发现 ROM 型号、ROM 版本或颗粒 ID 不符时，会在下载前或读 NAND 前停下。

## 你需要准备

1. **你自己的 `MPISP2267XT.bin`**。容器的前 0x400 字节头部要从这个原厂文件里复制。本仓库不包含任何原厂文件，也不提供下载。
2. 汇编器，二选一：
   - `pip install keystone-engine`；
   - 或 GNU `arm-none-eabi-as` 加 `arm-none-eabi-objcopy`。
3. 64 位 Linux 和 root 权限（用 usbfs 直接收发 USB）。
4. JMS583 硬盘盒，并让主控进入 ROM 模式。见 [docs/hardware.md](docs/hardware.md)。

## 用法

```sh
# 1. 汇编并打包（在 Windows/macOS/Linux 上都可以）
python tools/build.py --vendor /path/to/MPISP2267XT.bin
#    输出 build/payload.bin、build/container.bin，并告诉你与验证过的版本是否一致

# 2. 离线测试（模拟设备，不碰硬件）
python tests/test_offline.py

# 3. 只看计划，不碰设备
python tools/reader.py --image build/container.bin

# 4. 真正执行（Linux，root；先按 docs/hardware.md 准备好）
sudo python3 tools/reader.py --image build/container.bin --execute \
     --serial <桥的 USB 序列号> --output ./result-1
```

执行大约 2 秒，共 3840 条 USB 命令。结束后桥不会自动挂回系统，需要断电重插。

## 输出

| 文件 | 内容 |
|---|---|
| `flash-id.bin` | READ ID 的 8 字节 |
| `page-sample.bin` | block0/page0 经 ECC 引擎输出的 4 KiB |
| `raw-stream.bin` | 同一页第 0 列起 512 字节原始数据（不经 ECC） |
| `column-repeat.bin` | 第 0 列再读一次的 16 字节，用来核对原始数据是否稳定 |
| `register-report.bin` | 24 个字的寄存器报告（读前、读后、ECC 状态） |
| `outcome.json` | 摘要：每一步是否通过、ECC 状态、失败原因 |

原理见 [docs/how-it-works.md](docs/how-it-works.md)，风险见 [docs/safety.md](docs/safety.md)。

## 第二版

可能会做，取决于有没有人真的需要。第二版会在这一版的基础上批量读页，加上 ECC、解扰和映射，能从 NAND 里拼出文件。它涉及更多原厂参数，发布前要先理清哪些内容可以公开。

如果你手上也有 SM2267 的盘，欢迎在 Issue 里说一下主控、颗粒和遇到的问题。

## 许可

MIT，见 [LICENSE](LICENSE)。本工具按原样提供，不保证适用于你的硬件；对硬盘和数据的一切操作风险自负。

---

## English (short)

A tiny (~2.6 KB) read-only program for the Silicon Motion SM2267 controller in **ROM mode**. It is loaded through a JMS583 USB bridge and does three things:

- one NAND READ ID on CH0/CE0;
- one read of block0/page0;
- returns the ECC-engine output (4 KiB), 512 raw bytes and a register report.

It is **not** a data-recovery tool. It does no ECC correction, descrambling, mapping, writing or erasing.

It has been run exactly once, on one YMTC PC300 1 TB (SM2267AB, NAND ID `9B C4 28 49 20`) behind a JMS583 bridge on USB 2, on 64-bit Linux.

No vendor files are included. To build the container you need your own `MPISP2267XT.bin`, whose first 0x400 bytes are used as the header.

Build:

```sh
python tools/build.py --vendor MPISP2267XT.bin
```

Test offline:

```sh
python tests/test_offline.py
```

Run (Linux, root):

```sh
tools/reader.py --image build/container.bin --execute --serial <bridge serial> --output <new dir>
```

The docs are in Chinese. MIT licensed. Use at your own risk. A v2 batch reader with ECC, descrambling and mapping may follow if there is demand.
