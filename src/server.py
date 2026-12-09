"""数镜 Web Demo — 零依赖（仅 Python 标准库）。

运行：python3 src/server.py
访问：http://localhost:8000

隐私约束与 agent.py 一致：用户自述仅存于请求处理的内存中，
服务器不写日志、不持久化、不外发任何数据。
"""

import json
import sys
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from agent import AppUsage, llm_analyze, run_health_check  # noqa: E402
from chat import ChatSession  # noqa: E402

STATIC_DIR = Path(__file__).parent / "web"

# 会话仅存于进程内存：重启即消失，不写日志不落盘（隐私设计的一部分）。
CHAT_SESSIONS: dict[str, ChatSession] = {}


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html", "/chat", "/chat.html"):
            self._send(200, (STATIC_DIR / "chat.html").read_bytes(), "text/html; charset=utf-8")
        else:
            self._send(404, b"not found", "text/plain")

    def do_POST(self) -> None:
        if self.path == "/api/chat":
            self._handle_chat()
        elif self.path == "/api/check":
            self._handle_check()
        else:
            self._send(404, b"not found", "text/plain")

    def _handle_chat(self) -> None:
        try:
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            sid = req.get("session_id") or uuid.uuid4().hex
            # 用户同意且服务端已配置 LLM 才启用在线分析；否则本地规则向导
            use_llm = bool(req.get("consent_llm"))
            sess = CHAT_SESSIONS.get(sid)
            if sess is None or sess.use_llm != use_llm:
                sess = ChatSession(use_llm=use_llm)
                CHAT_SESSIONS[sid] = sess
                # 简单防膨胀：会话数超上限时清空最早的（进程内存有限，亦不落盘）
                if len(CHAT_SESSIONS) > 200:
                    for k in list(CHAT_SESSIONS)[:100]:
                        CHAT_SESSIONS.pop(k, None)
            result = sess.respond(req.get("message", ""))
            payload = {"session_id": sid, "reply": result["reply"], "done": sess.done,
                       "options": result.get("options", [])}
            if "report" in result:
                payload["report"] = json.loads(json.dumps(
                    result["report"].__dict__, ensure_ascii=False,
                    default=lambda o: o.__dict__))
            self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")
        except Exception as e:
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

    def _handle_check(self) -> None:
        try:
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            usages = [AppUsage(
                app_name=u["app_name"],
                permissions_on=u.get("permissions_on", []),
                cloud_sync=u.get("cloud_sync"),
                years_used=float(u.get("years_used", 0)),
                stores_sensitive=bool(u.get("stores_sensitive", False)),
            ) for u in req["usages"]]
            # 用户知情同意：仅当前端显式勾选"启用在线分析"且服务端已配置
            # LLM 环境变量时才调用 LLM；否则一律走本地规则引擎（零外发）。
            if req.get("consent_llm"):
                report = llm_analyze(usages)
            else:
                report = run_health_check(usages)
            body = json.dumps(report.__dict__, ensure_ascii=False, default=lambda o: o.__dict__)
            self._send(200, body.encode("utf-8"), "application/json; charset=utf-8")
        except Exception as e:  # 演示环境：错误信息直接返回便于调试
            self._send(400, json.dumps({"error": str(e)}, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

    def log_message(self, *args) -> None:
        pass  # 不记录访问日志（隐私设计的一部分）


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    print(f"数镜 Demo: http://localhost:{port}  (Ctrl+C 退出)")
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
