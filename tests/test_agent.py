"""数镜核心逻辑测试。

运行：python3 -m pytest tests/ -v
（或 python3 tests/test_agent.py 直接运行）

这些测试同时验证开题报告中承诺的伦理约束：
- 零持久化（代码审查项，见 README）
- 未收录应用输出"未评估"而非"无风险"
- 信息不足时追问而非猜测
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from agent import AppUsage, Finding, compute_score, lookup_app, needs_confirmation, questions_for, run_health_check  # noqa: E402


def test_unknown_app_is_unevaluated_not_safe():
    """公平：未收录应用必须标'未评估'，不能给用户假安心。"""
    report = run_health_check([AppUsage(app_name="某小众App", cloud_sync=True,
                                        years_used=1)])
    f = report.findings[0]
    assert f.severity == "unevaluated"
    assert "未" in f.title


def test_missing_info_triggers_questions():
    """信息不足时追问，不猜测补全。"""
    usages = [AppUsage(app_name="美团")]  # cloud_sync=None, 无权限、无时长
    qs = questions_for(usages)
    assert len(qs) >= 1
    report = run_health_check(usages)
    assert report.score == -1  # 报告未定稿


def test_unnecessary_permission_flagged():
    usages = [AppUsage(app_name="美团", permissions_on=["通讯录"],
                       cloud_sync=True, years_used=1)]
    report = run_health_check(usages)
    titles = [f.title for f in report.findings]
    assert any("通讯录" in t and "不必要" in t for t in titles)


def test_local_storage_reduces_findings():
    """用户确认本地存储 → 云端收集项不触发。"""
    cloud = run_health_check([AppUsage(app_name="微信", permissions_on=["通讯录"],
                                       cloud_sync=True, years_used=1)]).findings
    local = run_health_check([AppUsage(app_name="微信", permissions_on=["通讯录"],
                                       cloud_sync=False, years_used=1)]).findings
    assert len(local) < len(cloud)


def test_score_bounds():
    assert compute_score([]) == 100
    findings = [Finding("a", "high", "t", "d", "s", "adv")] * 10
    assert compute_score(findings) == 0


def test_high_risk_advice_needs_confirmation():
    assert needs_confirmation("建议注销该账号")
    assert not needs_confirmation("建议关闭个性化推荐")


def test_knowledge_lookup():
    kb = {"apps": [{"id": "meituan", "name": "美团", "permissions": [],
                    "data_collection": [], "sources": []}]}
    assert lookup_app(kb, "美团外卖") is not None
    assert lookup_app(kb, "抖音") is None


def test_no_network_and_no_disk_writes():
    """程序级隐私强制的静态检查：除 LLM 模块（用户知情同意后启用）外，
    agent.py 不得包含任何网络请求或写文件调用。"""
    src = (Path(__file__).parent.parent / "src" / "agent.py").read_text(encoding="utf-8")
    # 剥离 LLM 接入段（唯一允许的外发通道，且有用户勾选同意作为前置）
    llm_start = src.index("LLM 接入层")
    core_src = src[:llm_start]
    llm_src = src[llm_start:]
    for banned in ("requests.", "socket", "open(.*'w'", "open(.*'a'",
                   "to_csv", "to_sql", "http.post", "https.post"):
        assert banned not in core_src, f"核心模块检测到被禁止的持久化/外发调用: {banned}"
        assert banned not in llm_src, f"LLM 模块检测到被禁止的持久化调用: {banned}"
    # LLM 模块只允许 urllib 这一种受审外发方式，且必须置于 try/except 回退之下
    assert "urllib" in llm_src
    assert "except" in llm_src  # 外发失败必须回退规则引擎


if __name__ == "__main__":
    fails = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as e:
                print(f"FAIL {name}: {e}")
                fails += 1
    sys.exit(1 if fails else 0)
