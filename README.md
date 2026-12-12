# Zotero Local MCP

[GitHub 仓库](https://github.com/runfengtsui/zotero-sqlite-mcp) · [问题反馈](https://github.com/runfengtsui/zotero-sqlite-mcp/issues)

一个只读 MCP 服务，让 AI 客户端直接读取本机 Zotero 文献库的条目、摘要和论文全文。

服务通过 stdio 与 MCP 客户端通信，读取本机 `zotero.sqlite` 和附件文件，不连接 Zotero Web API，不需要 API Key，也不要求 Zotero 桌面端正在运行。

## 功能

服务暴露五个工具：

| 工具                        | 用途                               |
| ------------------------- | -------------------------------- |
| `zotero_search_items`     | 按关键词搜索文献，支持标题/作者模式与全文模式，结果包含摘要节选 |
| `zotero_item_metadata`    | 读取单篇文献的完整元数据、摘要、标签、分类和附件路径       |
| `zotero_get_fulltext`     | 读取论文附件的全文，支持分块和指定提取引擎            |
| `zotero_list_attachments` | 列出文献的本地附件文件                      |
| `zotero_library_status`   | 查看文献数量、附件数量、缓存状态和可用引擎            |

典型用法：让 AI 搜索一个主题，读取命中论文的全文，生成方法、结论和局限的总结。服务负责取文本，总结由 AI 客户端完成。

## 安装

### 要求

- Python 3.10 及以上
- 一个已同步到本地的 Zotero 文献库（包含 `zotero.sqlite` 和 `storage/` 目录）
- [uv](https://docs.astral.sh/uv/)（推荐）或 pip

### 步骤

安装命令，会同时安装依赖并注册 `zotero-sqlite-mcp` 可执行文件：

```bash
uv tool install zotero-sqlite-mcp
```

其他安装方式：

```bash
pipx install zotero-sqlite-mcp
pip install zotero-sqlite-mcp
```

从源码安装：

```bash
git clone https://github.com/runfengtsui/zotero-sqlite-mcp
cd zotero-sqlite-mcp
uv tool install .
```

`mcp` 固定在 1.x。MCP SDK 2.x 将 `FastMCP` 改名为 `MCPServer`，本项目使用 1.x 接口。

验证安装：

```bash
zotero-sqlite-mcp --version
zotero-sqlite-mcp status
```

`status` 输出数据目录、数据库路径、是否找到数据库和可用引擎。

### 定位 Zotero 数据目录

服务按以下顺序查找包含 `zotero.sqlite` 的目录，使用第一个命中的路径：

1. 环境变量 `ZOTERO_DATA_DIR`
2. `~/Zotero`
3. `~/snap/zotero-snap/common/Zotero`（Linux Snap 安装）
4. `%APPDATA%\Zotero` 和 `%LOCALAPPDATA%\Zotero`（Windows）

未命中时使用 `~/Zotero`。Zotero 的数据目录位置可在桌面端的 设置 → 高级 → 数据目录位置 查看。如果库不在默认位置，设置环境变量：

```bash
export ZOTERO_DATA_DIR="/path/to/your/Zotero"
```

## 命令行用法

| 命令 | 作用 |
|---|---|
| `zotero-sqlite-mcp` | 启动 MCP 服务，等同于 `serve` |
| `zotero-sqlite-mcp serve` | 通过 stdio 启动 MCP 服务 |
| `zotero-sqlite-mcp status` | 显示数据目录、数据库状态和可用引擎 |
| `zotero-sqlite-mcp setup` | 打印 WorkBuddy 的 MCP 配置片段 |
| `zotero-sqlite-mcp setup --data-dir /path/to/Zotero` | 打印带指定数据目录的配置片段 |
| `zotero-sqlite-mcp --version` | 显示版本 |

## 接入 MCP 客户端

运行 `zotero-sqlite-mcp setup`，把输出的配置片段合并进客户端的 `mcpServers`：

```json
{
  "mcpServers": {
    "zotero": {
      "command": "zotero-sqlite-mcp",
      "args": ["serve"],
      "env": {
        "ZOTERO_DATA_DIR": "/path/to/your/Zotero"
      }
    }
  }
}
```

`env` 块在自动探测成功时可以省略。GUI 客户端找不到命令时，运行 `command -v zotero-sqlite-mcp`（Windows 用 `Get-Command`）获取绝对路径，填进 `command`。Windows 路径可用正斜杠。

配置保存后在客户端里启用服务，然后调用 `zotero_library_status` 检查连接。返回内容包含文献数量、附件数量和可用引擎。

## 工作方式

### 只读读取

数据库读取使用私有快照：服务把 `zotero.sqlite` 及其 WAL/SHM 文件复制到临时目录，再以 `mode=ro` 打开，并设置 `PRAGMA query_only=ON`。

这个设计处理两种情况：Zotero 退出后遗留的共享内存锁会让普通只读连接报 `database is locked`；带上 WAL 文件可以读到尚未合并进主库的最新改动。

快照按文件修改时间和大小刷新，最小间隔 5 秒，可通过 `ZOTERO_SNAPSHOT_MIN_INTERVAL` 调整。

服务不写入 Zotero 数据库，不修改附件，不与 Zotero Web API 通信。全文缓存写在 `~/.cache/zotero-sqlite-mcp/fulltext/`（Windows 下在 `%LOCALAPPDATA%`）。

### 全文提取引擎

服务内置两个 PDF 文本引擎，按论文语言选择：

- **PyMuPDF**：用于中文论文。中文 PDF 常用 CID 字体和全角字符，pdf-inspector 在这类文件上会出现空输出、结构解析失败或乱码。
- **pdf-inspector**：用于英文论文。Rust 实现的解析器，输出带标题层级的 Markdown，保留阅读顺序和表格结构。

`auto` 模式先用 PyMuPDF 读取前三页，检测到 20 个以上汉字就判定为中文论文，走 PyMuPDF；其余先走 pdf-inspector。提取结果经过质量校验：文本少于 50 字符或替换字符超过 2% 时切换到另一个引擎。

调用 `zotero_get_fulltext` 时传 `engine="inspector"` 或 `engine="pymupdf"` 可以强制指定，返回值头部标明实际使用的引擎。

引擎选择基于作者对 83 篇论文（21 篇中文、62 篇英文）的测试：

|                     | 中文论文 21 篇 | 英文论文 62 篇 |
| ------------------- | --------- | --------- |
| pdf-inspector 提取失败  | 5 篇（24%）  | 0 篇       |
| pdf-inspector 字符保留率 | 93%       | 103.6%    |
| pdf-inspector 有章节标题 | 16 篇      | 62 篇      |
| pdf-inspector 乱码字符  | 5,020     | 57        |
| PyMuPDF 提取失败        | 0 篇       | 0 篇       |

中文 PDF 交给 PyMuPDF，英文 PDF 交给 pdf-inspector。这个分流已写入 `auto` 逻辑。`engine` 参数可用于在自己的文献上验证这个选择。

### 分块与缓存

`zotero_get_fulltext` 的参数：

- `item_key`：Zotero 条目 key，八位字母数字，从搜索结果获取。
- `start`：从第几块开始读，从 1 起算。
- `limit`：读几块，每块约 12,000 字符。传 0 返回全文。
- `engine`：`auto`、`inspector` 或 `pymupdf`。

首次提取的文本写入缓存，后续读取直接命中缓存。缓存文件名包含附件 key、文件大小、修改时间和引擎名；换引擎会生成独立缓存，便于对比输出质量。

## 使用示例

搜索并总结：

> 搜索我 Zotero 里关于 aerodynamic heating 的论文，读取全文，总结研究方法、主要结论和局限

指定引擎读取某篇论文：

> 用 engine=pymupdf 读取条目 ABC12345 的全文并总结

分块读取长论文：

> 读取条目 ABC12345 的全文，先给我第 1 块，再根据目录读方法部分

## 环境变量

| 变量                             | 用途             | 默认值                           |
| ------------------------------ | -------------- | ----------------------------- |
| `ZOTERO_DATA_DIR`              | Zotero 数据目录    | 自动探测，失败时用 `~/Zotero`          |
| `ZOTERO_SNAPSHOT_MIN_INTERVAL` | 数据库快照最小刷新间隔（秒） | `5`                           |
| `XDG_CACHE_HOME`               | 全文缓存根目录        | `~/.cache` 或 `%LOCALAPPDATA%` |

## 许可证

MIT
