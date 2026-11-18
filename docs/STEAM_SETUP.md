# Steam 壁纸设置

这份说明写给拿到安装包、想用 Steam 壁纸的人。

## 先说清楚三件事

1. **安装包里没有 Steam，也没有 Wallpaper Engine。** 本程序只负责每天挑一张、自动换上，Steam 和壁纸引擎要你自己装。
2. **Wallpaper Engine 是付费软件，约 ¥19，必须用自己的 Steam 账号购买。** 不能把别人的安装目录拷过来用，那是盗版，也违反 Steam 用户协议。
3. 程序会自动读取你电脑上 Steam 的安装位置和已订阅的创意工坊内容，通常**不需要你手填任何路径**。

---

## 需要准备

- 一个 Steam 账号（注册免费）
- Wallpaper Engine（Steam 商店应用 ID `431960`，约 ¥19）
- 一个能让 Steam 商店和创意工坊打开的加速工具（中国大陆需要）

---

## 第一步：让 Steam 商店和创意工坊能打开

国内直连时，Steam 商店、社区、创意工坊经常打不开。下面两种任选一种，**不需要都装**：

- **Watt Toolkit（原名 Steam++）**：免费开源，装好后勾选“商店加速 / 社区加速”，保持它后台运行即可。
- **游戏加速器**（UU、雷神等）：在加速列表里选 Steam 商店或 Steam 社区。

确认标准：用浏览器能打开下面两个网址，就算通了。

- `https://store.steampowered.com/`
- `https://steamcommunity.com/`

> 注意：普通代理（Clash、Pigeon 等）对 Steam 登录和商店经常无效，需要的是上面这种专门的 Steam 加速，或者 TUN 全局模式。

---

## 第二步：购买并安装 Wallpaper Engine

1. 打开 Steam → 商店 → 搜索 **Wallpaper Engine**
2. 购买（约 ¥19）并安装
3. 启动一次，确认桌面上出现了动态壁纸
4. 之后可以关掉窗口，程序能自己调起它

---

## 第三步：订阅创意工坊壁纸

1. Steam 库 → Wallpaper Engine → **创意工坊**
2. 挑喜欢的壁纸，点 **订阅**
3. 等 Steam 右下角的下载队列走完
4. 订阅内容会保存在 `steamapps\workshop\content\431960`

订阅得越多，每日壁纸的候选越丰富。没订阅也能用，但只能换静态图。

---

## 第四步：安装 Mural 每日壁纸

1. 双击 `Mural-Setup-x.x.x.exe`，**不需要管理员权限**
2. 安装向导里有一页 **「关联 Steam（可选）」**：会显示找没找到 Steam、记住登录的
   账号、Wallpaper Engine 装没装。没装的话点「在 Steam 打开 Wallpaper Engine」直接去
   商店页，装好后点「重新检测」；已经装了，那个按钮就变成「去创意工坊订阅更多壁纸」。这一页也可以顺手填 Steam Web API key（见下一节，
   点「申请 key…」打开申请页），留空直接下一步
3. 首次启动填视觉模型 API key（默认 DeepSeek，`platform.deepseek.com` 申请；
   想用智谱就把 `config.toml` 的 `[vision] provider` 改成 `"zhipu"`）
4. 安装时没填 Steam key、而程序在电脑上找到了 Wallpaper Engine 的话，首次启动还会
   **可选地**再问一次；留空直接跳过，不影响使用。第一张壁纸照常换
5. 首次运行的环境检查会直接告诉你：
   - 有没有找到 Wallpaper Engine
   - Steam 商店和社区能不能打开
   - 创意工坊订阅了几项
   - 有没有填 Steam Web API key
6. 正常情况下路径已经自动填好，直接用即可

---

## 可选：Steam Web API key（线上创意工坊）

不填也能用：程序会在**你已经订阅 / 已经下载**的创意工坊项目里挑。第一次启动时
（而且只在找到 Wallpaper Engine 时）会问你一次，之后随时可以在 **设置页 →
Steam Web API key** 补填或更换。

但要说清楚：key 只是线上创意工坊的四个条件之一。程序要**全部**满足才会去线上找图：

| 条件 | 默认 | 怎么设 |
|---|---|---|
| `[steam_workshop] enabled` | `false` | 编辑 `config.toml` |
| `[steam_workshop] steam_account` | 空 | 编辑 `config.toml`，填 Steam 登录名 |
| SteamCMD 已安装并登录过一次 | 无 | 解开 SteamCMD，用它登录（匿名登录下载不了付费游戏的工坊内容） |
| Steam Web API key | 空 | 安装向导「关联 Steam」页、首次运行弹窗，或设置页 |

**安装版没有前三项的配置界面**，要手动来：SteamCMD 放到
`%LOCALAPPDATA%\Mural\tools\steamcmd\steamcmd.exe`（或把路径写进
`[steam_workshop] steamcmd_path`），再编辑同一个文件里的 `enabled` 和
`steam_account`。源码版有现成脚本：

```powershell
.venv\Scripts\python scripts\install_steamcmd.py
.venv\Scripts\python scripts\steam_login.py
```

所以对大多数人来说，**填不填这一格都一样，用的都是已订阅的壁纸**——key 先存着
而已，等 SteamCMD 那条路配好了才会真的收到调用。日志会写明是哪一步没满足
（`steam workshop needs steam_account and steamcmd` / `no API key`）。

### 怎么申请

1. 浏览器登录 Steam，打开 `https://steamcommunity.com/dev/apikey`
   （国内直连打不开，先开 Watt Toolkit 的"商店/社区加速"，或用 Pigeon 走代理）
2. 「域名」一栏填 `localhost`（只是注册用，不做验证），同意条款后点注册
3. 复制那串 32 位字符
4. 粘贴到安装向导的「关联 Steam」页、首次运行的弹窗，或 **设置页 → Steam Web API key**，点「保存」
   （key 存在 Windows 凭据管理器里，不写进任何配置文件，界面上也不再显示）

> 这一步只认你登录 Steam 的那个账号，key 别外传。换机器或重装 Steam 后可以
> 重新申请一个，旧的会自动失效。

---

## 没自动识别怎么办

打开程序的 **设置页 → 检测 Steam 环境**：

- 显示“已找到 Wallpaper Engine” → 点 **保存** 写入配置
- 仍然找不到 → 先在 Steam 里启动一次 Wallpaper Engine，再点一次检测
- 还不行 → 手动编辑配置（`%LOCALAPPDATA%\Mural\config.toml`）：

```toml
[wallpaper_engine]
install_dir = "D:/games/steam/steamapps/common/wallpaper_engine"
config_path = "D:/games/steam/steamapps/common/wallpaper_engine/config.json"
```

路径换成你自己 Steam 库里的实际位置。

> 只想自己指定路径、完全不让程序自动探测，可以在 `[wallpaper_engine]` 里加
> `auto_detect = false`。关闭后程序不会改动任何 Steam 相关配置，本地创意工坊源
> 也要你手动在 `[sources]` 里设 `we_workshop_enabled = true`。

---

## 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| 商店打不开 | 加速工具没开，或开了但没勾选 Steam 商店 |
| 创意工坊能看、下载很慢 | 加速器里选“创意工坊下载”线路，或换个时段 |
| 填了 Steam key 好像没变化 | 线上创意工坊还缺 `enabled` / `steam_account` / SteamCMD（见上一节）。只用已订阅的壁纸时，这只 key 不会参与 |
| 提示“没找到 Wallpaper Engine” | 先在 Steam 启动一次 WE，再重启本程序 |
| 动态壁纸不换 | 默认只有插电时才换（电池保护）；要改就编辑 config.toml 的 `dynamic_requires_ac = false` |
| 动态壁纸没声音 | 默认静音；托盘菜单“壁纸声音”打开 |
| 换了壁纸但评分对不上 | 程序读的是 WE 当前实际状态，以桌面上的为准 |

---

## 不要做的事

- 不要把别人的 Wallpaper Engine 安装目录或工坊内容打包分享，那属于盗版分发。
- 不要把 Steam 账号密码交给任何人或填进任何“加速工具”的第三方页面。
- 不要因为某工具说“一键解锁全部付费壁纸”就去下载，几乎都是盗号或木马。
