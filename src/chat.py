"""数镜对话式体检 Agent v2 —— 助手引导 + 选项辅助。

核心交互模式：
1. 助手每轮给出明确的选项按钮（options），用户点选或自由输入皆可；
2. 助手按 App 逐个收集信息，每收齐一个就小结确认（"我记下了：美团，云端，3年"）；
3. 全部收齐 → 自动出暴露面体检报告。

伦理约束（与 agent.py 一致）：
- 会话仅存进程内存，不写日志不落盘；
- LLM 模式需用户显式同意（consent_llm），发送内容仅为体检对话；
- LLM 不可用时回退本地规则向导，功能不中断。
"""

from __future__ import annotations

import json
import os
import re

from agent import (AppUsage, Finding, Report, _call_llm_api, compute_score,
                   load_knowledge, run_health_check)

REPORT_MARKER = "###REPORT###"

SYSTEM_PROMPT = """你是"数镜"，个人数据暴露面体检助手，通过聊天帮用户弄清个人信息交给了谁。

交互规则：
1. 一次只问一个问题，口语化，友好，最多两句。
2. 每次回复必须带 options 字段：3~4 个简短选项帮用户快速回答（用户也可以不选而自由输入）。
3. 对每个 App 依次收集：名称 → 开启的权限 → 数据存本地还是云端 → 使用年数 → 是否存敏感内容（账单/健康/位置）。
4. 每收齐一个 App，用一句话小结确认，再进入下一个 App 或询问是否还有。
5. 当每个 App 都收集齐（名称+权限+存储方式+年数）且用户表示没有其他 App 时，输出报告。
6. 输出报告时：先一句总结，然后单独一行 {marker}，紧跟 JSON：
{{"findings":[{{"app":"...","severity":"high|medium|low|unevaluated","title":"...","detail":"...","source":"引用知识库source原文，没有则写'待核实'","advice":"..."}}],"score":0-100}}
7. 不得编造来源；知识库没有的应用 severity 用 unevaluated。
8. 出完报告后不再提问，只简要回答追问。

知识库：
{kb}
"""

# ---------- 本地规则向导（LLM 不可用/未同意时的回退） ----------
# 每一步给出选项，用户点选即可完成。

KNOWN_APPS = ["美团", "微信", "淘宝", "支付宝", "抖音", "云记账"]
PERM_OPTIONS = ["定位", "通讯录", "麦克风", "相机", "存储"]
PERM_CLUES = {"美团": ["定位", "通讯录"], "微信": ["通讯录", "麦克风"],
              "淘宝": ["存储"], "支付宝": ["相机"], "抖音": ["麦克风", "相机"],
              "云记账": ["存储"]}
STORAGE_OPTIONS = ["云端同步", "只存本地", "不确定"]
YEARS_OPTIONS = ["不到1年", "1-3年", "3年以上"]
SENSITIVE_OPTIONS = ["存账单", "存健康/位置等敏感信息", "只是普通内容"]


PERM_MAP = {"ACCESS_FINE_LOCATION": "定位", "READ_CONTACTS": "通讯录",
            "RECORD_AUDIO": "麦克风", "CAMERA": "相机",
            "READ_EXTERNAL_STORAGE": "存储", "READ_PHONE_STATE": "电话",
            "READ_SMS": "短信"}


def parse_perms_import(text: str) -> list[AppUsage]:
    """解析权限导出格式：每行 "应用名|PERM1,PERM2"（来自 scripts/export_android.sh）。"""
    usages = []
    for line in text.splitlines():
        line = line.strip()
        if "|" not in line:
            continue
        name, _, perms = line.partition("|")
        name = name.strip()
        if not name or len(name) > 30:
            continue
        u = AppUsage(app_name=name)
        for p in perms.split(","):
            u.permissions_on.append(PERM_MAP.get(p.strip(), p.strip()))
        usages.append(u)
    return usages


class ChatSession:
    """一轮体检对话。仅存内存，随进程销毁。"""

    def __init__(self, use_llm: bool = False):
        self.use_llm = use_llm
        self.history: list[dict] = []
        self.usages: dict[str, AppUsage] = {}
        # 规则向导状态机：ask_app → ask_perm → ask_storage → ask_years
        #            → ask_sensitive → next_app → (ready) report
        self.stage = "ask_app"
        self.current_app: str | None = None
        self.done = False

    # ---- 信息抽取（自由输入也接受） ----

    def _extract(self, text: str) -> None:
        # 新提到的 App
        for name in KNOWN_APPS:
            if name in text and name not in self.usages:
                self.usages[name] = AppUsage(app_name=name)
        # 特征归属：消息中提到的 App，否则归属当前正在询问的 App
        targets = [u for n, u in self.usages.items() if n in text]
        if not targets and self.current_app and self.current_app in self.usages:
            targets = [self.usages[self.current_app]]
        for u in targets:
            for p in PERM_OPTIONS:
                if p in text and p not in u.permissions_on:
                    u.permissions_on.append(p)
            if "云端" in text or "云同步" in text:
                u.cloud_sync = True
            if "本地" in text:
                u.cloud_sync = False
            m = re.search(r"(\d+)\s*年", text)
            if m:
                u.years_used = float(m.group(1))
            if "账单" in text or "敏感" in text or "健康" in text or "位置" in text:
                u.stores_sensitive = True

    def _app_ready(self, u: AppUsage) -> bool:
        return bool(u.permissions_on) and u.cloud_sync is not None and u.years_used > 0

    # ---- 主入口 ----

    def respond(self, user_msg: str) -> dict:
        if self.use_llm:
            out = self._respond_llm(user_msg)
            if out is not None:
                return out
        return self._respond_rule(user_msg)

    # ---- 规则向导 ----

    def _respond_rule(self, user_msg: str) -> dict:
        # 权限清单导入：粘贴 export_android.sh 的输出，一键带入
        if "|" in user_msg and user_msg.count("|") >= 1 and "\n" in user_msg:
            imported = parse_perms_import(user_msg)
            if imported:
                for u in imported:
                    key = u.app_name
                    if key in self.usages:  # 合并权限，不覆盖已有自述
                        self.usages[key].permissions_on = sorted(
                            set(self.usages[key].permissions_on) | set(u.permissions_on))
                    else:
                        self.usages[key] = u
                pending = [a for a, x in self.usages.items() if not self._app_ready(x)]
                if pending:
                    self.current_app = pending[0]
                    self.stage = "ask_storage"
                    return {"reply": f"收到！导入 {len(imported)} 个应用的权限清单 ✅\n"
                                     f"权限我已有记录，只需要补几个手机上看不到的信息。\n"
                                     f"先看【{self.current_app}】：它的数据存在哪里？",
                            "options": STORAGE_OPTIONS}
                return self._finalize()
        self._extract(user_msg)
        low = user_msg.lower()

        # "没有其他 App" → 收口出报告
        if self.stage == "next_app" and re.search(r"没有|没了|没了|没有了|就这些|完了|没了|不用了", user_msg):
            return self._finalize()

        if self.stage == "ask_app":
            if not self.usages:
                return {"reply": "先说说你常用的一个 App？点选或直接输入；\n"
                                 "也可以把手机权限清单粘贴进来（见 scripts/export_android.sh），一键导入：",
                        "options": KNOWN_APPS}
            self.current_app = next((a for a in KNOWN_APPS if a in user_msg
                                     and not self._app_ready(self.usages[a])), None)
            if self.current_app is None:
                self.current_app = next((a for a in self.usages
                                         if not self._app_ready(self.usages[a])), None)
            if self.current_app is None:
                return self._ask_next_app()
            self.stage = "ask_perm"
            perms = PERM_CLUES.get(self.current_app, PERM_OPTIONS[:3])
            return {"reply": f"好，【{self.current_app}】开启了哪些权限？",
                    "options": perms + ["不清楚"]}
            # 常见权限提示按 App 定制，帮助用户回忆

        if self.stage == "ask_perm":
            u = self.usages.get(self.current_app or "")
            if u and u.permissions_on:
                self.stage = "ask_storage"
                return {"reply": f"【{self.current_app}】的数据存在哪里？",
                        "options": STORAGE_OPTIONS}
            if low in ("不清楚", "不知道"):
                self.stage = "ask_storage"
                return {"reply": "没关系，先跳过。那它的数据存在哪里？",
                        "options": STORAGE_OPTIONS}
            return {"reply": f"比如定位、通讯录这类。【{self.current_app}】开了哪些权限？",
                    "options": PERM_OPTIONS + ["不清楚"]}

        if self.stage == "ask_storage":
            u = self.usages.get(self.current_app or "")
            if "云" in user_msg:
                if u:
                    u.cloud_sync = True
                self.stage = "ask_years"
                return {"reply": f"用了多久了？", "options": YEARS_OPTIONS}
            if "本地" in user_msg:
                if u:
                    u.cloud_sync = False
                self.stage = "ask_years"
                return {"reply": f"用了多久了？", "options": YEARS_OPTIONS}
            if "不确定" in user_msg:
                if u:
                    u.cloud_sync = True  # 不确定按更保守（云端）处理，报告会提示核实
                self.stage = "ask_years"
                return {"reply": "好，先按云端处理（更保守）。用了多久了？",
                        "options": YEARS_OPTIONS}
            return {"reply": "它的数据存在哪里？", "options": STORAGE_OPTIONS}

        if self.stage == "ask_years":
            u = self.usages.get(self.current_app or "")
            if u and u.years_used == 0:
                if "3年以上" in user_msg:
                    u.years_used = 5
                elif "不到1" in user_msg:
                    u.years_used = 0.5
                else:
                    m = re.search(r"(\d+)", user_msg)
                    if m:
                        u.years_used = min(float(m.group(1)), 3)
                    elif "1-3" in user_msg:
                        u.years_used = 2
            self.stage = "ask_sensitive"
            return {"reply": f"【{self.current_app}】里存过敏感内容吗（账单、健康、位置记录）？",
                    "options": SENSITIVE_OPTIONS}

        if self.stage == "ask_sensitive":
            u = self.usages.get(self.current_app or "")
            if u and ("账单" in user_msg or "敏感" in user_msg):
                u.stores_sensitive = True
            # 小结确认 + 进入下一 App
            summary = self._summarize(u)
            return self._ask_next_app(summary)

        if self.stage == "next_app":
            # 用户报了新 App → 回到 ask_app 流程
            if any(a in user_msg for a in KNOWN_APPS):
                self.stage = "ask_app"
                return self._respond_rule(user_msg)
            return {"reply": "好的，还有其他 App 吗？没有的话我就出报告啦～",
                    "options": ["没有了，出报告", "再想想"]}

        return {"reply": "我们继续～", "options": []}

    def _summarize(self, u: AppUsage | None) -> str:
        if not u:
            return ""
        perms = "、".join(u.permissions_on) or "（未说明）"
        store = "云端" if u.cloud_sync else "本地" if u.cloud_sync is False else "（未说明）"
        years = f"{u.years_used:g}年" if u.years_used else "（未说明）"
        sens = "含敏感内容" if u.stores_sensitive else "普通内容"
        return f"我记下了：【{u.app_name}】权限 {perms}｜{store}｜{years}｜{sens}。"

    def _ask_next_app(self, prefix: str = "") -> dict:
        # 还有未收齐的 App → 按缺什么问什么（导入清单的 App 已有权限，直接问存储）
        pending = [a for a, u in self.usages.items() if not self._app_ready(u)]
        if pending:
            self.current_app = pending[0]
            u = self.usages[self.current_app]
            if not u.permissions_on:
                self.stage = "ask_perm"
                perms = PERM_CLUES.get(self.current_app, PERM_OPTIONS[:3])
                return {"reply": f"{prefix}再看看【{self.current_app}】：开启了哪些权限？",
                        "options": perms + ["不清楚"]}
            self.stage = "ask_storage"
            return {"reply": f"{prefix}再看看【{self.current_app}】：它的数据存在哪里？",
                    "options": STORAGE_OPTIONS}
        self.stage = "next_app"
        self.current_app = None
        return {"reply": f"{prefix}还有其他常用的 App 吗？没有的话我就出报告啦～",
                "options": ["没有了，出报告", "再想一个"]}

    def _finalize(self) -> dict:
        report = run_health_check(list(self.usages.values()), load_knowledge())
        self.done = True
        return {"reply": "好，根据你说的信息，这是你的暴露面体检报告 📋",
                "report": report}

    # ---- LLM 模式 ----

    def _respond_llm(self, user_msg: str) -> dict | None:
        if not all(os.environ.get(k) for k in
                   ("DATAMIRROR_LLM_KEY", "DATAMIRROR_LLM_BASE", "DATAMIRROR_LLM_MODEL")):
            return None  # 未配置 → 回退规则向导
        self.history.append({"role": "user", "content": user_msg})
        kb = load_knowledge()
        prompt = SYSTEM_PROMPT.format(marker=REPORT_MARKER,
                                      kb=json.dumps(kb["apps"], ensure_ascii=False))
        try:
            raw = _call_llm_api_chat(
                [{"role": "system", "content": prompt}] + self.history[-12:])
        except Exception:
            self.history.pop()
            return None  # LLM 故障 → 回退规则向导
        self.history.append({"role": "assistant", "content": raw})
        # LLM 输出协议：JSON {"reply", "options", "report"?} 或含报告标记的文本
        try:
            stripped = re.sub(r"^```(json)?|```$", "", raw.strip(), flags=re.M).strip()
            if stripped.startswith("{"):
                data = json.loads(stripped)
                if "report" in data and data["report"]:
                    rep = data["report"]
                    findings = [Finding(f["app"], f["severity"], f["title"],
                                        f.get("detail", ""),
                                        f.get("source", "待核实"),
                                        f.get("advice", ""))
                                for f in rep.get("findings", [])]
                    report = Report(findings=findings,
                                    score=int(rep.get("score",
                                            compute_score(findings))))
                    self.done = True
                    return {"reply": data.get("reply", "这是你的体检报告："),
                            "options": data.get("options", []),
                            "report": report}
                return {"reply": data.get("reply", raw[:400]),
                        "options": data.get("options", [])}
        except (json.JSONDecodeError, KeyError, TypeError):
            pass
        # 报告标记协议（兼容自由文本输出）
        if REPORT_MARKER in raw:
            reply, _, payload = raw.partition(REPORT_MARKER)
            try:
                d = json.loads(re.sub(r"^```(json)?|```$", "", payload.strip(),
                                      flags=re.M).strip())
                findings = [Finding(f["app"], f["severity"], f["title"],
                                    f.get("detail", ""), f.get("source", "待核实"),
                                    f.get("advice", "")) for f in d["findings"]]
                report = Report(findings=findings,
                                score=int(d.get("score", compute_score(findings))))
                self.done = True
                return {"reply": (reply.strip() or "这是你的体检报告："),
                        "report": report}
            except (json.JSONDecodeError, KeyError):
                return {"reply": raw[:500], "options": []}
        return {"reply": raw, "options": []}


def _call_llm_api_chat(messages: list[dict]) -> str:
    """带 system 消息的 LLM 调用，要求 JSON 协议输出。"""
    import urllib.request

    base = os.environ["DATAMIRROR_LLM_BASE"].rstrip("/")
    sys_msg = messages[0]["content"] + '\n\n输出协议：每次回复输出一个 JSON 对象：'\
        '{"reply":"你的话","options":["选项1","选项2","选项3"]}；'\
        '输出报告时改为 {"reply":"总结","report":{...}}。只输出 JSON，不要多余文本。'
    req = urllib.request.Request(
        base + "/v1/messages",
        data=json.dumps({
            "model": os.environ["DATAMIRROR_LLM_MODEL"],
            "max_tokens": 2000,
            "system": sys_msg,
            "messages": [m for m in messages[1:] if m["role"] != "system"],
        }).encode("utf-8"),
        headers={
            "x-api-key": os.environ["DATAMIRROR_LLM_KEY"],
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return "".join(b.get("text", "") for b in data.get("content", []))
