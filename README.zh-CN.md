# Spacelink Kit（从 0 到 1 工程化套件）

将 **FoloToy AI Passport / Spacelink（ESP32-C3，8 MB Flash，无 PSRAM）** 从裸机一键打造成**口袋无线双向 AI 语音控制器、后台无感 AI 触发器（`AI BG`）与回复朗读器**——支持 **Linux / macOS / Windows**、USB / 局域网 Wi-Fi，以及**自备 VPS 多机自由切换与多人零串屏严格隔离**。

- **English README**: [README.md](README.md)
- **AI 接入规范（给 AI 看的 SOP）**: [AGENTS.md](AGENTS.md) / [SKILL.md](skills/spacelink-setup/SKILL.md)
- **硬件安全与分区保护说明**: [docs/HARDWARE_SAFETY.md](docs/HARDWARE_SAFETY.md)
- **自备 VPS 多机与多人隔离指南**: [docs/MULTI_USER_VPS.md](docs/MULTI_USER_VPS.md)

---

## 一句话让 AI 帮你从 0 配好（推荐）

打开 **Antigravity / OpenAI Codex / Claude Code / Cursor**，直接把下面这句话发给 AI：

> **复制给 AI 的提示词：**
>
> 「帮我克隆 `https://github.com/jayhaohaha/spacelink-kit.git`，先阅读 `AGENTS.md`，运行 `python3 spacelink.py doctor --json` 检查我的环境，然后一步步帮我把 Spacelink 卡片、本机后台（以及我自己的 VPS）全部配好。」

本仓库专门为 **AI 自主接管配置** 做了工程化改造：
- **单仓库完全自洽**：已内置 MIT 开源的 FoloToy ESP32-C3 硬件 BSP（`firmware/components/bsp/`），**不依赖任何私有仓库**，任何人克隆这一个仓库就能从 0 编译刷机。
- **统一总控命令 `spacelink.py`**：把原来分散的脚本收敛成标准子命令（支持 `--json` 机器体检），AI 无需瞎猜脚本和参数。
- **硬件安全兜底**：`flash` 子命令强制先备份 40 KB 出厂身份分区（`nvs@0x9000` + `cardid@0x356000`）并做 SHA-256 校验，绝不擦除出厂身份。
- **零个人隐私泄漏**：仓库中不含任何 VPS 地址、Token、邮箱或私钥；所有配置均在运行期由用户自己输入并保存至 `~/.config/spacelink-voice/`（`0600` 权限）。

---

## 核心特性

1. **安全刷机与双槽无线 OTA**
   - 保护出厂 `nvs@0x9000`（24 KB）和 `cardid@0x356000`（16 KB），支持 `factory + ota_0 + ota_1` 双槽无线 A/B 升级与 6 秒防变砖回滚。
2. **三模连接 + 4 槽智能 Wi-Fi**
   - 支持 USB、局域网 Wi-Fi（含校园网 802.1X `eduroam`、手机热点、双击 `DOWN` 开启 `Spacelink-Setup` 手机配网网页）与公网自备 VPS。
3. **自备 VPS：个人多机切换 + 多人零串屏隔离**
   - 每个用户拥有独立 32 位 `auth_token` 与专属端口池（`users.json`），自己名下可挂多台电脑（长按 `DOWN` 在自己的 `MAC ↔ LNX ↔ WIN` 间切换），但绝不可见也无法访问他人电脑。
   - 切 Wi-Fi 后 VPS 自动秒踢本人旧幽灵连接 + TCP Keepalive，主机端条件释放发送通道 + 说话期不断心跳 + 整页合并下发，彻底消除切换网络后的说话/翻页卡顿。
   - 一键开设**无 Shell 权限的纯隧道访客账号**（`python3 spacelink.py vps-guest`），借给朋友共用 VPS 也不用交出 root 权限。
4. **多 AI 助手深度协同**
   - 离线高精度中英双语识别（`faster-whisper-small` int8 + Silero VAD）。
   - 同时支持 **Antigravity（`agy`）**、**OpenAI Codex（CLI & 原生 ChatGPT/Codex 桌面端）**、**Claude Code**；支持 **`REVIEW` / `DIRECT` / `INSTANT` / `AI BG`** 四模式切换与屏幕高清中文翻页 + 语音朗读。

---

## 人工快速上手（统一 CLI）

```bash
git clone https://github.com/jayhaohaha/spacelink-kit.git
cd spacelink-kit

# 1. 环境体检（查看系统、USB 卡片、依赖、AI CLI 状态）
python3 spacelink.py doctor

# 2. 安装本机运行环境并生成个人 auth_token
python3 spacelink.py setup-host
# Linux 如需 systemd 开机自启可加 --install-service

# 3. （仅全新出厂卡需要）自动备份身份、编译并安全刷入 v6.4 固件
python3 spacelink.py flash

# 4. 配对卡片（本地 USB/局域网模式）
python3 spacelink.py pair --sync-active-wifi --wait-wifi 12
python3 spacelink.py run

# 5. （可选）部署到你自己的 VPS，支持多台个人电脑远程切换
python3 spacelink.py vps-setup

# 6. （可选）在你的 VPS 上为朋友开一条零串屏受限独立通道
python3 spacelink.py vps-guest alice 18805 <你的VPS_IP> <SSH端口>

# 7. 运行全部自动化自测
python3 spacelink.py test
```

### 按键速查（右侧三颗键，从上到下）

| 按键 | 主界面（待机 / 录音） | 审核界面（CHECK） | 回复阅读界面（AI） | 配网界面 |
|---|---|---|---|---|
| **上键 `UP`** | 短按：静音/朗读切换（思考中秒退）<br>长按：切四模式（`REVIEW`/`DIRECT`/`INSTANT`/`AI BG`）<br>双击：重看上一条回复<br>录音中短按：取消录音 | 短按：取消发送 | 短按：上一页（第 1 页切静音/朗读）<br>长按：返回主界面 | 退出配网 |
| **中键 `DOWN`** | 单击：免提录音开始/结束<br>**双击：开启 `Spacelink-Setup` 手机配网**<br>**长按：VPS 模式切换自己名下的电脑**（本地模式切麦克风增益） | 单击：多页翻页 / 单页重录 | 短按：下一页<br>长按：切换静音/朗读 | 退出配网 |
| **下键 `OK`** | 按住说话，松开识别（免提中单击结束） | 短按：确认发送<br>长按：放弃并重说 | 按住：打断朗读并直接语音回复 | 退出配网 |
