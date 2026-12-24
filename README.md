# Redmi K40S / POCO F4 (`munch`) 主线 Linux 7.4 全盘服务器 + OLED 触控仪表盘

专为 **Redmi K40S (`munch`, 骁龙 870 / 256GB UFS 3.1)** 定制的高性能精简主线 Linux 构建工程：
- **内核**：[`olzhas0986/linux`](https://github.com/olzhas0986/linux) (`munch` 分支 **Linux 7.4** + `munch_defconfig` + **BORE 低延迟调度器** + **MGLRU** + **ZSTD-ZRAM**)，原生驱动 K40S 的 `L11R` 120Hz OLED 屏、Adreno 650 GPU、`FT3658U` 触控、`QCA6390` Wi-Fi 6 + 蓝牙、双 `TFA9874` 扬声器、`bq27z561` 电量计及 `DRM_UDL` DisplayLink 外屏。
- **零折损裸分区存储架构**：不修改危险的 GPT 分区表，直接将原 `super` 分区 (`4096` 扇区 FAT32) 作为 **EDK2 UEFI + GRUB** `/boot` 引导区，将整块 **`userdata` (224.8 GiB)** 作为 **100% 原生裸 UFS 3.1 `ext4` 根分区 `/`**（无 `/dev/loop0` 回环性能损耗，首次开机 2 秒在线扩容占满全盘）。
- **极简 OLED 触控防烧屏仪表盘（形态 A）**：摒弃臃肿桌面浏览器，采用 `Cage` + `Cog (WPE WebKit GPU 加速)` + 零依赖 Python 采集守护进程（常驻内存 ~11 MB，端口 `:8090`），默认适配 **20:9 横屏驾驶舱布局（支持 `↻ 翻转 180°` 与触控 1:1 映射）**、**45 秒自动物理熄灭背光 + 触屏/按键秒亮 + 60 秒像素微偏移**。
- **联通 5G SA 双栈 + SMS-over-IMS (`SDX55M`)**：交叉编译内置 `sdx55-boot` / `sdx55-qmi` / `rmnetctl`（硬件级 `blockdev --setro` 锁死 EFS/NV 只读 + 内存虚拟同步），配合 **`tqftpserv-v3`（QRTR `4096 v3`）**、**`munch-modem-daemon.py`（QRTR `IMSD 770 v1` + `APN=3GNET` 共享 `mux 8` IPv4/IPv6 双栈 + 实时 QMI WMS `store-and-notify` 短信接收/应答/解码 + HTTP `Date` 校时）** 与双卡 **`DDS=1`** 自动切换，并启用 `nftables` 公网 IPv6/IPv4 防火墙。

---

## 一、编译产物说明

| 产物文件 | 刷入目标分区 | 说明 |
| :--- | :--- | :--- |
| `uefi-munch-boot.img` | `boot_a` / `boot_b` | 基于 [`0xSelenicDove/edk2-msm-munch`](https://github.com/0xSelenicDove/edk2-msm-munch) 打包的 Header v3 UEFI 固件 |
| `munch-efi-super.img.zst` | `super` | 解压后刷入 `super`：含 ARM64 GRUB 菜单、Linux 7.4 `Image`、`sm8250-xiaomi-munch.dtb` 与 USB 救援 Initramfs |
| `munch-rootfs-userdata.simg.zst` | `userdata` | 解压后刷入 `userdata`：Debian 13 (`trixie`) Android Sparse 全盘镜像（首次启动自动扩满 224.8 GiB） |

---

## 二、全盘刷入步骤（单系统独占整机）

> ⚠️ **刷入前必看**：刷写 `userdata` 会彻底清空手机原安卓数据！请确认已完成 **Google Authenticator / Steam 令牌迁移**、个人相册备份，以及本机签名固件提取。

1. 解压云端产物：
   ```bash
   zstd -d munch-efi-super.img.zst
   zstd -d munch-rootfs-userdata.simg.zst
   ```
2. 手机进入 **Fastboot 模式**（关机按住 **音量下 + 电源键**），刷入 UEFI、GRUB 引导区与全盘根文件系统（绝对不要擦除或改动 `vendor_boot`、`dtbo`、`modem`、`persist` 与 `mdm1m9kefs*`）：
   ```bash
   fastboot flash boot_a uefi-munch-boot.img
   fastboot flash boot_b uefi-munch-boot.img
   fastboot flash super munch-efi-super.img
   fastboot flash userdata munch-rootfs-userdata.simg
   fastboot set_active a
   fastboot reboot
   ```
3. **首次开机与导入本机签名固件**：
   - 手机插电脑会自动建立 USB 网卡 `172.16.42.1`，SSH 登录（默认账号 `linux` / 密码 `linux`，**联网前请立即 `passwd` 修改密码！**）：
     ```bash
     ssh linux@172.16.42.1
     ```
   - 将本地合成好的本机签名固件包 `munch-local-firmware-ready.tar.gz` 导入手机并重启即可激活 GPU / Wi-Fi 6 / 蓝牙 / 音频：
     ```bash
     scp munch-local-firmware-ready.tar.gz linux@172.16.42.1:/tmp/
     ssh linux@172.16.42.1 "sudo tar -xzf /tmp/munch-local-firmware-ready.tar.gz -C / && sudo depmod -a && sudo reboot"
     ```
4. **连接 Wi-Fi 或启用联通 5G SIM 卡**：
   ```bash
   # 连接 Wi-Fi
   sudo nmcli dev wifi connect "<WiFi名称>" password "<WiFi密码>"

   # 按需启用并开机自启联通 5G 数据流量与 SMS-over-IMS 短信 (默认 APN=3GNET, MTU=1400, 自动切换卡槽 2 + DDS=1)
   sudo systemctl enable --now munch-modem.service
   ```
5. **自定义仪表盘卡片**：
   编辑 `/etc/munch-dashboard/custom.json` 或从局域网任意机器推送：
   ```bash
   curl -X POST http://172.16.42.1:8090/api/custom \
     -H "Content-Type: application/json" \
     -d '[{"label":"台式机 GPU","value":"58 °C","sub":"RTX 负载 72%"}]'
   ```
