# 数镜 DataMirror

你的个人数据暴露面体检 Agent —— 帮你搞清楚个人信息到底交给了谁。

《计算机工程伦理与职业素养》课程大作业项目。

## 这是什么

用户用自然语言描述自己的 App 使用习惯，数镜输出一份**暴露面体检报告**：

- 暴露面评分（0~100，越低暴露越多）
- 逐项风险清单，**每条附公开资料来源依据**
- 可执行的整改建议（用户自主执行，Agent 不代办）

## 核心伦理设计（对应开题报告承诺）

| 承诺 | 实现方式 |
|---|---|
| 程序级隐私强制，不靠提示词 | `agent.py` 无任何持久化写入与网络外发调用；`tests/test_no_network_and_no_disk_writes.py` 做静态检查强制约束 |
| 可解释性 | 每条建议必须携带 `source` 字段；无依据则标"待核实" |
| 公平（未收录 ≠ 无风险） | 知识库未覆盖的应用输出 `unevaluated`，与"无风险"严格区分 |
| 信息不足时追问而非猜测 | 触发追问环节，报告标记为未定稿（score = -1） |
| 高风险建议二次确认 | `needs_confirmation()` 对含"注销/删除账号/清空"的建议要求确认 |

## 环境配置

仅需 Python 3.9+，无第三方依赖（默认离线规则引擎模式）：

```bash
python3 --version  # >= 3.9
```

（可选）接入 LLM 增强推理：设置环境变量 `DATAMIRROR_LLM_KEY`。默认关闭，保证零数据外发。

## 运行方法

```bash
# Web 聊天式体检（推荐演示入口）
python3 src/server.py        # 访问 http://localhost:8000

# CLI 演示：体检"美团 + 云记账"用户
python3 src/agent.py

# 作为库调用
import sys; sys.path.insert(0, 'src')
from agent import AppUsage, run_health_check
report = run_health_check([AppUsage(app_name="美团", permissions_on=["定位"],
                                    cloud_sync=True, years_used=3)])
print(report.summary())
```

> 注意：如本机设置了 http_proxy 等代理环境变量，访问 localhost 前请先关闭代理
> 或使用 `curl --noproxy '*'`，否则浏览器/curl 请求会被代理拦截。

## 测试方法

```bash
python3 tests/test_agent.py          # 自带轻量 runner
# 或
python3 -m pytest tests/ -v          # 若安装了 pytest
```

当前 8 项测试全部通过，覆盖：未收录应用处理、追问逻辑、权限判定、
本地/云端区分、评分边界、二次确认、知识库检索、**零持久化静态检查**。

## 项目结构

```
datamirror/
├── docs/            # 开题报告PPT、讲稿、项目报告、视频脚本
├── src/
│   ├── agent.py         # 核心管线：追问→检索→推理→评分
│   ├── chat.py          # 对话式体检（选项引导 + LLM 同意闸门 + 本地回退）
│   ├── server.py        # 零依赖 Web 服务（标准库 http.server）
│   ├── web/chat.html    # 聊天界面
│   └── knowledge/
│       └── apps.json    # App 数据收集画像知识库（引用公开隐私政策）
├── tests/
│   └── test_agent.py    # 8 项测试，含伦理约束静态检查
└── README.md
```

## 路线图

- [x] v0.1（12/10 中期）：规则引擎 + 知识库 v1（9 个主流 App + 通用条目）+ CLI/Web 体检
- [ ] v0.2：LLM 增强自然语言理解（仅发送使用习惯、不附带身份，需用户显式同意）
- [ ] v0.3：扩大知识库至 30+ 应用
- [ ] v1.0：用户试用反馈迭代（首批 5~10 人）

## 局限（如实声明）

- 知识库条目基于公开资料整理，可能过期；过期内容应标注"待核实"而非冒充结论
- 当前覆盖主流 App 有限，未收录应用一律标"未评估"
- 本工具输出仅供参考，不构成法律意见
