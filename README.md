# skillctl

**一个地方管理所有 AI 工具的 skill。**

Claude Code、Cursor、Codex、Antigravity、Grok……每个工具都有自己的 skill 文件夹。skillctl 把 skill 统一存一份，再用一张表决定哪个工具启用哪些。

![启用矩阵：每一行是一个 skill，每一列是一个 AI 工具](docs/images/matrix.png)

每一行是一个 skill，每一列是一个 AI 工具，有颜色的格子表示已启用。

> 本文截图都来自真实运行的面板。其中 `anthropics-skills` 和 `superpowers` 是真实的开源仓库，自建的几个 skill 是演示用的。

## 你可能遇到过这些问题

| 遇到的问题 | skillctl 的办法 |
| --- | --- |
| 同一个 skill 要往好几个工具里各复制一份 | [只存一份，各工具共用](#1-同一个-skill-要复制好几份) |
| 记不清哪个工具开了哪些 | [一张表看全](#2-记不清哪个工具开了哪些) |
| 想批量开关，又怕改错 | [先暂存，确认后再应用](#3-想批量开关又怕改错) |
| 装新 skill 时，担心覆盖掉自己的 | [安装前先列清单，同名的会提醒](#4-装新-skill-时怕覆盖自己的) |
| 开源 skill 更新了却不知道 | [一键检查更新](#5-开源-skill-更新了却不知道) |
| 改过开源 skill，更新后改动没了 | [Fork 一份自己维护](#6-改过的开源-skill一更新就没了) |
| 文件夹越来越乱，有重复的、失效的 | [健康检查，逐条处理](#7-skill-文件夹越来越乱) |
| ChatGPT、Claude 桌面版只能手动上传 | [一键打包成 zip](#8-chatgpt-和-claude-桌面版要手动上传) |

## 快速开始

需要 `git` 和 Python 3.9 以上，支持 macOS、Windows 和 Linux。

**macOS / Linux**

```bash
git clone https://github.com/greek-zzf/skillctl.git ~/skillctl
mkdir -p ~/.local/bin
ln -sf ~/skillctl/skillctl.py ~/.local/bin/skillctl
skillctl
```

如果提示找不到 `skillctl` 命令，请把 `~/.local/bin` 加进 `PATH`。

**Windows**（在 PowerShell 里运行）

```powershell
git clone https://github.com/greek-zzf/skillctl.git $HOME\skillctl
[Environment]::SetEnvironmentVariable('Path', [Environment]::GetEnvironmentVariable('Path', 'User') + ";$HOME\skillctl", 'User')
```

关掉 PowerShell 重新打开，输入 `skillctl` 即可。不需要管理员权限，也不用打开开发者模式。

启动后浏览器会自动打开 <http://127.0.0.1:8765>。

**第一次打开时，已有的 skill 会这样处理：**

- 用 `npx skills add -g` 装的，会从 `~/.agents/skills` 移到 `~/skill-sources/vendor/` 统一管理，原来启用它的工具照常能用。
- 你手动放进各工具文件夹的，会留在原地不动，并列在「待处理」里，由你决定要不要收进来。

## 问题和解决办法

### 1. 同一个 skill 要复制好几份

**问题**：想让 Claude Code、Cursor 和 Codex 都用同一个 skill，就得复制三份。之后改了其中一份，另外两份还是旧的。

**办法**：skill 只在 `~/skill-sources` 存一份，各工具的文件夹里放的是指向它的快捷方式（软链，Windows 上是目录联接）。改一处，所有工具都是新的。

```text
~/skill-sources/mine/weekly-review      ← 真正的文件，只有这一份
        ↑                 ↑
~/.claude/skills/…   ~/.cursor/skills/…  ← 快捷方式
```

### 2. 记不清哪个工具开了哪些

**问题**：skill 装多了，要逐个打开文件夹才知道哪个工具用了什么。

**办法**：打开面板就是上面那张总表。左侧可以按来源和分组筛选，也可以隐藏用不到的工具；按 `/` 可以直接搜索。

### 3. 想批量开关，又怕改错

**问题**：给一个工具配齐常用 skill 要点很多次，点错了还不容易发现。

**办法**：勾选几个 skill，再点工具列头的「加入」。也可以直接点格子，单独开关一个。

![勾选两个 skill 后批量加入，底部列出还没应用的改动](docs/images/batch.png)

改动不会马上生效，而是先列在底部：蓝色 `+` 是准备开启，红色 `−` 是准备关闭。点「明细」可以逐条撤回，确认无误后点「应用」。

### 4. 装新 skill 时，怕覆盖自己的

**问题**：不清楚一个仓库里有哪些 skill，也担心同名的把自己写的覆盖掉。

**办法**：点右上角「＋ 安装」，粘贴 GitHub 网址，或拖入 zip、文件夹。安装前会先列出里面的 skill，由你勾选。

<img src="docs/images/install.png" width="560" alt="安装前的清单：两个新 skill 已勾选，一个同名 skill 默认跳过">

像图里的 `weekly-review`，自己已经有同名的，就会默认跳过。你也可以选「备份并覆盖」或「改名安装」。

### 5. 开源 skill 更新了却不知道

**问题**：装完就忘了，作者修了问题或加了功能，你用的还是旧版。

**办法**：点「检查更新」，有新版的会集中列在「待处理」里，可以单个更新，也可以全部同步。

![上游更新列表，显示哪些 skill 落后了几次提交](docs/images/updates.png)

- 整个仓库一起装的 skill 会一起更新，因为它们来自同一个 git 仓库。
- 如果作者已经删掉某个 skill，会标为「上游已下架」。想继续用，请先 Fork（见下一条）再清理。

### 6. 改过的开源 skill，一更新就没了

**问题**：按自己的习惯改了开源 skill，一更新，改动就被覆盖或产生冲突。

**办法**：点 skill 右侧的 ⓘ 打开详情，再点「Fork 到 mine/」。

<img src="docs/images/detail.png" width="380" alt="skill 详情：可以更新、逐个开关、Fork 或移入回收站">

Fork 会复制一份到 `mine/`，所有工具自动改用你的这份，之后更新也不会动它。请先 Fork 再修改。

### 7. skill 文件夹越来越乱

**问题**：时间久了，会出现重复的副本、指向不存在位置的快捷方式，或者分不清哪份才是最新的。

**办法**：「待处理」里的健康检查会找出这些问题，并给出对应的操作。

![健康检查：一个目录与仓库一致，另一个内容不同](docs/images/health.png)

图里是两种常见情况：

- **与仓库一致**：只是多余的副本，点「改为软链」即可，内容不变。
- **内容有差异**：先看清两边的区别，再选「收编覆盖」（留本地这份）或「改用仓库版」（留仓库那份）。

被替换的那份会先备份到回收站，不会直接删除。

### 8. ChatGPT 和 Claude 桌面版要手动上传

**问题**：这两个没有本地 skill 文件夹，只能在应用里上传，每次都要自己压缩。

**办法**：在表里照常勾选要用的 skill，再点左下角的「打包」，每个 skill 会生成一个 zip，拿去上传就行。

<img src="docs/images/pack.png" width="280" alt="左侧的打包按钮">

## 常见疑问

**删错了能找回来吗？**<br>
能。在面板里删除的 skill 会移到 `~/skill-sources/_hub/trash/`，按时间分文件夹存放，移回原来的位置就能恢复。

**格子里的「原」和「P」是什么意思？**<br>
「原」表示那里已经有一个不归 skillctl 管的文件夹，点它可以处理。「P」表示这个工具已经通过插件提供了同名 skill，再开启可能会重复加载。

**我的 skill 会被上传吗？**<br>
不会。面板只在你自己的电脑上运行，其他网站也无法操作它。只有安装和更新时才会联网下载。

**提示「页面已过期」怎么办？**<br>
这是因为 skillctl 重启过，刷新页面就好。

**Windows 上文件放在哪？**<br>
文中的 `~` 就是你的用户文件夹，比如 `~/skill-sources` 是 `C:\Users\你的用户名\skill-sources`。

**提示文件夹「正被其他程序占用」怎么办？**<br>
这是 Windows 的限制：有程序正在用这个文件夹里的文件。关掉对应的编辑器或 AI 工具再试，文件不会受影响。

## 不想开面板？用命令行

```bash
skillctl              # 打开面板
skillctl ui --no-open # 只启动服务，不自动打开浏览器
skillctl ls [工具]     # 看启用了哪些 skill
skillctl sync         # 收编新安装的 skill，重建快捷方式
skillctl outdated     # 检查更新
skillctl update [名称] # 更新，并清理上游已删除的 skill
skillctl fork <名称>   # 复制到 mine/ 自己维护
skillctl rm <名称>     # 移入回收站
skillctl doctor       # 健康检查
skillctl pack <工具>   # 打包 zip，工具填 chatgpt 或 claude-desktop
```

## 文件都放在哪

| 位置 | 内容 |
| --- | --- |
| `~/skill-sources/mine/` | 你自己写的，或 Fork 来的 skill。同名时优先用这里的 |
| `~/skill-sources/vendor/` | 开源 skill |
| `~/skill-sources/_hub/state.json` | 每个工具启用了哪些 |
| `~/skill-sources/_hub/trash/` | 回收站 |
| `~/skill-sources/_hub/dist/` | 打包好的 zip |

本仓库只有管理工具，不包含任何 skill。

**支持的工具**：Claude Code、Cursor、Codex、Antigravity、Grok CLI、Trae、Trae CN、CodeBuddy、OpenClaw、ZCode，以及需要上传的 ChatGPT 和 Claude 桌面版。其他工具如果使用 `~/.工具名/skills` 这样的文件夹，会尝试自动识别。

**可选依赖**：更新用 `npx skills` 安装的 skill 需要 Node.js；更新整个仓库需要 `git`。检查更新时如果遇到 GitHub 访问次数限制，可以设置 `GITHUB_TOKEN`，或登录 `gh`。
