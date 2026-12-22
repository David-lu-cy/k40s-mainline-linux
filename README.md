# Redmi K40S / POCO F4 (`munch`) 主线 Linux 云端编译套件

基于高通骁龙 870 (`sm8250`) 主线内核与 Debian 13 (`trixie`) / Ubuntu 24.04 (`noble`) ARM64 根文件系统，通过 **GitHub Actions** 全自动编译适用于 **Redmi K40S (`munch`)** 的原生裸机 Linux 镜像。

---

## 一、三步开始云端编译

1. 在 GitHub 新建一个仓库（公开或私有均可），在本目录执行推送：
   ```bash
   git init
   git add .
   git commit -m "Initial Redmi K40S mainline Linux build pipeline"
   git branch -M main
   git remote add origin https://github.com/<你的用户名>/<仓库名>.git
   git push -u origin main
   ```
2. 打开 GitHub 仓库页面 -> **Actions** -> **Build Redmi K40S (munch) Mainline Linux** -> **Run workflow**。
3. 选择环境配置：
   - **`server`（推荐首测）**：轻量命令行 + SSH + USB 一线通网络（编译约 20 分钟）。
   - **`phosh`**：专为手机触屏适配的 Wayland 移动桌面 + Turnip/Freedreno 显卡驱动。
   - **`xfce4`**：传统 Linux 桌面环境。

---

## 二、编译产物说明

| 文件 | 用途 |
| :--- | :--- |
| `boot-munch.img` | Android Boot Header v3 内核镜像（含主线 `Image.gz` + 自动寻根/USB 救援 Initramfs） |
| `vendor_boot-munch-simplefb.img` | **首刷推荐**：使用 ABL `0x9c000000` (1080×2400) 帧缓冲设备树，保证 100% 亮屏输出内核日志 |
| `vendor_boot-munch-drm.img` | 原生 MDSS DSI + Adreno 650 DRM/KMS 硬件加速设备树镜像 |
| `empty-dtbo.img` | 空白 DTBO 镜像（防止小米 ABL 强行叠加 Android `dtbo` 导致主线内核死机） |
| `rootfs-munch-*.img.zst` | 卷标为 `LINUX_ROOT` 的 ARM64 根文件系统镜像（默认账号 `linux`，密码 `linux`；`root` 密码 `linux`） |

---

## 三、零清数据双系统启动（保留澎湃 HyperOS）

Redmi K40S 采用 **A/B 双槽位 (`_a` / `_b`) + Boot Header v3 (`boot` + `vendor_boot` + `dtbo`)**。推荐将澎湃 HyperOS 完整保留在当前槽位，利用**另一空闲槽位 + Type-C OTG U 盘（或移动固态）**运行原生 Linux，**不触碰机身 `userdata` 数据**：

### 1. 准备工作与关键备份（必做）
- 在澎湃系统中确保**曾成功完成过一次完整包更新**（或已刷入同版本双槽底层固件），确保 A/B 两槽底层 `xbl`/`abl`/`tz` 均可正常引导；若不确定另一槽位是否有完整底层，请先准备一份当前澎湃版本的**线刷包 (`tgz`)** 以提取 `vbmeta.img` 并随时可恢复当前槽位。
- 重启手机至 Fastboot（关机按住 **音量下 + 电源键**），查询当前澎湃所在槽位：
  ```bash
  fastboot getvar current-slot
  ```
  > 假设下方输出 `current-slot: a`（即澎湃在 `a` 槽，我们将 Linux 刷入 **`b` 槽**；若当前为 `b`，请把下文所有 `_b` 与 `_a` 互换）。

### 2. 写入 Rootfs 到 Type-C U 盘
1. 解压 `rootfs-munch-*.img.zst` 得到 `.img` 文件（Windows 可用 7-Zip Zstandard 或 `zstd -d`）。
2. 使用 **Rufus（DD 模式）** 或 **balenaEtcher** 将 `.img` 写入一个 Type-C U 盘（卷标会自动设为 `LINUX_ROOT`）。

### 3. 刷入空闲槽位 (`b` 槽) 并启动 Linux
从你当前澎湃版本线刷包中取出 `vbmeta.img`（用于关闭 `b` 槽 AVB 校验且保留防回滚索引），执行：
```bash
fastboot --disable-verity --disable-verification flash vbmeta_b vbmeta.img
fastboot flash boot_b boot-munch.img
fastboot flash vendor_boot_b vendor_boot-munch-simplefb.img
fastboot flash dtbo_b empty-dtbo.img
fastboot set_active b
```
拔掉电脑数据线、插上刚写好的 **Type-C U 盘**（或暂不插 U 盘直接测试 USB 救援模式），执行 `fastboot reboot`（或长按电源键开机）：
- **插了 U 盘**：Initramfs 会在 15 秒内自动识别 `LABEL=LINUX_ROOT` 并进入完整的 Debian / Ubuntu 系统。
- **未插 U 盘**：15 秒后自动在 `172.16.42.1` 开启 USB 网卡与 `telnet` 救援终端（电脑连手机执行 `telnet 172.16.42.1` 即可拿到主线内核 Root Shell 查看 `dmesg`）。

### 4. USB 一线直连 SSH
进入完整系统后，手机插电脑会自动创建 USB NCM 网卡（网关 `172.16.42.1`，自动给电脑分配 `172.16.42.x`）：
```bash
ssh linux@172.16.42.1
# 默认密码: linux
```

### 5. 一键切回澎湃 HyperOS
进 Fastboot 切回原槽位即可无损回到澎湃系统：
```bash
fastboot set_active a
fastboot reboot
```

---

## 四、注入 K40S 本机签名固件（启用 GPU / Wi-Fi / 协处理器）

高通安全启动（TrustZone PIL）会校验 `.mbn` 固件的机型签名，**不能混用 K40 (`alioth`) 的签名固件**。在澎湃系统开启 USB 调试连接电脑后，可在 Linux / WSL 下运行：
```bash
./scripts/inject_munch_firmware.sh ./munch-fw
```
随后将生成的 `munch-fw/lib/firmware/qcom/sm8250/xiaomi/munch/*` 拷入 U 盘 Linux 分区的 `/lib/firmware/qcom/sm8250/xiaomi/munch/` 目录，即可换刷 `vendor_boot-munch-drm.img` 测试原生 Adreno 650 DRM/Turnip 硬件加速与无线模块。
