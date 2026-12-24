# K40S Mainline Linux

> 把 **Redmi K40S / POCO F4（`munch`，骁龙 870）** 刷成一台独占整机的 **主线 Linux 7.4（Debian 13）** 小型服务器 / 触控仪表盘，不再保留 Android。

| | |
| :--- | :--- |
| 设备 | Redmi K40S / POCO F4（`munch`，SM8250-AC，12 GB RAM + 256 GB UFS 3.1） |
| 系统 | Debian 13 `trixie` arm64，主线 Linux 7.4（BORE 调度器 + MGLRU + ZSTD-ZRAM） |
| 启动链 | 原厂 XBL/ABL → EDK2 UEFI（`boot_a`/`boot_b`）→ GRUB（`super`）→ ext4 根分区（`userdata`） |
| 联网 | USB 网卡（`172.16.42.1`）、Wi-Fi、联通 5G SA 双栈 + 短信 |
| 界面 | 横屏 OLED 触控仪表盘（`:8090`），也可做无头服务器 |

---

## 一、这个项目是什么

一套**可在 GitHub Actions 上一键复现**的构建工程，产出三个可直接 `fastboot` 刷入的镜像：

- **整机独占**：不改 GPT 分区表。原 `super` 分区（4096 扇区 FAT32）作为 UEFI/GRUB 的 `/boot`，整块 `userdata`（约 224 GiB）作为原生 `ext4` 根分区 `/`，首次开机自动扩容占满。
- **主线内核**：[`olzhas0986/linux`](https://github.com/olzhas0986/linux) 的 `munch` 分支（Linux 7.4），带 K40S 的屏幕、Adreno 650、触控、Wi-Fi/蓝牙、双扬声器、电量计和 DisplayLink 外屏驱动。
- **12 GB 内存解锁**：上游 UEFI 只映射了 6 GiB。本项目使用的 [`David-lu-cy/edk2-msm-munch`](https://github.com/David-lu-cy/edk2-msm-munch) 在内存映射里追加了 `0x200000000–0x380000000`（6 GiB），Linux 里可见约 **11.2 GiB**（上游版本只有约 5.3 GiB）。
- **仪表盘**：不用桌面浏览器，用 `Cage` + `Cog (WPE WebKit)` 加一个零依赖的 Python 采集进程（常驻约 11 MB），显示 CPU / 内存 / 存储 / 网速 / 温度 / 短信等，支持横屏、触控映射、45 秒自动熄屏和 60 秒像素微偏移（防烧屏）。可以通过 HTTP 推送自定义卡片。
- **联通 5G + 短信**：交叉编译 `sdx55-boot` / `sdx55-qmi` / `rmnetctl`，配合 `tqftpserv-v3`（QRTR `4096 v3`）和 `munch-modem-daemon.py`（QRTR IMSD `770 v1`、APN `3GNET` IPv4/IPv6 双栈、实时 QMI WMS 短信、`DDS=1`）。基带的 EFS/NV 分区在系统里被强制 `blockdev --setro`。

## 二、现在能做到什么 / 做不到什么

| 状态 | 功能 |
| :--- | :--- |
| ✅ 已在真机验证 | UFS 启动、12 GB 内存、USB 网卡 + SSH、联通 5G SA 双栈上网、IMS 短信实时收取、仪表盘（横屏、触控）、`nftables` 防火墙 |
| 🟡 需要你本机的固件 | GPU、Wi-Fi 6、蓝牙、音频。需要把从你自己手机提取的固件打包导入（见下文，固件**不会**放进仓库） |
| ❌ 未实现 / 未验证 | 语音通话（VoLTE）、相机、指纹、NFC、电池充电策略调优、休眠省电。第一版按"不保证可用"对待 |

## 三、编译产物

| 产物文件 | 刷入分区 | 说明 |
| :--- | :--- | :--- |
| `uefi-munch-boot.img` | `boot_a` / `boot_b` | Header v3 打包的 EDK2 UEFI（12 GB 解锁版） |
| `munch-efi-super.img.zst` | `super` | ARM64 GRUB + Linux `Image` + `sm8250-xiaomi-munch.dtb` + USB 救援 initramfs |
| `munch-rootfs-userdata.simg.zst` | `userdata` | Debian 13 Android Sparse 全盘镜像 |

在 GitHub 的 **Actions → Build Redmi K40S (munch) Mainline Linux 7.4 → Run workflow** 触发，可选 `dashboard-a`（仪表盘）或 `headless-server`（纯服务器）。

## 四、刷入步骤

> ⚠️ **刷入 `userdata` 会清空 Android 全部数据。** 先备份相册、2FA / Authenticator 令牌、本机签名固件。
>
> ⚠️ **绝对不要写入**：`vendor_boot`、`dtbo`、`vbmeta`、`modem_*`、`persist`、`fsg`、`fsc`、`mdm1m9kefs*`、`modemst*`、`xbl`、`abl`、`tz`、`hyp`。

```bash
zstd -d munch-efi-super.img.zst
zstd -d munch-rootfs-userdata.simg.zst

# 先临时试启动（不写入任何分区），确认能进系统
fastboot boot uefi-munch-boot.img

# 确认没问题再永久刷入
fastboot flash boot_a uefi-munch-boot.img
fastboot flash boot_b uefi-munch-boot.img
fastboot flash super munch-efi-super.img
fastboot flash userdata munch-rootfs-userdata.simg
fastboot set_active a
fastboot reboot
```

## 五、首次使用

1. 手机接电脑会出现 USB 网卡 `172.16.42.1`，默认账号 `linux` / 密码 `linux`（**请马上 `passwd` 修改，`root` 同理**）：
   ```bash
   ssh linux@172.16.42.1
   ```
   > Windows 上如果开了全局 VPN，请用 `ssh -b <本机 172.16.42.x 地址>` 绑定网卡。
2. 导入你自己的固件包（GPU / Wi-Fi / 蓝牙 / 音频）：
   ```bash
   scp munch-local-firmware-ready.tar.gz linux@172.16.42.1:/tmp/
   ssh linux@172.16.42.1 "sudo tar -xzf /tmp/munch-local-firmware-ready.tar.gz -C / && sudo depmod -a && sudo reboot"
   ```
   用 `scripts/pack_local_firmware.py` 从你自己的手机备份生成。
3. 联网：
   ```bash
   sudo nmcli dev wifi connect "<WiFi名称>" password "<密码>"
   # 联通 5G + 短信（APN=3GNET，MTU=1400）
   sudo systemctl enable --now munch-modem.service
   ```
4. 自定义仪表盘卡片：
   ```bash
   curl -X POST http://172.16.42.1:8090/api/custom \
     -H "Content-Type: application/json" \
     -d '[{"label":"台式机 GPU","value":"58 °C","sub":"负载 72%"}]'
   ```

## 六、仓库结构

| 路径 | 内容 |
| :--- | :--- |
| `.github/workflows/build-munch-linux.yml` | 主构建流程（原生 ARM64 runner） |
| `scripts/build_uefi_and_efi_super.sh` | 打包 UEFI 启动镜像 + GRUB `super` 镜像（使用 `David-lu-cy/edk2-msm-munch` 的 12 GB 解锁版） |
| `scripts/build_rootfs.sh` / `build_initramfs.sh` / `build_modem_tools.sh` | Debian 根文件系统、救援 initramfs、基带工具 |
| `scripts/resolve_kernel_source.sh` | 获取主线内核源码 |
| `scripts/pack_local_firmware.py` | 把你自己的固件打包成导入包 |
| `overlay/usr/local/...` | 仪表盘、基带守护进程、`tqftpserv-v3` |
| `tests/test_pipeline.py` | 构建脚本和工作流的自检（`python tests/test_pipeline.py`） |

## 七、安全与合规

- **不要把专有固件、手机备份、个人数据上传到 GitHub。** 本仓库只放构建脚本和自己编写的代码。
- 基带 EFS/NV 分区只读挂载；不要在运行时执行 `--dms-set-operating-mode=reset` / `shutting_down`。
- 默认密码只是为了首次登录，上线前必须修改。

## 八、致谢

[`0xSelenicDove/edk2-msm-munch`](https://github.com/0xSelenicDove/edk2-msm-munch)（munch UEFI）、[`olzhas0986/linux`](https://github.com/olzhas0986/linux)（munch 主线内核）、`edk2-msm` / `linux-msm` / `postmarketOS` 社区。
