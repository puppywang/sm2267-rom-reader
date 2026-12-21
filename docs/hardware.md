# 硬件准备

## 验证过的组合（只有这一套）

| 项目 | 型号 |
|---|---|
| 固态硬盘 | YMTC PC300 1TB（M.2 NVMe） |
| 主控 | SM2267AB（ROM 信息里报 `SM2267AB`，ROM 版本字符串 `2267ABROM:200611`） |
| 颗粒 | READ ID `9B C4 28 49 20`（9B 是长江存储） |
| 硬盘盒 | JMS583 桥（USB ID `152d:0583`），接 USB 2 口 |
| 主机 | 64 位 ARM Linux（5.10 内核） |

x86_64 Linux 理论上一样能用（只依赖 usbfs 和 sysfs），但没有测过。USB 3 口没有测过；工具检测到非 480 Mb/s 时会提示，但不会拒绝。

## 1. 让 usb-storage 走 BOT，不走 UAS

JMS583 默认会被 `uas` 驱动接管，本工具需要它走 BOT（`usb-storage`）。插盒子**之前**执行：

```sh
echo "152d:0583:u" | sudo tee /sys/module/usb_storage/parameters/quirks
```

这一设置重启后会丢。插上后用 `lsusb -t` 确认对应设备是 `Driver=usb-storage`，而不是 `uas`。

## 2. 防止系统自动挂载（建议）

桌面环境可能会去自动挂载新出现的盘。可以加一条 udev 规则，让 udisks 忽略这个桥：

```
# /etc/udev/rules.d/90-sm2267-rom.rules
SUBSYSTEM=="block", ATTRS{idVendor}=="152d", ATTRS{idProduct}=="0583", ENV{UDISKS_IGNORE}="1"
```

加完执行 `sudo udevadm control --reload`。

## 3. 让主控进入 ROM 模式

SM2267 在上电时，如果板上的 ROM 测试点被短接，会跳过 NAND 里的固件，停在 Mask ROM 里等待主机下载程序。具体做法：

- 断电状态下，把板上 ROM 测试点短接（各版 PCB 位置不同，请查你这块板子的资料）；
- 保持短接，给盒子上电（插 USB）；
- 进入 ROM 模式后，系统里会出现一个**只读、2097151 扇区（约 1 GiB）**的盘，型号不是你的 SSD。

工具会检查这一点：桥下面的块设备如果不是"只读、2097151 扇区"，就不会继续。

我们自己的环境是用一块 ESP32 控制硬盘盒的供电，方便反复上下电。这不是必须的，手动拔插 USB 也一样。

## 4. 查桥的序列号

```sh
for d in /sys/bus/usb/devices/*; do
  [ "$(cat $d/idVendor 2>/dev/null)" = 152d ] && echo "$d $(cat $d/idProduct) $(cat $d/serial)"
done
```

把序列号传给 `--serial`。工具要求同一序列号的 JMS583 正好只有一个。

## 5. 执行和收尾

```sh
sudo python3 tools/reader.py --image build/container.bin --execute --serial <序列号> --output ./result-1
```

- `--output` 必须是还不存在的目录；每次执行用一个新目录。
- 结束（不论成功还是失败）后，桥不会自动挂回系统。拔掉 USB 断电，去掉 ROM 短接，再上电，盘会按正常方式启动。
- 失败后不要在同一次上电里再跑一次，先断电。
