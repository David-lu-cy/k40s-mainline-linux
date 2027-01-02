# K40S Mainline Linux

> 把 **Redmi K40S / POCO F4（`munch`，骁龙 870）** 刷成一台独占整机的 **主线 Linux 7.4（Debian 13）** 小型服务器 / 触控仪表盘，不再保留 Android。

| 项目 | 规格 |
| :--- | :--- |
| 设备 | Redmi K40S / POCO F4（`munch`，SM8250-AC，12 GB RAM + 256 GB UFS 3.1） |
| 系统 | Debian 13 `trixie` arm64，主线 Linux 7.4（BORE + MGLRU + 纯净 Cgroup v2 + AppArmor + 完整 Docker/TPROXY/WireGuard/FUSE-Passthrough 容器栈 + 4 GiB ZSTD-ZRAM） |
| 启动链 | 原厂 XBL/ABL → EDK2 UEFI（`boot_a`/`boot_b`）→ GRUB（`super`）→ ext4 根分区（`userdata`，`fast_commit` + `fstrim`） |
| 联网 | USB NCM 网卡（`172.16.42.1`）与 GRUB Type-C Host/OTG 模式切换、Wi-Fi 6、5G SA 双栈（多运营商自动 APN）+ IMS 短信 |
| 界面 | 横屏 60Hz OLED 触控仪表盘（`:8090`，DPMS 真熄屏）+ 独立虚拟无头 Wayland 远程桌面（`labwc` + `wayvnc` `:5900`），可选 `remote-desktop` / `headless-server` |

---

## 一、核心架构与安全特性

- **整机裸分区直挂**：不改动 GPT 分区表。原 `super` 分区（4096 扇区 FAT32，`LABEL=MUNCHEFI`）作为 UEFI/GRUB `/boot`，整块 `userdata`（约 224 GiB，`LABEL=LINUX_ROOT`）作为原生 `ext4` 根分区 `/`，首次启动自动扩容占满，启用 `fast_commit`、UFS `none` 调度器与定时 `fstrim.timer`。
- **12 GB 内存完整映射**：使用 [`David-lu-cy/edk2-msm-munch`](https://github.com/David-lu-cy/edk2-msm-munch) 固定构建产物（锁死 Commit SHA 与 SHA256），追加 `0x200000000–0x380000000` 高位 DDR 映射，系统可见约 **11.2 GiB** 物理内存。
- **USB 外设/Host 双设备树与 SLPI 稳定性处理**：真机验证确认上游 Linux 7.4 `dwc3-qcom-legacy` 配合 `pm8150b-charger` `extcon` 与延迟探测的 `pm8150b-typec` 会在充电检测阶段清除 `QSCRATCH` `UTMI_OTG_VBUS_VALID` 导致电脑无法枚举 USB NCM；因此默认 `/boot/sm8250-xiaomi-munch.dtb` 移除 `extcon`/`usb-role-switch` 并固定 `dr_mode = "peripheral"` 确保 `172.16.42.1` NCM 100% 稳定枚举，同时在 `/boot/sm8250-xiaomi-munch-host.dtb` 与 GRUB 菜单提供 `USB-C Host / OTG Mode` 供驱动 Type-C U 盘或 DisplayLink 外接屏；DTB 中已将 SLPI（`remoteproc@5c00000`）设为 `status = "fail"`（`slpi.mbn` 为可选固件）。
- **低功耗 60Hz 原生旋转仪表盘 + 独立无头 Wayland 远程桌面**：`munch-dashboard.service` 以专用非特权用户 `munch-dash`（`ProtectSystem=strict`、`NoNewPrivileges=yes`）运行，后台单线程定时缓存采样；物理屏幕 Wayland Kiosk 通过 `wlr-randr` 切换至 **60Hz + 原生 90°/270° 合成旋转**，45 秒超时联动 `bl_power` 与 `wlr-randr --off`（兼容 `wlopm`）关闭 DRM DPMS 显示链路；同时 `munch-desktop.service` 在独立运行时 `/run/munch-desktop`（`WLR_BACKENDS=headless`）提供 `1920x1080` 原生 `labwc` + `wayvnc`（`:5900`）虚拟桌面，不抢占物理屏、不唤醒物理背光，首次启动自动生成唯一 TLS/RSA 密钥与随机密码（`/etc/munch-desktop/vnc-password`），`nftables` 默认仅对 `lo`、`usb0` 及 `tailscale0`/`wg*` 组网放行，绝不向 5G 或公共 Wi-Fi 暴露。
- **多运营商 5G SA + SMS-over-IMS**：`tqftpserv-v3`、`sdx55-boot`、`munch-modem-daemon` 与 `munch-modem` 拆分为独立 systemd 服务单元；自动按 SIM 卡 PLMN 匹配移动（`cmnet`）/ 联通（`3gnet`）/ 电信（`ctnet`）/ 广电（`cbnet`）APN 与运营商动态 MTU，DNS 经 `systemd-resolved` 按接口管理不覆盖 Wi-Fi DNS；基带校准与 EFS 分区全程内核级只读（`blockdev --setro`），未插卡时优雅退出（`exit 2`）不循环重启。
- **安全基线**：镜像清理克隆态 `ssh_host_*`、`/etc/machine-id` 与容器引擎目录（首次开机唯一生成），默认 `nftables` 仅对 `lo` 与物理 `usb0`（及按需 `tailscale0`/`wg*`）放行入站流量，同时在 `forward` 链阻断 5G/公共 Wi-Fi 对 `docker run -p` 容器端口的未授权入站直连并自动钳制 5G `MTU 1400` TCP MSS；仪表盘通过只读事件快照 `/run/munch-docker/containers.json` 展示容器状态而不赋予 Web 进程 `docker` 组特权。

---

## 二、功能支持矩阵

| 状态 | 功能范围 |
| :--- | :--- |
| ✅ 已在真机验证 | UFS 原生启动、12 GB 内存、USB NCM + Type-C OTG 切换、5G SA IPv4/IPv6 双栈、IMS 短信实时接收、60Hz 横屏触控仪表盘、`systemd-timesyncd` NTP 对时、`nftables` 防火墙、TCP BBR + `fq` |
| 🟡 需导入本机固件 | Adreno 650 GPU、QCA6390 Wi-Fi 6、蓝牙、双扬声器音频（从你自己的手机分区提取并通过 `scripts/pack_local_firmware.py` 打包，仓库不含任何专有固件） |
| ❌ 未实现 / 不保证 | 语音通话（VoLTE/VoNR）、摄像头、指纹识别、NFC、深度睡眠（S2Idle）省电调优（主线已禁用 SLPI 传感器协处理器） |

---

## 三、编译产物与本地/云端构建

| 产物文件 | 刷入分区 | 说明 |
| :--- | :--- | :--- |
| `uefi-munch-boot.img` | `boot_a` / `boot_b` | Header v3 打包的 EDK2 UEFI（12 GB 解锁版） |
| `munch-efi-super.img.zst` | `super` | ARM64 GRUB（支持直接编辑 `/boot/EFI/BOOT/grub.cfg`）+ Linux 7.4 `Image` + DTB + 救援 initramfs |
| `munch-rootfs-userdata.simg.zst` | `userdata` | Debian 13 触控仪表盘版 Android Sparse 根分区镜像（Tag 发布同时产出 `munch-rootfs-userdata-headless.simg.zst`） |
| `kernel-modules-munch.tar.zst` | `/lib/modules` | 内核模块归档（供已刷机设备升级内核时同步更新模块） |

- **GitHub Actions 云端构建**：在 **Actions → Build Redmi K40S (munch) Mainline Linux 7.4 → Run workflow** 触发，`build-kernel` 与 `build-base-rootfs` 并行执行。
- **本地跨架构构建前置条件**：在 `arm64` Linux 宿主机可直接运行各构建脚本；若在 `x86_64` Linux 宿主机本地运行 `scripts/build_rootfs.sh`，需预先安装 `qemu-user-static` 与 `binfmt-support` 以支持 `arm64` `debootstrap` / `chroot`。

### 3.1 内核来源与补丁组

内核 = **kernel.org stable 仓库的固定标签**（默认 `v7.4`，SHA 强制校验）+ 本仓库 `patches/` 下的补丁，按文件名 `NNNN` 全局顺序 `git am`：

| 补丁组 | 内容 | 默认 |
| :--- | :--- | :--- |
| `patches/device` | munch 硬件支持（面板、触控、充电、音频、SDX55M、相机、QSEECOM、指纹、q6voice）+ `munch_defconfig` | ✅ 必选 |
| `patches/cachy` | CachyOS 调度/内存调优 + BORE（改善远程桌面等交互延迟；构建时强制关闭 `-O3`） | ✅ |
| `patches/mglru` | 树外 MGLRU-FG 与 zram 重构（改动核心内存管理，风险较高） | ❌ |

补丁导出自 `olzhas0986/linux@34ef473`（基于 7.4-rc8）。跟进 `v7.4.y`：在 Run workflow 填入新的 `kernel_tag` 与对应 `kernel_sha`（或修改 `scripts/resolve_kernel_source.sh` 中的默认值），补丁冲突时只需 rebase 对应补丁组。

构建同时启用：Qualcomm 硬件看门狗（systemd `RuntimeWatchdogSec=30s`）、软/硬死锁 panic + 10 秒自动重启、5G `rmnet_data0` 出口 CAKE 队列（未设带宽，可按实测上行 ~90% 手动 `tc qdisc change dev rmnet_data0 root cake bandwidth 40Mbit`）、BTF（可直接用 `bpftrace`）。

---

## 四、本机签名固件提取与打包说明

刷入 `userdata` 前，请先在原手机 Android（Root shell 或 Recovery）导出本机签名固件与音频校准文件（保存在电脑本地，**严禁上传公开仓库**）：

```bash
# 1. 在原 Android 手机上打包本机签名固件与 Tutu 扬声器校准数据
adb shell "su -c 'tar -czf /sdcard/munch-signed-firmware.tar.gz /vendor/firmware_mnt/image /vendor/firmware'"
adb pull /sdcard/munch-signed-firmware.tar.gz .
adb pull /vendor/etc/acdbdata/Tutu ./acdbdata/Tutu

# 2. 在电脑上合成主线 /lib/firmware 覆盖包（纯 Python PIL ELF 合并，自动跳过可选的 slpi.mbn）
python3 scripts/pack_local_firmware.py \
  ./munch-signed-firmware.tar.gz \
  ./munch-local-firmware-ready.tar.gz \
  --acdb-dir ./acdbdata/Tutu
```

---

## 五、刷入步骤

> ⚠️ **刷入 `userdata` 会清空手机原 Android 全部数据。** 请先确认相册、2FA 令牌及上节本机固件均已备份。
>
> ⚠️ **硬件红线——严禁向以下分区写入任何数据**：`vendor_boot`、`dtbo`、`vbmeta`、`modem_a/b`、`persist`、`fsg`、`fsc`、`mdm1m9kefs*`、`modemst*`、`xbl`、`abl`、`tz`、`hyp`。

```bash
zstd -d munch-efi-super.img.zst
zstd -d munch-rootfs-userdata.simg.zst

# 1.（可选）仅临时加载 UEFI 验证当前机器能否正常点亮 UEFI 画面（不写入分区；
#    注意：在刷入 super 的 MUNCHEFI 引导镜像前，临时加载只会停在 UEFI 界面而无法进入 Linux，
#    如需不改内置存储试跑完整系统，可将镜像写入 Type-C OTG U 盘引导）
fastboot boot uefi-munch-boot.img

# 2. 正式全盘刷入
fastboot flash boot_a uefi-munch-boot.img
fastboot flash boot_b uefi-munch-boot.img
fastboot flash super munch-efi-super.img
fastboot flash userdata munch-rootfs-userdata.simg
fastboot set_active a
fastboot reboot
```

---

## 六、首次登录、安全加固与常用操作

1. **USB 网卡 SSH 登录与密钥加固**：
   - 手机接电脑后枚举 `172.16.42.1`。若构建时未注入 `SSH_AUTHORIZED_KEY`，首次仅允许从物理 USB 网段以初始口令 `linux` 登录并强制立即修改密码：
     ```bash
     ssh linux@172.16.42.1
     # 导入你的公钥后彻底关闭密码登录：
     ssh-copy-id -i ~/.ssh/id_ed25519.pub linux@172.16.42.1
     ssh linux@172.16.42.1 "printf 'PermitRootLogin no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' | sudo tee /etc/ssh/sshd_config.d/20-hardening.conf && sudo systemctl reload ssh"
     ```
2. **导入本机签名固件包**：
   ```bash
   scp munch-local-firmware-ready.tar.gz linux@172.16.42.1:/tmp/
   ssh linux@172.16.42.1 "sudo tar --keep-directory-symlink -xzf /tmp/munch-local-firmware-ready.tar.gz -C / && sudo depmod -a && sudo reboot"
   ```
3. **连接 Wi-Fi、启用 5G 及按需放行局域网防火墙**：
   ```bash
   sudo nmcli dev wifi connect "<WiFi名称>" password "<密码>"

   # 按需启用并开机自启 5G 数据与短信（自动识别移动/联通/电信/广电 APN）
   sudo systemctl enable --now munch-modem.service

   # 默认防火墙仅放行 usb0；如需在受信家庭局域网（例如 192.168.1.0/24）访问 SSH/仪表盘：
   sudo nft add rule inet filter input ip saddr 192.168.1.0/24 tcp dport '{ 22, 8090 }' accept
   ```
4. **使用 Bearer Token 推送自定义仪表盘卡片**：
   ```bash
   TOKEN="$(ssh linux@172.16.42.1 'sudo cat /etc/munch-dashboard/token')"
   curl -X POST http://172.16.42.1:8090/api/custom \
     -H "Authorization: Bearer $TOKEN" \
     -H "Content-Type: application/json" \
     -d '[{"label":"台式机 GPU","value":"58 °C","sub":"负载 72%"}]'
   ```
5. **连接原生 Wayland 虚拟远程桌面（`labwc` + `wayvnc`）及已刷机设备一键部署**：
   - 默认镜像（`dashboard-a` 与 `remote-desktop`）已内置 `munch-desktop.service`（默认 `1920x1080@60Hz`，内置 `foot`、`waybar`、`fuzzel`、中文字体及右键分辨率切换菜单），与物理屏 OLED 仪表盘完全隔离。
   - **已刷旧版镜像的 K40S 或独立 Debian 13 云主机一键安装**：
     ```bash
     # 方式 A：从宿主机通过 SSH 一键推送并部署到目标 Debian 13 主机
     ./scripts/setup_remote_desktop.sh --remote linux@172.16.42.1

     # 方式 B：直接在目标 Debian 13 主机本地执行（可选自定义密码或仅限 127.0.0.1 隧道）
     sudo ./scripts/setup_remote_desktop.sh --mode 1920x1080@60Hz
     ```
   - **查看随机 VNC 密码并安全连接**（推荐使用支持 VeNCrypt/RSA-AES 的 **TigerVNC Viewer**、**Remmina** 或 **RealVNC Viewer**）：
     ```bash
     # 读取本机首次启动自动生成的 VNC 密码（用户名默认 linux）
     ssh linux@172.16.42.1 "sudo cat /etc/munch-desktop/vnc-password"

     # 1) 通过 SSH 隧道连接（适用于任何公网/局域网环境，无需开放公网防火墙端口）：
     ssh -L 5900:127.0.0.1:5900 linux@172.16.42.1
     # 然后在 VNC 客户端连接 127.0.0.1:5900

     # 2) USB 网卡或 Tailscale / WireGuard 内网直连：
     # 直接在 VNC 客户端连接 172.16.42.1:5900 或 <Tailscale-IP>:5900
     ```

---

## 七、内核原子升级与救砖回退原厂 Android 指南

### 7.1 已刷机设备升级内核（保留 `userdata` 数据）
升级前核验同一构建的镜像和模块包哈希，确认 `/boot` 挂载的是 MUNCHEFI、空间充足，并备份启动文件及对应模块。不同构建可能共用 `7.4.0+`，回滚也要成套恢复。先检查 `/boot/autoinst/`，避免旧模块包在下次启动时覆盖新模块。

#### 方式 A：在线文件级原子升级（推荐，保留现有 `/boot` 与 `userdata`）

将同构建的 `munch-efi-super.img` 只读挂载到 `/mnt/new-efi`，在模块包所在目录执行以下 Bash 命令。使用归档中实际的内核版本运行 depmod。逐文件在同一文件系统内重命名，最后替换 Image，整个升级过程需保持供电。中途出错请恢复备份后再重启。

```bash
set -euo pipefail
mountpoint -q /boot
mountpoint -q /mnt/new-efi
pkg=kernel-modules-munch.tar.zst
kver=$(tar --zstd -tf "$pkg" | awk -F/ '$1=="usr" && $2=="lib" && $3=="modules" && $4!="" {print $4}' | sort -u)
[[ -n "$kver" && "$kver" != *$'\n'* ]]
sudo tar --zstd -xf "$pkg" -C /
sudo depmod -a "$kver"
sudo cp /boot/boot/Image /boot/boot/Image.prev
cd /mnt/new-efi
for file in boot/sm8250-xiaomi-munch{,-host}.dtb boot/initramfs.cpio.gz EFI/BOOT/* boot/Image; do
  sudo cp "$file" "/boot/$file.new"
  sudo mv -f "/boot/$file.new" "/boot/$file"
done
sync
sudo reboot
```

#### 方式 B：Fastboot 整刷 `super` 镜像

**`munch-efi-super.img` 是新建的 FAT32 文件系统。整刷 `super` 会清空旧 `/boot/autoinst/` 中预放的模块包。** 保留 `userdata` 时，优先在进入 Fastboot 前按方式 A 解压同构建模块至 `/`，运行 `depmod -a "$kver"` 并 `sync`，再在宿主机执行 `fastboot flash super munch-efi-super.img`。

若已整刷且系统能启动，将同构建模块包放到**新**分区。initramfs 只识别 gzip 归档，请在设备上执行以下命令，再重启触发安装和 depmod。

```bash
set -euo pipefail
sudo mkdir -p /boot/autoinst
zstd -dc kernel-modules-munch.tar.zst | gzip -9 | sudo tee /boot/autoinst/modules.tmp >/dev/null
sudo mv /boot/autoinst/modules.{tmp,tar.gz}
sync
sudo reboot
```

若模块失配导致无法正常启动，可从 GRUB 进入 USB Rescue Shell，挂载根分区和 EFI 分区后恢复配套文件。

### 7.2 回退原厂 MIUI / HyperOS（救砖指南）
由于本项目未改动 GPT 分区表，且未触碰 `xbl`、`abl`、`tz`、`modem`、`persist` 与 `mdm1m9kefs*` 校准分区，随时可无损刷回原厂系统：
1. 下载对应地区的小米官方 **Redmi K40S / POCO F4 (`munch`) Fastboot 线刷包**（`.tgz`）并解压。
2. 关机按住 **音量下 + 电源键** 进入 Fastboot。
3. 执行官方线刷包内的 `flash_all.bat`（Windows）或 `flash_all.sh`（Linux/macOS，**注意选择不锁 Bootloader 的 `flash_all` 而非 `flash_all_lock`**），它会自动重刷原厂 `boot_a/b`、`super` 并格式化 `userdata`，重启即恢复完整原厂 Android。

---

## 八、许可证与致谢

本项目采用 [GPL-2.0-only](LICENSE) 许可证开源。致谢 [`0xSelenicDove/edk2-msm-munch`](https://github.com/0xSelenicDove/edk2-msm-munch)、[`olzhas0986/linux`](https://github.com/olzhas0986/linux)、[`olzhas0986/munch-6.18`](https://github.com/olzhas0986/munch-6.18) 以及 `edk2-msm` / `linux-msm` / `postmarketOS` 社区。
