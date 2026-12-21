// slc-read.S —— SM2267 ROM 模式下运行的只读小程序（代码约 2.6 KB，补齐加邮箱后共 0xC20 字节）
//
// 由主控 Mask ROM 自带的下载命令装进 SRAM 0xA000 并执行。只做三件事：
//   1. 对 CH0/CE0 发一次 READ ID（0x90），确认颗粒是预期的 9B C4 28 49 20；
//   2. 对 CH0/CE0 的 block0/page0 做一次阵列读（DA / 00-30 / 70 / 05-E0 / DF），
//      拿到经 ECC 引擎输出的 4 KiB 样本，以及 512 字节未经 ECC 的原始流；
//   3. 通过一条"私有命令"，主机每次取回一个 32 位字（带掩码）。
//
// 不含任何写入（编程）、擦除、Set Features 命令；
// 用到的 NAND 命令只有 90、DA、00/30、70、05/E0、DF。
// 所有等待都有上限；任何超时或检查失败都会回一个失败完成项后停机（park），
// 之后必须整盘断电重来，不做任何清理或重试。
//
// 寄存器约定：
//   r6  = 邮箱 0xAC00          r8  = ROM 的命令上下文 0x510B2000
//   r9  = 完成队列 FIFO         r10 = 完成通知寄存器
//   r4  = 已通过的挑战次数      r5  = 已执行的读字次数
//   r7  = 已处理的请求数        r11 = 1 表示收到合法的停止命令
//
// 邮箱 0xAC00（主机可以读）：
//   +0  魔数 0x52494D53（"SMIR"）    +4  版本号 12
//   +8  运行状态：1 启动、2 等请求、3 处理中、4 等主机释放、5 正常停止，
//       0xE1..0xE5 为停机原因（见 park_state 前的说明）
//   +12 已处理请求数    +16 最近一次参数    +20 最近一次结果
//   +24 最近一次状态码  +28 读字计数
//   +32 READ ID 状态（0 未做 / 1 进行中 / 2 完成）  +36 读页状态（同上）
//
// 结果区：0xAC80 READ ID 的 8 字节；0xAD00..0xAD5F 寄存器报告（24 个字）；
//         0xAD80 第 0 列重复读 16 字节；0xAE00 原始流 512 字节；
//         0xB000..0xBFFF ECC 输出的 4 KiB 页样本。
//
// 汇编：keystone（ARM 模式，基址 0xA000）或 GNU as，见 tools/build.py。
// 注意：汇编前 build.py 会去掉 // 注释。

// ---- 入口：关中断，初始化邮箱 ----
entry:
    cpsid if
    ldr r8, context_address         // ROM 命令上下文
    ldr r9, fifo_address            // 完成队列 FIFO
    ldr r10, notify_address         // 完成通知
    ldr r6, mailbox_address
    ldr r0, mailbox_magic
    str r0, [r6]
    mov r0, #12
    str r0, [r6, #4]
    mov r4, #0
    mov r5, #0
    mov r7, #0
    str r7, [r6, #12]
    str r7, [r6, #16]
    str r7, [r6, #20]
    str r7, [r6, #24]
    str r7, [r6, #28]
    str r7, [r6, #32]
    str r7, [r6, #36]
    mov r0, #1
    str r0, [r6, #8]
    ldr r12, wait_budget

// 先等 ROM 的命令上下文空闲（+4 的 bit0 为 0）；超时停机 0xE1。
initial_idle:
    ldrb r0, [r8, #4]
    tst r0, #1
    beq await_begin
    subs r12, r12, #1
    bne initial_idle
    mov r0, #0xe1
    b park_state

// 等待主机下一条命令（+4 的 bit0 变 1）；超时停机 0xE2。
await_begin:
    mov r0, #2
    str r0, [r6, #8]
    ldr r12, wait_budget
await_request:
    ldrb r0, [r8, #4]
    tst r0, #1
    bne handle
    subs r12, r12, #1
    bne await_request
    mov r0, #0xe2
    b park_state

// ---- 处理一条命令 ----
// 只接受固定格式的管理命令：opcode 0x0A、CDW10=7、CDW12=0x534D000C，
// 其余字段必须为 0。CDW11（上下文 +0x8C）是子命令：
//   0 挑战：返回 CDW13 ^ 0xA5A55A5A，最多两次，用来证明小程序确实在运行；
//   1 读字：返回 [CDW13] ^ CDW14；
//   2 停止：返回 0x5045454B ^ 读字次数，然后停机；
//   3 READ ID（一次性）；4 读页（一次性，必须在 READ ID 成功之后）。
// 1~4 都要求先通过两次挑战。不合格的命令返回状态 2 并停机。
handle:
    mov r0, #3
    str r0, [r6, #8]
    mov r11, #0
    mov r1, #0
    mov r2, #2
    ldrb r0, [r8, #0x60]
    cmp r0, #0x0a
    bne complete
    ldrb r0, [r8, #0x61]
    cmp r0, #0
    bne complete
    ldrh r0, [r8, #0x6a]
    cmp r0, #0
    bne complete
    ldr r0, [r8, #0x64]
    cmp r0, #0
    bne complete
    ldr r0, [r8, #0x88]
    cmp r0, #7
    bne complete
    ldr r0, [r8, #0x90]
    ldr r3, protocol_tag
    cmp r0, r3
    bne complete
    ldr r0, [r8, #0x9c]
    cmp r0, #0
    bne complete
    ldr r0, [r8, #0x8c]             // CDW11 = 子命令
    cmp r0, #0
    beq challenge
    cmp r4, #2
    bne complete
    cmp r0, #3
    beq read_id_once
    cmp r0, #4
    beq read_page_once
    cmp r0, #1
    beq peek
    cmp r0, #2
    bne complete
    ldr r0, [r8, #0x94]
    ldr r3, [r8, #0x98]
    orrs r0, r0, r3
    bne complete
    ldr r1, stop_magic
    eor r1, r1, r5
    mov r11, #1
    mov r2, #0
    b complete

// 子命令 0：挑战。
challenge:
    cmp r4, #2
    bhs complete
    ldr r0, [r8, #0x98]
    cmp r0, #0
    bne complete
    ldr r1, [r8, #0x94]
    str r1, [r6, #16]
    ldr r0, xor_mask
    eor r1, r1, r0
    add r4, r4, #1
    mov r2, #0
    b complete

// 子命令 1：读一个 32 位字。地址必须 4 字节对齐，且落在下列窗口之一：
//   < 0xA000（ROM 和低端 SRAM）；0xA000..0xA0FF（本程序开头）；
//   0xAC00..0xAFFF（邮箱和结果）；0xB000..0xBFFF（页样本）。
// 寄存器空间（0x5xxxxxxx）不在窗口内，读不到。读字次数有上限（read_limit）。
peek:
    ldr r0, read_limit
    cmp r5, r0
    bhs complete
    ldr r1, [r8, #0x94]
    tst r1, #3
    bne complete
    cmp r1, #0xa000
    blo read_word
    sub r3, r1, #0xa000
    cmp r3, #0x100
    blo read_word
    sub r3, r1, #0xac00
    cmp r3, #0x400
    blo read_word
    sub r3, r1, #0xb000
    cmp r3, #0x1000
    bhs complete
read_word:
    str r1, [r6, #16]
    ldr r1, [r1]
    ldr r0, [r8, #0x98]
    eor r1, r1, r0
    add r5, r5, #1
    str r5, [r6, #28]
    mov r2, #0

// ---- 回完成项 ----
// 按 NVMe 完成项的 4 个字写入 FIFO：DW0 结果、DW1、DW2（来自 ROM 上下文）、
// DW3 = 命令 ID | 状态码 << 17。然后通知 ROM 发出完成。
// 状态码非 0 → 停机 0xE4；收到停止 → 状态 5；读字次数到上限 → 停机 0xE5。
complete:
    str r1, [r6, #20]
    str r2, [r6, #24]
    str r1, [r9]
    ldrh r3, [r8, #0x68]
    str r3, [r9]
    ldrh r3, [r8, #0x6a]
    lsl r3, r3, #16
    str r3, [r9]
    ldrh r3, [r8, #0x62]
    orr r3, r3, r2, lsl #17
    str r3, [r9]
    dsb sy
    mov r0, #2
    strb r0, [r8, #4]
    ldrb r0, [r10]
    orr r0, r0, #1
    strb r0, [r10]
    dsb sy
    add r7, r7, #1
    str r7, [r6, #12]
    cmp r2, #0
    bne invalid_stop
    cmp r11, #1
    beq success_stop
    ldr r0, read_limit
    cmp r5, r0
    bhs limit_stop
    mov r0, #4
    str r0, [r6, #8]
    ldr r12, wait_budget

// 等主机释放这条命令（+4 的 bit0 回到 0）；超时停机 0xE3。
await_release:
    ldrb r0, [r8, #4]
    tst r0, #1
    beq await_begin
    subs r12, r12, #1
    bne await_release
    mov r0, #0xe3
    b park_state

// ---- 停机 ----
// 0xE1/0xE2/0xE3 等待超时，0xE4 命令非法或 NAND 失败，0xE5 读字次数到上限，5 正常停止。
invalid_stop:
    mov r0, #0xe4
    b park_state
limit_stop:
    mov r0, #0xe5
    b park_state
success_stop:
    mov r0, #5
park_state:
    str r0, [r6, #8]
park:
    b park

// ==== 子命令 3：READ ID（只做一次）====
// 先核对 ROM 自己初始化 NAND 后留下的一组状态（通道基址、模式字节等），
// 与实测值不一致就不碰 NAND，返回失败码 0x10。
read_id_once:
    ldr r1, [r8, #0x94]
    ldr r3, [r8, #0x98]
    orrs r1, r1, r3
    bne complete
    ldr r1, [r6, #32]
    cmp r1, #0
    bne complete
    mov r1, #1
    str r1, [r6, #32]
    movw r0, #256
    movt r0, #3
    ldr r1, [r0]
    movw r3, #0
    movt r3, #20752
    cmp r1, r3
    bne nand_bad_state
    movw r0, #260
    movt r0, #3
    ldr r1, [r0]
    movw r3, #0
    movt r3, #20752
    cmp r1, r3
    bne nand_bad_state
    movw r0, #264
    movt r0, #3
    ldr r1, [r0]
    movw r3, #0
    movt r3, #20752
    cmp r1, r3
    bne nand_bad_state
    movw r0, #292
    movt r0, #3
    ldr r1, [r0]
    movw r3, #0
    movt r3, #16384
    cmp r1, r3
    bne nand_bad_state
    movw r0, #296
    movt r0, #3
    ldr r1, [r0]
    movw r3, #0
    movt r3, #16384
    cmp r1, r3
    bne nand_bad_state
    movw r0, #300
    movt r0, #3
    ldr r1, [r0]
    movw r3, #0
    movt r3, #16384
    cmp r1, r3
    bne nand_bad_state
    movw r0, #107
    movt r0, #3
    ldrb r1, [r0]
    movw r3, #112
    movt r3, #0
    cmp r1, r3
    bne nand_bad_state
    movw r0, #30
    movt r0, #3
    ldrb r1, [r0]
    movw r3, #2
    movt r3, #0
    cmp r1, r3
    bne nand_bad_state
    movw r0, #1271
    movt r0, #3
    ldrb r1, [r0]
    movw r3, #255
    movt r3, #0
    cmp r1, r3
    bne nand_bad_state
    movw r0, #1273
    movt r0, #3
    ldrb r1, [r0]
    movw r3, #0
    movt r3, #0
    cmp r1, r3
    bne nand_bad_state
    movw r0, #0
    movt r0, #20752
    movw r3, #0
    movt r3, #16

// CH0 控制器基址 0x51100000；等它空闲（+0xE3 为 0），每次最多等 0x100000 圈。
id_initial_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq id_initial_idle_ok
    subs r3, r3, #1
    bne id_initial_idle
    mov r1, #1
    b nand_failure
id_initial_idle_ok:
    mov r1, #255
    strb r1, [r0, #4]
    movw r3, #0
    movt r3, #16
id_queue_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq id_queue_idle_ok
    subs r3, r3, #1
    bne id_queue_idle
    mov r1, #2
    b nand_failure

// 按 ROM 的顺序设置，命令寄存器 +0x08 写 0x90（READ ID），地址 0x00。
id_queue_idle_ok:
    mov r1, #0
    strb r1, [r0, #2061]
    mov r1, #0
    strb r1, [r0, #0]
    mov r1, #144                    // 90：READ ID
    strb r1, [r0, #8]
    mov r1, #1
    strb r1, [r0, #16]
    movw r3, #0
    movt r3, #1

// 固定延时，然后取 16 字节数据。
id_delay:
    subs r3, r3, #1
    bne id_delay
    ldrb r1, [r0, #0x48]
    bic r1, r1, #1
    strb r1, [r0, #0x48]
    mov r1, #16
    strb r1, [r0, #24]
    dsb sy
    movw r3, #0
    movt r3, #16
id_data_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq id_data_idle_ok
    subs r3, r3, #1
    bne id_data_idle
    mov r1, #3
    b nand_failure

// 数据从 +0x96C 起，每隔一个字节取一个，共 8 字节存到 0xAC80。
id_data_idle_ok:
    movw r12, #44160
    movt r12, #0
    mov r2, #0
id_copy:
    add r3, r0, r2, lsl #1
    ldrb r1, [r3, #0x96c]
    strb r1, [r12, r2]
    add r2, r2, #1
    cmp r2, #8
    blo id_copy
    mov r1, #255
    strb r1, [r0, #4]
    movw r3, #0
    movt r3, #16
id_final_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq id_final_idle_ok
    subs r3, r3, #1
    bne id_final_idle
    mov r1, #4
    b nand_failure

// 必须是 9B C4 28 49 20，否则失败码 0x11。成功返回 0x49440001。
id_final_idle_ok:
    ldr r1, [r12]
    movw r3, #50331                 // 0xC49B
    movt r3, #18728                 // 0x4928 → 9B C4 28 49
    cmp r1, r3
    bne nand_bad_id
    ldrb r1, [r12, #4]
    cmp r1, #0x20
    bne nand_bad_id
    mov r1, #2
    str r1, [r6, #32]
    movw r1, #1
    movt r1, #18756                 // 0x4944 → 结果 0x49440001
    mov r2, #0
    b complete

// ==== 子命令 4：读 block0/page0（只做一次）====
// 前提：READ ID 已成功。
read_page_once:
    ldr r1, [r8, #0x94]
    ldr r3, [r8, #0x98]
    orrs r1, r1, r3
    bne complete
    ldr r1, [r6, #32]
    cmp r1, #2
    bne complete
    ldr r1, [r6, #36]
    cmp r1, #0
    bne complete
    mov r1, #1
    str r1, [r6, #36]
    movw r0, #0
    movt r0, #20752
    movw r3, #0
    movt r3, #16
page_initial_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq page_initial_idle_ok
    subs r3, r3, #1
    bne page_initial_idle
    mov r1, #5
    b nand_failure

// 寄存器报告 0xAD00：先记下读之前的状态（+0..+20）。
page_initial_idle_ok:
    movw r12, #44288
    movt r12, #0
    ldrb r1, [r0, #132]
    str r1, [r12, #0]
    ldrb r1, [r0, #72]
    str r1, [r12, #4]
    ldrb r1, [r0, #2060]
    str r1, [r12, #8]
    ldrb r1, [r0, #2078]
    str r1, [r12, #12]
    ldrb r1, [r0, #2383]
    str r1, [r12, #16]
    ldrb r1, [r0, #227]
    str r1, [r12, #20]
// 记下改动前的配置（报告 +44..+64），并检查与预期一致，否则失败码 0x10。
    mrc p15, 0, r1, c1, c0, 0       // SCTLR；要求数据缓存关闭（bit2=0），否则 DMA 结果不可信
    str r1, [r12, #44]
    tst r1, #4
    bne nand_bad_state
    ldrb r1, [r0, #0x83]
    str r1, [r12, #48]
    cmp r1, #0
    bne nand_bad_state
    ldrb r1, [r0, #0x85]
    str r1, [r12, #52]
    cmp r1, #0
    bne nand_bad_state
    ldrb r1, [r0, #0x88]
    str r1, [r12, #56]
    cmp r1, #7
    bne nand_bad_state
    ldrh r1, [r0, #0x80]
    str r1, [r12, #60]
    ldrb r1, [r0, #0xc2]
    str r1, [r12, #64]
    ldrb r1, [r0, #0x84]
    cmp r1, #0x40
    bne nand_bad_state
// 下面 5 项寄存器改动照抄 ROM 的 NAND 初始化函数（9B 厂商分支）。
// ROM 是对所有通道广播写，这里只改 CH0。
    ldrb r1, [r0, #0x88]
    orr r1, r1, #0x80
    strb r1, [r0, #0x88]
    mov r1, #0x7f
    strb r1, [r0, #0xc2]
    ldrb r1, [r0, #0x83]
    and r1, r1, #0xf8
    strb r1, [r0, #0x83]
    ldrb r1, [r0, #0x84]
    and r1, r1, #0xe3
    strb r1, [r0, #0x84]
    ldrb r1, [r0, #0x85]
    and r1, r1, #0xf1
    orr r1, r1, #8
    strb r1, [r0, #0x85]
// 再按 ROM 的格式选择函数选格式 3：+0x84 保留 bit7:5 和 bit1:0，bit4:2 写 3。
// 然后回读 5 个配置字节（报告 +68..+84），必须是 00/4C/08/87/7F，否则失败码 0x12。
// 接下来的寄存器写入顺序照抄实测的 ROM 读页函数（flags=4），只在 CH0 上执行。
    ldrb r1, [r0, #0x84]
    and r1, r1, #0xe3
    orr r1, r1, #0x0c
    strb r1, [r0, #0x84]
    dsb sy
    ldrb r1, [r0, #131]
    str r1, [r12, #68]
    cmp r1, #0
    bne configuration_mismatch
    ldrb r1, [r0, #132]
    str r1, [r12, #72]
    cmp r1, #76
    bne configuration_mismatch
    ldrb r1, [r0, #133]
    str r1, [r12, #76]
    cmp r1, #8
    bne configuration_mismatch
    ldrb r1, [r0, #136]
    str r1, [r12, #80]
    cmp r1, #135
    bne configuration_mismatch
    ldrb r1, [r0, #194]
    str r1, [r12, #84]
    cmp r1, #127
    bne configuration_mismatch
    movw r0, #0
    movt r0, #16384                 // DMA 缓冲区 0x40000000
    movw r12, #20558                // 0x504E
    movt r12, #12620                // 0x314C → 标记 0x314C504E
    mov r2, #0

// 把 DMA 目标缓冲区 0x40000000 的 4 KiB 先填成标记（0x314C504E ^ 偏移），
// 读完以后看标记有没有被覆盖，就知道 DMA 是否真的写了数据。
fill_buffer:
    eor r1, r12, r2
    str r1, [r0, r2]
    add r2, r2, #4
    cmp r2, #0x1000
    blo fill_buffer
    dsb sy
    movw r0, #0
    movt r0, #20752
    add r3, r0, #2048
    mov r1, #0
    strh r1, [r3, #16]
    add r3, r0, #2048
    mov r1, #0
    strh r1, [r3, #14]
    mov r1, #0
    strb r1, [r0, #0]
    mov r1, #0xda                   // DA：厂商命令，本次按 SLC 方式读
    strb r1, [r0, #8]
    mov r1, #0
    strb r1, [r0, #2061]
    mov r1, #0
    strb r1, [r0, #8]
    mov r1, #1
    strb r1, [r0, #16]
    mov r1, #1
    strb r1, [r0, #16]
    ldrb r1, [r0, #0x80c]
    and r1, r1, #0xf0
    strb r1, [r0, #0x80c]
    ldrb r1, [r0, #0x48]
    bic r1, r1, #2
    strb r1, [r0, #0x48]
    mov r1, #3
    strb r1, [r0, #12]
    mov r1, #48                     // 30：开始阵列读
    strb r1, [r0, #8]
    mov r1, #112                    // 70：读状态
    strb r1, [r0, #8]
    mov r1, #96
    strb r1, [r0, #81]
    mov r1, #0
    strb r1, [r0, #82]
    mov r1, #224                    // +0x1C = 0xE0（照抄 ROM）
    strb r1, [r0, #28]
    mov r1, #1
    strb r1, [r0, #32]
    mov r1, #0
    strb r1, [r0, #2061]
    mov r1, #0
    strb r1, [r0, #8]
    mov r1, #5                      // 05：改列地址（第一段）
    strb r1, [r0, #8]
    mov r1, #1
    strb r1, [r0, #16]
    mov r1, #1
    strb r1, [r0, #16]
    mov r1, #224                    // E0：改列地址（第二段）
    strb r1, [r0, #8]
    mov r1, #0
    strb r1, [r0, #73]
    ldrb r1, [r0, #0x80c]
    and r1, r1, #0xf0
    strb r1, [r0, #0x80c]
    movw r3, #37472                 // 0x9260：ROM 里存的种子值，写到 +0x4C
    movt r3, #0
    ldrh r1, [r3]
    strh r1, [r0, #0x4c]
    mov r1, #0
    strh r1, [r0, #84]
    mov r1, #4
    strb r1, [r0, #72]
    ldrb r1, [r0, #0x48]
    bic r1, r1, #8
    strb r1, [r0, #0x48]
    mov r1, #8
    strb r1, [r0, #20]
    dsb sy
    movw r3, #0
    movt r3, #16

// 等 DMA / ECC 完成；超时失败码 6。
page_data_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq page_data_idle_ok
    subs r3, r3, #1
    bne page_data_idle
    mov r1, #6
    b nand_failure

// 记下读之后的 ECC 状态等（报告 +24..+40、+88、+92）。
page_data_idle_ok:
    movw r12, #44288
    movt r12, #0
    ldrb r1, [r0, #2078]
    str r1, [r12, #24]
    ldrb r1, [r0, #2383]
    str r1, [r12, #28]
    ldrb r1, [r0, #2588]
    str r1, [r12, #32]
    ldrb r1, [r0, #2590]
    str r1, [r12, #36]
    ldrb r1, [r0, #227]
    str r1, [r12, #40]
    ldrh r1, [r0, #0x4c]
    str r1, [r12, #88]
    ldrb r1, [r0, #0x48]
    str r1, [r12, #92]

// ---- 原始流 ----
// 在同一次阵列读上，用 05/E0 把列地址重新指到第 0 列（DA 模式仍然有效），
// 切到不经 ECC 的模式（+0x48 = 0），按 16 字节一块读 512 字节到 0xAE00。
// ROM 的读页函数在另一分支里也是这样写 0 的。
raw_evidence_begin:
    mov r1, #0
    strb r1, [r0, #0x48]
    mov r1, #0
    strb r1, [r0, #0x80d]
    strb r1, [r0, #8]
    mov r1, #5                      // 05
    strb r1, [r0, #8]
    mov r1, #1
    strb r1, [r0, #0x10]
    strb r1, [r0, #0x10]
    mov r1, #0xe0                   // E0
    strb r1, [r0, #8]
    movw r12, #0xae00
    movt r12, #0
    mov r2, #512
raw_stream_chunk:
    ldrb r1, [r0, #0x48]
    bic r1, r1, #1
    strb r1, [r0, #0x48]
    mov r1, #16
    strb r1, [r0, #0x18]
    dsb sy
    movw r3, #0
    movt r3, #16
raw_stream_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq raw_stream_idle_ok
    subs r3, r3, #1
    bne raw_stream_idle
    mov r1, #8
    b nand_failure
raw_stream_idle_ok:
    mov r3, #0

// 16 字节从 +0x96C 搬到 0xAE00。
raw_stream_copy:
    add r1, r0, r3
    ldrb r1, [r1, #0x96c]
    strb r1, [r12], #1
    add r3, r3, #1
    cmp r3, #16
    blo raw_stream_copy
    subs r2, r2, #16
    bne raw_stream_chunk
    dsb sy
    mov r1, #0
    strb r1, [r0, #0x80d]
    strb r1, [r0, #8]
    mov r1, #5                      // 05
    strb r1, [r0, #8]
    mov r1, #1
    strb r1, [r0, #0x10]
    strb r1, [r0, #0x10]
    mov r1, #0xe0                   // E0
    strb r1, [r0, #8]
    movw r12, #0xad80
    movt r12, #0
    ldrb r1, [r0, #0x48]
    bic r1, r1, #1
    strb r1, [r0, #0x48]
    mov r1, #16
    strb r1, [r0, #0x18]
    dsb sy
    movw r3, #0
    movt r3, #16

// 再从第 0 列读一次 16 字节到 0xAD80，用来比对原始流是否稳定；超时失败码 9。
raw_repeat_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq raw_repeat_idle_ok
    subs r3, r3, #1
    bne raw_repeat_idle
    mov r1, #9
    b nand_failure
raw_repeat_idle_ok:
    mov r3, #0
raw_repeat_copy:
    add r1, r0, r3
    ldrb r1, [r1, #0x96c]
    strb r1, [r12], #1
    add r3, r3, #1
    cmp r3, #16
    blo raw_repeat_copy
    dsb sy

// ---- 收尾：发 DF（退出 DA 模式），等空闲，把 4 KiB 样本从 DMA 缓冲区复制到 0xB000 ----
// 实测 ROM 的读页函数（flags=4）读完总会发 DF。
raw_evidence_end:
    mov r1, #0xdf                   // DF：退出 DA 模式
    strb r1, [r0, #8]
    mov r1, #255
    strb r1, [r0, #4]
    movw r3, #0
    movt r3, #16
page_final_idle:
    ldrb r1, [r0, #0xe3]
    cmp r1, #0
    beq page_final_idle_ok
    subs r3, r3, #1
    bne page_final_idle
    mov r1, #7
    b nand_failure
page_final_idle_ok:
    movw r0, #0
    movt r0, #16384                 // DMA 缓冲区 0x40000000
    movw r12, #45056
    movt r12, #0
    mov r2, #0

// 复制 4 KiB。成功返回 0x45430004。
copy_page:
    ldr r1, [r0, r2]
    str r1, [r12, r2]
    add r2, r2, #4
    cmp r2, #0x1000
    blo copy_page
    dsb sy
    mov r1, #2
    str r1, [r6, #36]
    movw r1, #4
    movt r1, #17731                 // 0x4543 → 结果 0x45430004
    mov r2, #0
    b complete

// ---- NAND 失败 ----
// 返回 0xEC0000xx（xx：1-4 READ ID 等待超时，5-7 读页等待超时，8 原始流超时，
// 9 重复读超时，0x10 ROM 状态不符，0x11 ID 不符，0x12 配置回读不符），状态码 2，随后停机。
// 等待超时时 DF 可能还没发，不要再发清理命令，直接整盘断电。
configuration_mismatch:
    mov r1, #0x12
    b nand_failure
nand_bad_state:
    mov r1, #0x10
    b nand_failure
nand_bad_id:
    mov r1, #0x11
nand_failure:
    movw r3, #0
    movt r3, #60416                 // 0xEC00
    orr r1, r1, r3
    mov r2, #2
    b complete

// ---- 常量 ----
mailbox_address:
    .word 0xac00                    // 邮箱
context_address:
    .word 0x510b2000                // ROM 的命令上下文
fifo_address:
    .word 0x510b11b8                // 完成队列 FIFO
notify_address:
    .word 0x50000063                // 完成通知寄存器
wait_budget:
    .word 0x10000000                // 等待主机命令的最大圈数
read_limit:
    .word 0x3000                    // 读字次数上限
mailbox_magic:
    .word 0x52494d53                // "SMIR"
protocol_tag:
    .word 0x534d000c                // CDW12 必须等于它
xor_mask:
    .word 0xa5a55a5a                // 挑战用的异或值
stop_magic:
    .word 0x5045454b                // 停止时与读字次数异或
    .balign 1024

// 邮箱从 0xAC00 开始（相对本程序 0xC00），前面用 NOP 补齐。
mailbox:
    .word 0, 0, 0, 0, 0, 0, 0, 0
