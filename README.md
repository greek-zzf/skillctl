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
| 开源 skill 更新了却不知道，也不敢随便更新 | [每天自动检查，更新前先看改动](#5-开源-skill-更新了不知道改了什么) |
| 改过开源 skill，更新后改动没了 | [Fork 一份自己维护](#6-改过的开源-skill一更新就没了) |
| 文件夹越来越乱，有重复的、失效的 | [健康检查，批量收编](#7-skill-文件夹越来越乱) |
| ChatGPT、Claude 桌面版只能手动上传 | [一键打包成 zip](#8-chatgpt-和-claude-桌面版要手动上传) |
| 有几台电脑，每台都要重新配一遍 | [用私有 GitHub 仓库备份和同步](#9-有几台电脑每台都要重新配) |
| 手滑删错了 | [在回收站里点恢复](#10-手滑删错了) |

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

**第一次打开时，会先列出要整理哪些 skill。你点确认之前，不会改动任何文件：**

- 用 `npx skills add -g` 装的，会从 `~/.agents/skills` 移到 `~/skill-sources/vendor/` 统一管理，原处留一条快捷方式，原来能用它的工具照常能用。
- 你手动放进各工具文件夹的，会留在原地不动，并列在「待处理」里，可以批量收进来。

没有需要整理的，就直接进入面板。确认过一次之后，新装的 skill 会自动收进来，不再询问。

## 问题和解决办法

### 1. 同一个 skill 要复制好几份

**问题**：想让 Claude Code、Cursor 和 Codex 都用同一个 skill，就得复制三份。之后改了其中一份，另外两份还是旧的。

**办法**：skill 只在 `~/skill-sources` 存一份，各工具的文件夹里放的是指向它的快捷方式（软链，Windows 上是目录联接）。改一处，所有工具都是新的。

```text
~/skill-sources/mine/weekly-review      ← 真正的文件，只有这一份
        ↑                 ↑
~/.claude/skills/…   ~/.cursor/skills/…  ← 快捷方式
```

**「共用」这一列是什么？** 它对应 `~/.agents/skills`。Codex、Cursor、Grok、Gemini CLI 等会直接读取这个文件夹，所以这一列开了，就对它们都生效。只想给其中一个工具用的，请关掉「共用」，只开那个工具自己的列。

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

从 GitHub 装的默认当作开源 skill，以后会提醒更新；自己上传的默认当作自己的，不会被自动更新。想改位置或分组，打开「高级选项」。

### 5. 开源 skill 更新了，不知道改了什么

**问题**：装完就忘了，用的还是旧版。想更新，又担心新版里多了不想要的东西。skill 是给 AI 看的指令，还可能带脚本，改了什么值得先看一眼。

**办法**：面板打开时每天自动检查一次，有新版就在「待处理」上显示数字。

![上游更新列表：一个仓库有新版，含 20 个 skill](docs/images/updates.png)

点「查看改动」，先看清楚再决定更不更新：

<img src="docs/images/preview.png" width="640" alt="更新前的改动对比：列出每个文件增删了哪些行，改动了脚本会提醒">

改动了脚本，或者藏了看不见的特殊字符，都会在最上面提醒。这只是帮你更快看到重点，不代表没有提醒就一定安全。

- 整个仓库一起装的 skill 会一起更新，因为它们来自同一个 git 仓库。
- 如果作者已经删掉某个 skill，会标为「上游已下架」。想继续用，请先 Fork（见下一条）再清理。

### 6. 改过的开源 skill，一更新就没了

**问题**：按自己的习惯改了开源 skill，一更新，改动就被覆盖或产生冲突。

**办法**：点 skill 右侧的 ⓘ 打开详情，再点「Fork 到 mine/」。

<img src="docs/images/detail.png" width="380" alt="skill 详情：可以更新、逐个开关、Fork 或移入回收站">

Fork 会复制一份到 `mine/`，所有工具自动改用你的这份，之后更新也不会动它。请先 Fork 再修改。

### 7. skill 文件夹越来越乱

**问题**：时间久了，会出现重复的副本、指向不存在位置的快捷方式，或者分不清哪份才是最新的。

**办法**：「待处理」里的健康检查会找出这些问题。散落在各工具文件夹里的，点「批量收编」一次处理完：

![批量收编：勾选要收进来的 skill，选归到自建、开源还是内置，内容不同的先选保留哪一份](docs/images/health.png)

- **归到哪一类**：有来源记录的默认归「开源」，其余默认归「自建」，都可以改。
- **内置**：工具自带的 skill 不归 skillctl 管。标为「内置」后不会再提醒，也不会被收编或删除；标错了，在健康检查的「内置」里点「不是内置的」。Hermes 自带的会自动识别。标记只在这台电脑上有效。
- **同名但内容不同**：点「和第一份对比」看清区别，再选一份保留。
- **用到了旁边的文件夹**：有的 skill 会引用旁边的文件，比如 `../_shared`，搬走后可能失效，所以默认不勾选。
- **改过的开源 skill**：选你改过的那份，会存到 `mine/`，开源原版不动。

收进来以后，原处留的是快捷方式。没被选中的那份会先备份到回收站，不会直接删除。

处理完或手动装了新 skill 后，点「重新检查」，会重新整理一遍。

如果显示「源不见了」，说明 `~/skill-sources` 里的那个文件夹被移走或删掉了。它的开关会一直保留，放回去就恢复；确定不要了，点「从清单移除」。

### 8. ChatGPT 和 Claude 桌面版要手动上传

**问题**：这两个没有本地 skill 文件夹，只能在应用里上传，每次都要自己压缩。

**办法**：在表里照常勾选要用的 skill，再点左下角的「打包」，每个 skill 会生成一个 zip，拿去上传就行。

<img src="docs/images/pack.png" width="280" alt="左侧的打包按钮">

### 9. 有几台电脑，每台都要重新配

**问题**：公司一台、家里一台，skill 要装两遍，开关也要配两遍。电脑坏了，自己写的 skill 就没了。

**办法**：用你自己的私有 GitHub 仓库做中转。这是可选功能，不设置也不影响其他功能。每台电脑只需设置一次：

1. 在 GitHub 上[新建一个仓库](https://github.com/new)，选 **Private**，里面什么都不用放。
2. 在第一台电脑上打开「备份与恢复」，填入仓库地址，点「连接」，再点「同步」。
3. 在其他电脑上装好 skillctl，填同一个地址，也点「连接」和「同步」。

之后在一台电脑上改了东西，点一下「同步」；到另一台电脑上，再点一下「同步」。

![备份页：同步前列出会上传和会下载什么，两台都改过的要选保留哪一份](docs/images/backup.png)

- **同步前先给你看**：会上传什么、会下载什么都列出来，点「同步」才会动。
- **两台都改过同一个 skill**：由你选保留哪一份。没选中的那份会进它所在电脑的回收站。
- **删除也会同步**：在一台上删掉的，另一台同步后也会移进回收站。
- **会同步**：你自己的 skill、每个工具的开关，以及开源 skill。整仓库安装的只记地址，到另一台电脑再从作者那里下载。
- **不会上传**：`.env`、私钥这类文件，以及内容里像是带有密钥的文件。识别不可能百分之百，密钥最好不要放在 skill 文件夹里。

连接时提示没有权限，说明这台电脑还没登录 GitHub。装好 [GitHub CLI](https://cli.github.com)，运行 `gh auth login`，再运行 `gh auth setup-git` 即可。

### 10. 手滑删错了

**问题**：删掉或覆盖了一个 skill，过后才发现还要用。

**办法**：打开「备份与恢复」，在回收站里点「恢复」。不需要设置同步。它会回到原来的位置，之前启用它的工具也会重新启用。

![回收站：每一项都可以恢复](docs/images/trash.png)

回收站不会自动清理，也不会上传。确定不要了，可以点「清空」，清空后就找不回来了。

## 常见疑问

**删错了能找回来吗？**<br>
能，在「备份与恢复」页的回收站里点「恢复」，见[第 10 条](#10-手滑删错了)。

**格子里的「原」「内」「P」是什么意思？**<br>
「原」表示那里已经有一个不归 skillctl 管的文件夹，点它可以处理。「内」表示这个工具自带同名 skill。「P」表示这个工具已经通过插件提供了同名 skill，再开启可能会重复加载。

**我的 skill 会被上传吗？**<br>
默认不会。只有连接了备份仓库，并且点了「同步」，才会上传到你自己的私有仓库；公开的仓库会被拒绝。面板只在你自己的电脑上运行，其他网站无法操作它。除此之外，它只在安装、更新、检查更新（每天自动一次），以及查看备份仓库有没有新改动时联网。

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
skillctl backup       # 和备份仓库同步，第一次要加上仓库地址
skillctl doctor       # 健康检查
skillctl pack <工具>   # 打包 zip，工具填 chatgpt 或 claude-desktop
```

第一次运行会改动文件的命令时，会先列出清单并等你确认。在脚本里使用，请加上 `--yes`。

## 文件都放在哪

| 位置 | 内容 |
| --- | --- |
| `~/skill-sources/mine/` | 你自己写的，或 Fork 来的 skill。同名时优先用这里的 |
| `~/skill-sources/vendor/` | 开源 skill |
| `~/.agents/skills/` | 多个工具共用的文件夹，里面放快捷方式。`npx skills` 新装的也会先放到这里 |
| `~/skill-sources/_hub/state.json` | 每个工具启用了哪些 |
| `~/skill-sources/_hub/trash/` | 回收站 |
| `~/skill-sources/_hub/dist/` | 打包好的 zip |
| `~/skill-sources/_hub/backup/` | 备份仓库在本机的副本，请不要直接修改 |

本仓库只有管理工具，不包含任何 skill。

**支持的工具**：Claude Code、Cursor、Codex、Antigravity、Grok CLI、Trae、Trae CN、CodeBuddy、OpenClaw、ZCode，以及需要上传的 ChatGPT 和 Claude 桌面版。其他工具如果使用 `~/.工具名/skills` 这样的文件夹，会尝试自动识别。

**可选依赖**：更新用 `npx skills` 安装的 skill 需要 Node.js；更新整个仓库需要 `git`。检查更新时如果遇到 GitHub 访问次数限制，可以设置 `GITHUB_TOKEN`，或登录 `gh`。
