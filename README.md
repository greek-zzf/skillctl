# skillctl

本地 **Agent Skill 管理服务**（控制面），不是 skill 内容仓库。

用来统一管理 Claude Code / Cursor / Codex / Antigravity / Grok 等工具里启用哪些 skill：分组浏览、开关、检查更新、删除回收，以及为 ChatGPT / Claude 桌面版打包上传。

Skill 源码本身仍放在本机的 `~/skill-sources/`（`mine/` 自建、`vendor/` 开源），**不会**进入本仓库。

## 布局

| 路径 | 用途 |
| --- | --- |
| 本仓库 `skillctl.py` + `panel.html` | 管理 CLI 与 Web 面板 |
| `~/skill-sources/mine/` | 自建 / fork 的 skill |
| `~/skill-sources/vendor/` | 第三方 skill |
| `~/skill-sources/_hub/state.json` | 各 AI 启用清单等运行时状态 |
| `~/.agents/.skill-lock.json` | 上游追踪（更新检测） |

## 安装

```bash
git clone https://github.com/greek-zzf/skillctl.git ~/skillctl
ln -sf ~/skillctl/skillctl.py ~/.local/bin/skillctl
chmod +x ~/skillctl/skillctl.py
```

确保 `~/.local/bin` 在 `PATH` 里。首次使用前准备 skill 源目录：

```bash
mkdir -p ~/skill-sources/{mine,vendor,_hub}
```

## 用法

```bash
skillctl              # 打开 Web 面板 http://127.0.0.1:8765
skillctl ui --no-open # 只起服务不自动开浏览器
skillctl sync         # 摄入新安装并重建各 AI 软链
skillctl outdated     # 检查可更新 / 上游已下架
skillctl update       # 更新过期项，并清理上游已删除的 skill
skillctl doctor       # 体检
skillctl ls [agent]   # 列出已启用
skillctl fork <name>  # 从 vendor 拷到 mine 便于改
skillctl rm <name>    # 移入回收站并清理软链
skillctl pack <agent> # 为上传型 AI 打 zip
```

## 说明

- 面板只监听本机 `127.0.0.1:8765`
- 依赖 Python 3.9+ 标准库；更新检测可选使用 `gh` / `GITHUB_TOKEN`
- 仓库内不含任何 skill 正文、不含 `state.json` / `trash`
