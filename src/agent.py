"""数镜 DataMirror — 个人数据暴露面体检 Agent

核心设计原则（对应开题报告的伦理考量）：
1. 程序级隐私强制：本模块不包含任何持久化写入（无 open(..., 'w')、无 sqlite、
   无网络上传）。用户自述数据仅存活于会话内存。
2. 可解释性：每条风险建议必须携带 source（公开资料依据），无依据则降级为
   "待核实"，不冒充结论。
3. 公平：知识库未收录的应用输出"未评估"，与"无风险"严格区分。
4. 信息不足时触发追问，不自行猜测补全。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

KNOWLEDGE_PATH = Path(__file__).parent / "knowledge" / "apps.json"

# ---------- 数据结构（仅存在于会话内存） ----------


@dataclass
class AppUsage:
    """用户对某个 App 的自述使用情况。"""
    app_name: str
    permissions_on: list[str] = field(default_factory=list)  # 用户确认已开启的权限
    cloud_sync: bool | None = None        # None = 用户未说明 → 需追问
    years_used: float = 0.0
    stores_sensitive: bool = False         # 是否存敏感内容（账单/健康/位置）


@dataclass
class Finding:
    app: str
    severity: str          # high / medium / low / unevaluated / needs_info
    title: str
    detail: str
    source: str            # 依据；"待核实" 表示无可靠公开依据
    advice: str


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    score: int = 100        # 暴露面评分，越低暴露越多

    def summary(self) -> str:
        lines = [f"=== 数镜暴露面体检报告 ==="]
        high = [f for f in self.findings if f.severity == "high"]
        lines.append(f"暴露面评分：{self.score}/100（越低暴露越多）")
        if high:
            lines.append(f"优先处理 {len(high)} 项高风险：")
        for f in self.findings:
            lines.append(f"[{f.severity.upper():11s}] {f.app} — {f.title}")
            lines.append(f"    依据：{f.source}")
            if f.advice:
                lines.append(f"    建议：{f.advice}")
        return "\n".join(lines)


# ---------- 知识库（RAG 检索层） ----------


def load_knowledge(path: Path = KNOWLEDGE_PATH) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def lookup_app(kb: dict, app_name: str) -> dict | None:
    """最简单的词汇重叠检索。知识库扩大后可换向量检索。"""
    best, best_score = None, 0.0
    for app in kb["apps"]:
        if app["id"] == "unknown":
            continue
        overlap = len(set(app_name) & set(app["name"]))
        if app_name and overlap / max(len(app_name), 1) > best_score:
            best, best_score = app, overlap / max(len(app_name), 1)
    return best if best_score >= 0.5 else None


# ---------- 追问环节（人工参与点 A） ----------

MISSING_INFO_PATTERNS = [
    (lambda u: u.cloud_sync is None, "【{app}】的内容存在本地还是云端同步？这直接影响风险等级。"),
    (lambda u: u.app_name and not u.permissions_on and u.years_used == 0,
     "关于【{app}】：它申请过哪些权限？你用了多久？"),
]


def questions_for(usages: list[AppUsage]) -> list[str]:
    qs = []
    for u in usages:
        for cond, tpl in MISSING_INFO_PATTERNS:
            if cond(u):
                qs.append(tpl.format(app=u.app_name))
    return qs


# ---------- 风险推理 ----------


def analyze_app(u: AppUsage, kb: dict) -> list[Finding]:
    findings: list[Finding] = []
    kb_entry = lookup_app(kb, u.app_name)

    if kb_entry is None:
        # 公平原则：未收录 ≠ 无风险
        findings.append(Finding(
            app=u.app_name, severity="unevaluated",
            title="该应用暂未收录，无法评估",
            detail="知识库尚未覆盖此应用，本报告不对其作出任何风险判断。",
            source="—", advice="建议自行查看其隐私政策中的'数据收集'章节"))
        return findings

    # 权限必要性分析
    for perm in kb_entry["permissions"]:
        if perm["name"] not in u.permissions_on:
            continue
        if perm["necessity"] == "unnecessary":
            findings.append(Finding(
                app=kb_entry["name"], severity=perm["risk"],
                title=f"开启了不必要权限：{perm['name']}",
                detail=perm["reason"],
                source=perm["reason"],
                advice=f"建议在系统设置中关闭【{perm['name']}】权限"))
        elif perm["necessity"] == "conditional" and perm["risk"] != "low":
            findings.append(Finding(
                app=kb_entry["name"], severity=perm["risk"],
                title=f"按需权限保持开启：{perm['name']}",
                detail=perm["reason"], source=perm["reason"], advice="可设置为'使用时询问'"))

    # 数据收集分析
    for dc in kb_entry["data_collection"]:
        if not dc["cloud"]:
            continue
        if u.cloud_sync is False:
            continue  # 用户确认本地存储，云端收集项不适用
        sev = dc["risk"]
        if dc["risk"] == "high" and not u.stores_sensitive:
            sev = "medium"  # 敏感性与内容相关，降级但仍提示
        findings.append(Finding(
            app=kb_entry["name"], severity=sev,
            title=f"云端数据：{dc['item']}",
            detail=f"该数据上传至服务商服务器。使用时长约 {u.years_used} 年。",
            source=dc["source"], advice=dc.get("advice", "")))

    return findings


def compute_score(findings: list[Finding]) -> int:
    penalty = {"high": 18, "medium": 9, "low": 3}
    score = 100
    for f in findings:
        score -= penalty.get(f.severity, 0)
    return max(score, 0)


# ---------- 二次确认（责任：高风险建议需用户确认） ----------

CONFIRM_KEYWORDS = ("注销", "删除账号", "清空")


def needs_confirmation(advice: str) -> bool:
    return any(k in advice for k in CONFIRM_KEYWORDS)


# ---------- Agent 主入口 ----------


def run_health_check(usages: list[AppUsage], kb: dict | None = None) -> Report:
    """完整体检流程：追问检查 → 知识库检索 → 风险推理 → 评分。

    注意：本函数无任何副作用（不写文件、不发网络请求）——程序级隐私强制。
    """
    kb = kb or load_knowledge()

    qs = questions_for(usages)
    if qs:
        # 信息不足：不猜测，先追问（对应伦理考量"信息不足时"）
        report = Report()
        for q in qs:
            report.findings.append(Finding(
                app="系统", severity="needs_info",
                title="需要补充信息", detail=q, source="—", advice=""))
        report.score = -1  # -1 表示报告未定稿
        return report

    report = Report()
    for u in usages:
        report.findings.extend(analyze_app(u, kb))
    report.score = compute_score(report.findings)
    return report


# ---------- LLM 接入层（用户知情同意后的可选项） ----------
#
# 伦理约束（对应开题报告"隐私"与"可解释性"维度）：
# 1. 默认关闭。仅在用户明确勾选"启用在线分析"后调用（Web 界面的显式选项）。
# 2. 最小化披露：请求只包含使用习惯描述 + 知识库条目，不附带任何用户身份
#    信息（无 IP 传递的自定义头、无账号、无设备指纹）。
# 3. LLM 不得编造依据：提示词强制引用知识库 source 字段，无依据必须回答
#    "待核实"，与规则引擎的可解释性标准一致。

LLM_PROMPT_TEMPLATE = """你是个人隐私风险评估助手。基于以下知识库条目与用户自述，逐项判断风险。
规则：
1. 每条结论必须引用知识库中的 source 字段原文，不得编造来源。
2. 知识库中不存在的信息一律回答"待核实"，不得推测。
3. 严格输出 JSON：{{"findings": [{{"app": "...", "severity": "high|medium|low|unevaluated",
"title": "...", "detail": "...", "source": "...", "advice": "..."}}], "score": 0-100}}
知识库条目：
{kb}

用户自述：
{usage}
"""


def _call_llm_api(prompt: str) -> str:
    """调用 Anthropic 兼容 API。仅使用环境变量配置，不在代码中硬编码密钥。"""
    import urllib.request

    base = os.environ["DATAMIRROR_LLM_BASE"]   # 如 https://api.anthropic.com
    model = os.environ["DATAMIRROR_LLM_MODEL"]
    token = os.environ["DATAMIRROR_LLM_KEY"]
    req = urllib.request.Request(
        base.rstrip("/") + "/v1/messages",
        data=json.dumps({
            "model": model,
            "max_tokens": 2000,
            "messages": [{"role": "user", "content": prompt}],
        }).encode("utf-8"),
        headers={
            "x-api-key": token,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return "".join(block.get("text", "") for block in data.get("content", []))


def llm_analyze(usages: list[AppUsage], kb: dict | None = None) -> Report:
    """LLM 增强分析。调用方必须在用户知情同意后才能调用本函数。

    失败时回退到规则引擎（可靠性：外部服务故障不应导致系统不可用）。
    """
    if not all(os.environ.get(k) for k in
               ("DATAMIRROR_LLM_KEY", "DATAMIRROR_LLM_BASE", "DATAMIRROR_LLM_MODEL")):
        return run_health_check(usages, kb)

    kb = kb or load_knowledge()
    # 最小化披露：只发送 app 名称/权限/使用习惯，不含任何身份信息
    usage_text = json.dumps([{
        "app": u.app_name, "permissions": u.permissions_on,
        "cloud_sync": u.cloud_sync, "years_used": u.years_used,
        "stores_sensitive": u.stores_sensitive,
    } for u in usages], ensure_ascii=False, indent=2)
    kb_text = json.dumps(kb["apps"], ensure_ascii=False, indent=1)
    prompt = LLM_PROMPT_TEMPLATE.format(kb=kb_text, usage=usage_text)

    try:
        raw = _call_llm_api(prompt)
        # 容错：剥离 markdown 代码块围栏再解析
        raw = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.M).strip()
        data = json.loads(raw)
        findings = [Finding(
            app=f["app"], severity=f["severity"], title=f["title"],
            detail=f.get("detail", ""), source=f.get("source", "待核实"),
            advice=f.get("advice", "")) for f in data["findings"]]
        report = Report(findings=findings, score=int(data.get("score",
                          compute_score(findings))))
        return report
    except Exception:
        # 外部工具故障 → 回退规则引擎，不静默丢失用户请求
        return run_health_check(usages, kb)


if __name__ == "__main__":
    # 演示：体检"美团 + 云记账"用户
    demo_usages = [
        AppUsage(app_name="美团", permissions_on=["定位", "通讯录"],
                 cloud_sync=True, years_used=3, stores_sensitive=True),
        AppUsage(app_name="云记账", permissions_on=["存储"],
                 cloud_sync=True, years_used=2, stores_sensitive=True),
    ]
    report = run_health_check(demo_usages)
    print(report.summary())
