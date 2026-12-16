# CodeCoverageAgent

<p align="center">
  <img src="docs/assets/banner.svg" alt="CodeCoverageAgent：你的测试调用到了哪些 C/C++ 接口？无需编译。" width="100%">
</p>

<p align="center">
  <a href="https://github.com/qualcomm/code-coverage-agent/actions/workflows/test.yml"><img src="https://github.com/qualcomm/code-coverage-agent/actions/workflows/test.yml/badge.svg?branch=main" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/version-0.6.0-1667d9" alt="Version 0.6.0">
  <img src="https://img.shields.io/badge/status-in%20development-orange" alt="Status: in development">
</p>

<p align="center"><a href="README.md">English</a> · <b>简体中文</b></p>

CodeCoverageAgent 是一个面向 C/C++ 项目的静态覆盖率分析工具。它读取源码和测试代码，识别你所选头文件中声明的公开接口，并追踪从测试到这些接口的静态调用路径。结果会列出没有任何测试调用到的接口；对测试能调用到的接口，则给出带文件和行号的调用链。它不编译项目、不运行测试，也不统计运行时覆盖率，所以只能用交叉工具链编译、只能在开发板上运行的代码也能分析。

使用方式有两种：在 Claude Code（或其他 MCP 客户端）里直接提问，或者使用 Web 应用（可以在本机运行，也可以用 Docker 部署）。代码仓库名是 `code-coverage-agent`，Python 包名和命令名是 `codecoverage-agent`。

## 分支

**main** 是主要开发分支。请从 `main` 创建功能分支，并向 `main` 提交 Pull Request。评审和 DCO 签署要求见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 环境要求

- Python 3.11 或更新版本。
- CodeGraph 1.6.2。安装包已包含 CodeGraph 及其 Node.js 运行时；从源码安装请见[安装 CodeGraph](docs/getting-started.md#install-codegraph)。
- MCP 方式：需要 Claude Code 等 MCP 客户端。MCP 方式和命令行都不需要模型服务。
- Web 应用：部署需要 Docker 和 Docker Compose；Intake Agent 和测试建议需要能访问 QGENIE 模型服务。

## 安装说明

### 快速开始：Claude Code

1. 按平台获取安装包：`codecoverage-agent-0.6.0-<platform>.zip`（`win32-x64`、`win32-arm64`）或 `.tar.gz`（`linux-x64`、`linux-arm64`、`darwin-x64`、`darwin-arm64`）。安装包里包含本工具、CodeGraph 1.6.2 和 Node.js。在安装包正式发布之前，请[从代码仓库自行构建](docs/mcp.md#get-the-installer-package)。

2. 解压安装包，在解压出的目录中运行：

   ```bash
   sh install.sh
   ```

   Windows 上改为双击 `install.cmd`，然后打开一个新的终端。安装不需要管理员权限，结束时会自动检查安装结果。

3. 在 Claude Code 中添加插件。插件会启动 MCP 服务器，并添加 `coverage` 技能：

   ```bash
   claude plugin marketplace add qualcomm/code-coverage-agent
   claude plugin install codecoverage-agent@codecoverage-agent
   ```

   插件市场就是本仓库。如果 Git 访问不了 GitHub，可以改为添加本地的代码仓库：`claude plugin marketplace add path/to/CodeCoverageAgent`。

4. 在项目目录中启动 Claude Code，然后提问，比如“`include/storage.h` 里哪些函数没有被测试调用到？”，或者运行：

   ```text
   /codecoverage-agent:coverage the storage client API
   ```

大项目的索引需要几分钟，在后台进行，关闭对话也不会中断。Claude 会给你一个 `sessionId`，之后在新对话里提供它，就能接着上次的进度继续。每一步的细节见 [coverage 技能](docs/mcp.md#the-coverage-skill)。

## 使用

### 为什么用它

gcov、llvm-cov 这类运行时覆盖率工具需要插桩编译，再在目标环境上跑一遍测试。对固件、下载下来的发布版本或者不完整的代码仓库来说，搭这套环境往往才是最难的一步，而且得到的是按行统计的结果，不是按接口。CodeCoverageAgent 只用你手上已有的代码，直接回答按接口的问题：

| | 运行时覆盖率（gcov、llvm-cov） | CodeCoverageAgent |
| --- | --- | --- |
| 需要编译 | 需要，并且要插桩 | 不需要 |
| 需要运行测试 | 需要，在目标环境上 | 不需要 |
| 统计对象 | 实际执行的行和分支 | 你所选头文件中的公开接口 |
| “哪些接口没有测试？” | 间接得出，要从按行的报告里看 | 直接给出清单 |
| 依据 | 命中次数 | 从测试出发的调用链，带文件和行号 |
| 能看出实际执行了什么 | 能 | 不能：只看静态调用路径 |

两者是互补的：用 CodeCoverageAgent 找出没有测试调用到的接口，用运行时覆盖率看已测接口执行得有多充分。

### 示例

```text
> net 和 storage 头文件里有哪些函数没有被测试调用到？

● 5 个接口中覆盖了 2 个（40%）—— src/net/net_socket.h、src/storage/storage_api.h

  未覆盖
  | 接口          | 签名                                                      |
  | Net_close     | int Net_close(int handle)                                 |
  | Net_send      | int Net_send(int handle, const void *data, size_t length) |
  | Storage_close | int Storage_close(int handle)                             |

> Net_open 是怎么被调用到的？

● NetFlow.Connects (tests/net_flow_test.cpp) → NetHelper_connect → Net_open
```

<sub>已简化。示例项目是虚构的测试数据 `tests/fixtures/intake_multimodule_project`，产品目录为 `src`，测试目录为 `tests`。</sub>

统计之前，Claude 会先找到源码和测试目录并建立索引，再列出匹配的头文件，等你确认。Web 应用显示的是同样的结果：

![Web 应用中示例项目的结果：5 个接口中有 2 个已覆盖](docs/assets/screenshot-result.png)

### 选择使用方式

| 你的情况 | 使用 | 详细说明 |
| --- | --- | --- |
| 用 Claude Code，代码在自己的机器上 | Claude Code 插件（推荐） | [快速开始](#快速开始claude-code)、[插件](docs/mcp.md#claude-code-plugin) |
| 用 Claude Code 但不装插件，或者整个仓库共用一个 `.mcp.json` | MCP 服务器 | [不使用插件](docs/mcp.md#claude-code-without-the-plugin)、[共享的 `.mcp.json`](docs/mcp.md#a-shared-mcpjson) |
| 用 Claude Desktop 或其他 MCP 客户端 | 写入客户端服务器列表的 MCP 服务器 | [其他客户端](docs/mcp.md#claude-desktop-and-other-clients) |
| 代码在你能登录的 Linux 编译主机上 | 编译主机上的 MCP 服务器，用 `claude mcp add` 注册一条 `ssh` 命令 | [编译主机](docs/mcp.md#code-on-a-build-host) |
| 多人在一台服务器上共享下载的版本 | Web 应用 | [入门指南](docs/getting-started.md)、[Docker 部署](docs/deployment.md) |
| 脚本或 CI 任务，plan 已经确认过 | 命令行：`codecoverage-agent analyze --plan plan.json` | [命令行](docs/getting-started.md#command-line) |

在 MCP 方式下，本工具运行在存放代码的机器上，和你对话的是你自己的 AI 助手。Web 应用有自己的助手 Intake Agent，它使用 QGENIE 模型服务；服务地址由运维人员通过 `--model-service-url` 或 `COVERAGE_AGENT_MODEL_SERVICE_URL` 设置，没有默认值。Web 应用的使用步骤见[入门指南](docs/getting-started.md)，各种 MCP 方式和[问题排查](docs/mcp.md#troubleshooting)见 [MCP 服务器](docs/mcp.md)。

### 工作原理

```mermaid
flowchart LR
    SRC["源码和测试"] --> IDX["1 · 建立索引<br/>CodeGraph 调用图<br/>+ 跨语言调用"]
    IDX --> SCOPE["2 · 确定范围<br/>由你确认头文件；<br/>接口清单锁定"]
    SCOPE --> RUN["3 · 分析<br/>从测试入口向前搜索，<br/>最多 12 层调用"]
    RUN --> OUT["coverage.json<br/>是否覆盖，以及调用链"]
```

1. 建立索引。[CodeGraph](https://github.com/colbymchenry/codegraph) 解析产品目录和测试目录，得到函数及其调用关系的调用图。本工具还会从源码中找出跨语言的调用并补上，例如 Java 的 `native` 方法、Rust 的 `extern "C"`、CPython 方法表和 pybind11。调用图和每个 C/C++ 文件的指纹一起保存为快照；如果之后源码有变化，分析会停下来，而不会把两个版本混在一起。
2. 确定范围。本工具列出项目中的头文件，以及每个头文件里已经有多少接口被测试调用到。你的 AI 助手推荐与问题相符的头文件，由你确认。所确认头文件中的每个公开声明都按签名对应到调用图中唯一的一个函数。得到的接口清单保存为 plan，之后不能再修改。
3. 分析。每个测试都是一个测试入口：GoogleTest 用例（连同 `SetUp` 和 `TearDown`），以及测试目录里没有被其他测试代码调用的函数。有调用路径能到达的接口是已覆盖，否则是未覆盖。整个过程没有模型参与，所以同样的代码和 plan 总是得到同样的结果。

精确的规则见[覆盖率概念](docs/coverage-concepts.md)。

### 局限

- 静态分析，不是运行时统计。“已覆盖”表示某个测试有一条调用路径通向该接口，不代表调用一定会执行，也不说明执行了哪些行。
- 调用图看不到的调用会让路径中断，例如通过函数指针、反射，或者按运行时算出的名字加载的库。调用 C 代码时只给出库名的情况（比如 Python 的 `ctypes`）会标记为需要人工核对的可能路径，不会算作已覆盖。
- 测试目录里每个没有被调用的函数都是测试入口，包括没人用的辅助函数。如果某个结果看起来不对，先看它的调用链从哪里开始。
- 只统计 C/C++ 接口。测试可以用其他语言编写。
- AI 测试建议只是提议。它们没有经过编译或运行，也不会让接口变成已覆盖；只有对修改后的测试重新分析才会。
- 项目目录必须可写，因为 CodeGraph 把索引保存在 `<project>/.codegraph/`。被 Git 跟踪的文件不会被修改。

### 数据去向

- MCP 方式：本工具运行在存放代码的机器上，不上传任何内容，也不调用任何模型。你的 AI 助手能看到工具返回的内容（路径、接口名、签名、调用链）以及它自己打开的文件。
- Web 应用：Intake Agent 会把你的消息、路径设置和候选头文件的路径发给 QGENIE 模型服务，但不发送源码文件。报告在服务器上生成，不经过模型。只有在你要求测试建议时才会发送源码片段：只包含你所选接口的相关片段，总计不超过 40,000 个字符。你的 API Key 只保存在服务器内存里，只在这次浏览器会话中有效。
- 封装函数（wrapper）判定是可选功能，默认关闭，MCP 方式下从不使用。它比较同一项目中调用相同代码的一个未测试 API 和一个已测试 API。开启后，它会把两者的源码片段发给 QGENIE 模型服务；它只补充说明性的封装函数状态，不会改变覆盖结果。见[配置](docs/configuration.md#wrapper-adjudication)。

## 开发

```bash
python -m venv .venv
# 使用当前 shell 对应的命令激活 .venv。
python -m pip install -e ".[dev,mcp]"
python -m pytest -q
node --test tests/web/*.test.cjs   # 浏览器脚本测试，需要 Node.js 22 或更新版本
python -m build                    # 把 wheel 和源码包构建到 dist/
```

完整的代码检查、测试、构建和 Pull Request 流程见 [CONTRIBUTING.md](CONTRIBUTING.md)。参与项目时请遵守[行为准则](CODE-OF-CONDUCT.md)。

### 文档

以下文档目前为英文。

| 用途 | 文档 |
| --- | --- |
| Claude Code 和其他 MCP 客户端 | [MCP 服务器](docs/mcp.md) · [coverage 技能](docs/mcp.md#the-coverage-skill) · [问题排查](docs/mcp.md#troubleshooting) |
| Web 应用和命令行 | [入门指南](docs/getting-started.md) · [配置](docs/configuration.md) · [Docker 部署](docs/deployment.md) |
| 理解结果 | [覆盖率概念](docs/coverage-concepts.md) · [报告格式](docs/report-interface.md) · [AI 测试建议](docs/test-gap-analysis.md) |
| 修改代码 | [架构](docs/architecture.md) · [plan 与运行](docs/plans-and-runs.md) · [贡献指南](CONTRIBUTING.md) |
| 其他 | [文档索引](docs/README.md) · [更新日志](CHANGELOG.md) · [安全策略](SECURITY.md) |

### 致谢

安装包中附带 [CodeGraph](https://github.com/colbymchenry/codegraph)（MIT 许可证）和 Node.js。附带的软件及其许可证见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

## 联系

一般问题、缺陷和功能建议请提交 [GitHub Issue](https://github.com/qualcomm/code-coverage-agent/issues)。安全漏洞请按 [SECURITY.md](SECURITY.md) 的说明，通过 Qualcomm 的私密安全报告渠道提交。

## 许可证

CodeCoverageAgent 采用 [BSD-3-Clause-Clear 许可证](https://spdx.org/licenses/BSD-3-Clause-Clear.html)。完整条款见 [LICENSE.txt](LICENSE.txt)，第三方组件的许可说明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
