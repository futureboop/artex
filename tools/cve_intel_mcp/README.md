# CVE 情报 MCP

这个 stdio MCP 供 ARTEX Agent 按软件包和版本查询公开漏洞情报。它使用 [OSV](https://osv.dev/) 数据，返回候选漏洞、受影响与修复版本，以及公告中的 PoC 参考资料。检索结果是排查线索；版本或产品匹配本身不证明目标存在漏洞。

## 工具

| 工具 | 返回内容 |
| --- | --- |
| `search_vulnerabilities` | 按软件包、生态和版本检索，返回 OSV/GHSA/CVE 编号、受影响及修复版本、来源和候选状态。 |
| `get_advisory` | 读取一条公告的说明、版本条件及来源链接。 |
| `list_poc_references` | 返回公告中可识别的 PoC 参考链接和简短摘要，供人工核对。 |

PoC 结果只包含参考资料，不下载或执行外部脚本，也不会自动向目标发送验证请求。外部公告和链接应作为不可信资料处理；核对漏洞的适用条件及测试授权后，再使用独立的验证流程。

## 在 ARTEX 中配置

运行镜像已把 `server.py` 放在 `/app/tools/cve_intel_mcp/server.py`，并包含 Python 3。进入 **系统设置 → MCP → 添加 MCP**：

| 字段 | 值 |
| --- | --- |
| 名称 | `cve-intel`（可自定） |
| 传输 | `stdio（本地）` |
| 命令 | `python3` |
| 参数 | `/app/tools/cve_intel_mcp/server.py` |

对应的配置字段为 `command="python3"`、`args=["/app/tools/cve_intel_mcp/server.py"]`。界面中的“参数”输入框以空格分隔参数，因此只填脚本路径，不填 JSON 数组。

保存并启用 MCP 后，打开该 MCP 的**工具列表**，点击**刷新**确认发现三个工具。随后在 MCP 卡片的“可见性（按 Agent 授权）”中勾选需要使用它的 Agent；也可以在 **系统设置 → Agent → 对应 Agent → MCP** 中设置可见性。未授权的 Agent 不会获得这些工具。

查询时运行容器需要能访问 OSV 的公开 API。若产品、版本或安装方式无法可靠识别，应把匹配结果标为候选，并结合厂商公告复核。
