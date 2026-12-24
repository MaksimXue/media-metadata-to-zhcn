# PLEX 媒体元数据中文本地化

Plex 对中文标题的媒体默认按笔画数排列，检索中文电影不友好。本脚本可将指定库的排序标题转为拼音首字母（方便按拼音排序和检索），并把流派、风格、情绪、国家、导演等标签汉化。

> 复刻自 [sqkkyzx/my_script_for_plex](https://github.com/sqkkyzx/my_script_for_plex) 的 **Media Metadata To ZHCN** 功能，仅保留该功能并做了若干修复与优化，原项目已两年未更新。

## 相比原版的修复与优化

| # | 内容 |
|---|------|
| 1 | 修复 `raise "字符串"` 在 Python 3 下抛 `TypeError` 的 bug |
| 2 | 修复 `argparse` 用 `type=bool` 导致 `--sortTitle false` 仍为 `True` 的 bug，支持 true/false/1/0/yes/no |
| 3 | 命令行参数可覆盖配置文件（原版配置文件存在时完全忽略命令行参数） |
| 4 | 新增 `--dry-run` 预览模式：只打印将要做的修改，不写入 Plex |
| 5 | 新增 `--unlock-tags`：解锁标签锁定（原版函数已定义但从未调用，且传参有误） |
| 6 | 相对路径（config、tags）基于脚本所在目录解析，双击 bat 或任意目录运行都不再找不到文件 |
| 7 | 复用 HTTP 会话并加超时与自动重试；标签字典 URL 读取同样加超时 |
| 8 | 单条媒体处理失败不再中断整个任务，结束时汇总失败列表 |
| 9 | 标签翻译改为“只替换被翻译的标签”，不再先删光再重写，降低中途失败丢失标签的风险 |
| 10 | 已等于目标值的排序标题、已翻译的标签会跳过，重复运行幂等且更快 |
| 11 | 标签结果保序去重（原版用 `set`，顺序不稳定） |
| 12 | 补充 Mood/Style 常见标签译名，修正 Georgia、Djibouti 等国家译名，`tags.yaml` 去重整理 |
| 13 | 日志加时间戳；`启动.bat` 增加 `cd /d %~dp0` 与 UTF-8 编码；补充 `requirements.txt` 与 `.gitignore` |
| 14 | 标签翻译优先读取媒体对象自带标签（plexapi 属性 + 对象底层 XML，Movie/Show 的 Style/Mood 也能直接读到），0 网络请求；仅对象完全没有标签信息时才回退 REST（原版 1000+ 媒体要发 1000+ 次请求，370s+） |
| 15 | 标签阶段每 50 个媒体输出进度（已变更/缓存跳过/失败数），结束时统计回退 REST 数量，不再出现长时间无输出像卡死的情况 |
| 16 | 新增本地缓存 `.cache.json`：仅对回退 REST 的媒体记录（按媒体 `updatedAt` + 字典 hash 失效），第二次运行直接跳过 |
| 17 | 新增 `--no-cache`：忽略缓存，全量重新检查 |

## 功能

- 按标题拼音首字母设置排序标题（`titleSort`，并锁定该字段）
- 流派（Genre）、风格（Style）、情绪（Mood）、国家（Country）、导演（Director）标签汉化
- 支持配置文件或命令行参数运行
- 支持 `--dry-run` 预览、`--daysAgo` 增量处理

## 使用方法

### 1. 安装依赖

```bash
pip install -r requirements.txt
```

### 2. 配置

复制 `config.example.yaml` 为 `config.yaml` 并填写 Plex 地址与 Token（`config.yaml` 已被 `.gitignore` 忽略，不会被提交）：

```yaml
auth:
  baseurl: "http://127.0.0.1:32400"
  token: "你的 Plex Token"
```

### 3. 运行

```bash
# 先预览（不改动 Plex）
python media_metadata_to_zhcn.py --dry-run

# 确认无误后正式执行
python media_metadata_to_zhcn.py
```

Windows 下也可直接双击 `启动.bat`。

### 命令行参数（可覆盖 config.yaml）

| 参数 | 默认值 | 说明 |
|------|--------|------|
| `--configfile` | `config.yaml` | 配置文件路径 |
| `--baseurl` | - | Plex 地址，如 `http://127.0.0.1:32400` |
| `--token` | - | Plex Token |
| `--daysAgo` | `0` | 仅处理最近 N 天内新增的媒体，0 不限制（别名 `--days-ago` / `--daysago`） |
| `--sortTitle` | `true` | 排序标题转拼音首字母（别名 `--sort-title` / `--sorttitle`） |
| `--transTags` | `true` | 标签翻译（别名 `--trans-tags` / `--transtags`） |
| `--tagsFile` | `tags.yaml` | 标签字典路径，本地文件或 URL（别名 `--tags-file` / `--tagsfile`） |
| `--dry-run` | 关闭 | 预览模式，只打印不写入 |
| `--unlock-tags` | 关闭 | 解锁标签锁定，让 Plex 可重新刷新标签 |
| `--no-cache` | 关闭 | 忽略 `.cache.json` 缓存，全量重新检查 |
| `-v/--verbose` | 关闭 | 输出调试日志 |

优先级：命令行显式参数 > `config.yaml` > 内置默认值。

### 库类型与标签类型

仅通过 `config.yaml` 配置：

- `allowLibs`：允许操作的库类型（`movie` / `show` / `artist` 及其子项）
- `allowTags`：允许翻译的标签类型（`Genre` / `Style` / `Mood` / `Country` / `Director`）

### 自定义标签字典

编辑 `tags.yaml`，格式为 `"英文": "中文"`。`tagsFile` 也可以填 URL，每次运行拉取最新字典。

## 其他说明

### 如何查看 PLEX TOKEN

- Plex 服务器部署在 Windows 时：注册表 `计算机\HKEY_CURRENT_USER\Software\Plex, Inc.\Plex Media Server` 中的 `PlexOnlineToken`
- 或在 Plex Web 中打开任意媒体 → 查看信息 → XML 链接末尾的 `X-Plex-Token`

### 多音字

拼音转换使用 `pypinyin` 内置词典，常见多音字词组（如“重庆”“银行”）可正确识别；如需补充，可在脚本中调用 `pypinyin.load_phrases_dict()` 添加自定义词组。

### Python 版本

- 需要 Python >= 3.9（已用 3.13 测试）

## 致谢

- 原项目：[sqkkyzx/my_script_for_plex](https://github.com/sqkkyzx/my_script_for_plex)
- 原项目参考了 [timmy0209](https://github.com/timmy0209) 的 [plex-chinese-genre](https://github.com/timmy0209/plex-chinese-genre) 与 [plex-pinyin-sort](https://github.com/timmy0209/plex-pinyin-sort)
- 合集相关代码与部分国家翻译字典由 [x1ao4](https://github.com/x1ao4) 贡献
