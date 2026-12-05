#!/usr/bin/env python3
"""极简 WebUI：查看历史测试、启动全量测试、实时查看运行状态。

- 仅标准库（http.server），无外部依赖
- CSS 仅用于表格/分页/日志等查看信息所必需的最小样式
- 监听 0.0.0.0:PORT（compose 映射到宿主机，默认局域网使用，无鉴权）
- 数据目录（默认 /app/webdata）：runs/<id>/{meta.json,run.log,aio-cn.yaml}
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.environ.get("WEB_DATA", os.path.join(ROOT, "webdata"))
RUNS = os.path.join(DATA, "runs")
PORT = int(os.environ.get("WEB_PORT", "8099"))
GH_PROXY = os.environ.get("GH_PROXY", "https://ghproxy.net")
OUTPUT = os.path.join(ROOT, "output", "aio-cn.yaml")

LOCK = threading.Lock()
STATE = {
    "running": False, "id": None, "mode": None, "started": None,
    "phase": "空闲", "detail": "", "pid": None, "exit": None,
    "nodes": 0, "chunks": 0, "chunk": 0, "tested": 0, "available": 0,
    "speed_total": 0, "speed_chunks": 0, "speed_chunk": 0, "speed_ok": 0,
    "fast": 0, "final": 0, "lines": [],
}

PHASE_RE = re.compile(r"^\[(\d)/(\d)\]\s*(.*)")
CHUNK_RE = re.compile(r"批次 (\d+)/(\d+): 实测 (\d+) 个,可用 (\d+)(?:\(累计可用 (\d+)/(\d+), (\d+)s\))?")
SPEED_RE = re.compile(r"批次 (\d+)/(\d+): 测速成功 (\d+)/(\d+)")
TOTAL_RE = re.compile(r"可达性测试: (\d+) 个节点,分 (\d+) 批")
SPEED_TOTAL_RE = re.compile(r"测速 (\d+) 个节点,分 (\d+) 批")
AVAIL_RE = re.compile(r"可达节点: (\d+)/(\d+)")
FINAL_RE = re.compile(r"AIO 已写入 (\S+): (\d+) 个可用节点")
NODES_RE = re.compile(r"去重后待测节点: (\d+)")


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def ensure_dirs():
    os.makedirs(RUNS, exist_ok=True)


def public_state():
    with LOCK:
        s = dict(STATE)
        s["lines"] = list(STATE["lines"])[-120:]
        s["elapsed"] = int(time.time() - STATE["started"]) if (STATE["running"] and STATE["started"]) else 0
        return s


def load_history():
    ensure_dirs()
    items = []
    for d in os.listdir(RUNS):
        p = os.path.join(RUNS, d, "meta.json")
        if os.path.isfile(p):
            try:
                with open(p, encoding="utf-8") as f:
                    items.append(json.load(f))
            except Exception:
                pass
    items.sort(key=lambda x: x.get("started", 0), reverse=True)
    return items


def save_meta(meta):
    d = os.path.join(RUNS, meta["id"])
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def parse_line(line):
    s = line.rstrip("\n")
    with LOCK:
        STATE["lines"].append(s)
        if len(STATE["lines"]) > 4000:
            del STATE["lines"][:2000]
        m = PHASE_RE.match(s.strip())
        if m:
            STATE["phase"] = "[%s/%s] %s" % (m.group(1), m.group(2), m.group(3))
        m = NODES_RE.search(s)
        if m:
            STATE["nodes"] = int(m.group(1))
        m = TOTAL_RE.search(s)
        if m:
            STATE["nodes"], STATE["chunks"] = int(m.group(1)), int(m.group(2))
        m = CHUNK_RE.search(s)
        if m:
            STATE["chunk"], STATE["chunks"] = int(m.group(1)), int(m.group(2))
            STATE["tested"], STATE["available"] = int(m.group(3)), int(m.group(4))
        m = AVAIL_RE.search(s)
        if m:
            STATE["available"], STATE["nodes"] = int(m.group(1)), int(m.group(2))
        m = SPEED_TOTAL_RE.search(s)
        if m:
            STATE["speed_total"], STATE["speed_chunks"] = int(m.group(1)), int(m.group(2))
        m = SPEED_RE.search(s)
        if m:
            STATE["speed_chunk"], STATE["speed_chunks"] = int(m.group(1)), int(m.group(2))
            STATE["speed_ok"] += int(m.group(3))
        m = re.search(r"高速 \(>2MB/s\) (\d+) 个", s)
        if m:
            STATE["fast"] = int(m.group(1))
        m = FINAL_RE.search(s)
        if m:
            STATE["final"] = int(m.group(2))
        if "完成:国内可用节点已生成" in s:
            STATE["phase"] = "完成"


def env_mihomo():
    for p in (os.environ.get("MIHOMO_BIN"), "/usr/local/bin/mihomo"):
        if p and os.path.isfile(p):
            return p
    return "mihomo"


def runner(rid, mode, extra):
    run_dir = os.path.join(RUNS, rid)
    os.makedirs(run_dir, exist_ok=True)
    meta = {"id": rid, "mode": mode, "args": extra, "started": time.time(),
            "started_at": now(), "status": "running", "exit": None,
            "duration": None, "summary": {}}
    save_meta(meta)

    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "scripts"),
               PYTHONUNBUFFERED="1", MIHOMO_BIN=env_mihomo())
    args = [sys.executable, "scripts/local_test_cn.py"]
    if mode == "local":
        args.append("--no-fetch")
    args += ["--cn-speed"]
    if extra.get("limit"):
        args += ["--limit", str(extra["limit"])]
    if extra.get("speed_max_nodes"):
        args += ["--speed-max-nodes", str(extra["speed_max_nodes"])]
    if extra.get("speed_concurrency"):
        args += ["--speed-concurrency", str(extra["speed_concurrency"])]
    if extra.get("chunk_size"):
        args += ["--chunk-size", str(extra["chunk_size"])]
    if mode == "full":
        env["GH_PROXY"] = GH_PROXY
    args += ["-o", OUTPUT]

    log_path = os.path.join(run_dir, "run.log")
    with open(log_path, "w", encoding="utf-8") as logf:
        with LOCK:
            STATE.update(running=True, id=rid, mode=mode, started=time.time(),
                         phase="启动中", detail=" ".join(args[2:]), pid=None, exit=None,
                         nodes=0, chunks=0, chunk=0, tested=0, available=0,
                         speed_total=0, speed_chunks=0, speed_chunk=0, speed_ok=0,
                         fast=0, final=0, lines=[])
        try:
            proc = subprocess.Popen(args, cwd=ROOT, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, bufsize=1)
            with LOCK:
                STATE["pid"] = proc.pid
            for line in proc.stdout:
                logf.write(line)
                logf.flush()
                parse_line(line)
            rc = proc.wait()
        except Exception as e:  # noqa: BLE001
            logf.write("[webui] 启动失败: %s\n" % e)
            rc = -1
        meta["exit"] = rc
        meta["duration"] = int(time.time() - meta["started"])
        with LOCK:
            meta["summary"] = {"nodes": STATE["nodes"], "available": STATE["available"],
                               "speed_ok": STATE["speed_ok"], "fast": STATE["fast"],
                               "final": STATE["final"]}
            meta["status"] = "ok" if rc == 0 else "fail"
            STATE.update(running=False, exit=rc, phase="完成" if rc == 0 else "失败",
                         last_duration=meta["duration"])
        save_meta(meta)
        if os.path.isfile(OUTPUT):
            try:
                shutil.copy2(OUTPUT, os.path.join(run_dir, "aio-cn.yaml"))
            except Exception:
                pass


def start_run(mode, extra):
    with LOCK:
        if STATE["running"]:
            return None, "已有测试在运行"
        STATE["running"] = True
    rid = datetime.now().strftime("%Y%m%d-%H%M%S")
    threading.Thread(target=runner, args=(rid, mode, extra), daemon=True).start()
    return rid, None


def esc(s):
    return html.escape(str(s))


def page(title, body, refresh=None):
    meta = '<meta http-equiv="refresh" content="%d">' % refresh if refresh else ""
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">%s"
            "<title>%s</title><style>"
            "body{font-family:monospace;margin:12px;max-width:1400px}"
            "table{border-collapse:collapse;margin:6px 0}"
            "th,td{border:1px solid #999;padding:2px 6px;text-align:left;vertical-align:top}"
            "pre{border:1px solid #999;padding:6px;overflow:auto;max-height:520px}"
            ".muted{color:#666}.ok{color:#080}.fail{color:#b00}"
            "nav a{margin-right:8px}"
            "</style></head><body><h3>%s <span class=\"muted\">| <a href=\"/\">首页</a></span></h3>"
            "%s<hr><div class=\"muted\">proxy-node WebUI · 仅局域网 · 无鉴权</div>"
            "</body></html>") % (meta, esc(title), esc(title), body)


def badge(status):
    return {"ok": "<span class=\"ok\">成功</span>", "fail": "<span class=\"fail\">失败</span>",
            "running": "<span class=\"muted\">运行中</span>"}.get(status, esc(status))


def render_index(q):
    s = public_state()
    body = ["<h4>当前状态</h4>"]
    auto = None
    if s["running"]:
        auto = 3
        body.append("<table>")
        rows = [("状态", "运行中"), ("任务", s["id"]), ("模式", s["mode"]),
                ("阶段", s["phase"]), ("已用时", "%ss" % s["elapsed"]),
                ("节点", "%s/%s 可用" % (s["available"], s["nodes"])),
                ("延迟进度", "批次 %s/%s，实测 %s" % (s["chunk"], s["chunks"], s["tested"])),
                ("测速进度", "批次 %s/%s，成功 %s/%s" % (s["speed_chunk"], s["speed_chunks"], s["speed_ok"], s["speed_total"])),
                ("PID", s["pid"])]
        for k, v in rows:
            body.append("<tr><th>%s</th><td>%s</td></tr>" % (esc(k), esc(v)))
        body.append("</table>")
        body.append("<h4>实时日志（末 120 行，3s 自动刷新）</h4><pre>%s</pre>" % esc("\n".join(s["lines"])))
        body.append("<p><a href=\"/\">刷新</a> | <a href=\"/log/%s\">完整日志</a></p>" % esc(s["id"]))
    else:
        extra = ""
        if s.get("id"):
            extra = "（上次任务 %s，耗时 %ss，退出码 %s）" % (
                esc(s["id"]), esc(s.get("last_duration")), esc(s["exit"]))
        body.append("<p class=\"muted\">空闲%s</p>" % extra)

    body.append("<h4>启动测试</h4>")
    body.append("<form method=\"post\" action=\"/start\">"
                "模式 <select name=\"mode\">"
                "<option value=\"full\">全量（ghproxy 抓取 → 清洗 → 测试）</option>"
                "<option value=\"local\">仅测试（用现有来源文件）</option></select> "
                "limit <input name=\"limit\" size=\"6\" placeholder=\"0=全部\"> "
                "测速上限 <input name=\"speed_max_nodes\" size=\"6\" placeholder=\"0=全部可达\"> "
                "测速并发 <input name=\"speed_concurrency\" size=\"4\" value=\"16\"> "
                "分块 <input name=\"chunk_size\" size=\"4\" value=\"600\"> "
                "<button>开始</button></form>")

    hist = load_history()
    status = q.get("status", [""])[0]
    mode = q.get("mode", [""])[0]
    if status:
        hist = [h for h in hist if h.get("status") == status]
    if mode:
        hist = [h for h in hist if h.get("mode") == mode]
    size = max(1, min(100, int(q.get("size", ["20"])[0] or 20)))
    pg = max(1, int(q.get("page", ["1"])[0] or 1))
    total = len(hist)
    pages = max(1, (total + size - 1) // size)
    pg = min(pg, pages)
    rows = hist[(pg - 1) * size: pg * size]

    body.append("<h4>历史测试（按时间倒序）</h4>")
    body.append("<p>筛选: <a href=\"/?status=ok\">成功</a> <a href=\"/?status=fail\">失败</a> "
                "<a href=\"/?mode=full\">全量</a> <a href=\"/?mode=local\">仅测试</a> <a href=\"/\">全部</a></p>")
    body.append("<table><tr><th>时间</th><th>模式</th><th>结果</th><th>耗时</th>"
                "<th>可达</th><th>有速度/高速</th><th>产物</th><th>操作</th></tr>")
    for h in rows:
        sm = h.get("summary") or {}
        body.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%ss</td>"
                    "<td>%s/%s</td><td>%s/%s</td><td>%s</td>"
                    "<td><a href=\"/run/%s\">详情</a> <a href=\"/log/%s\">日志</a> "
                    "<a href=\"/download/%s\">下载</a></td></tr>" % (
                        esc(h.get("started_at")), esc("全量" if h.get("mode") == "full" else "仅测试"),
                        badge(h.get("status")), esc(h.get("duration")),
                        esc(sm.get("available")), esc(sm.get("nodes")),
                        esc(sm.get("speed_ok")), esc(sm.get("fast")),
                        "aio-cn.yaml" if os.path.isfile(os.path.join(RUNS, h["id"], "aio-cn.yaml")) else "-",
                        esc(h["id"]), esc(h["id"]), esc(h["id"])))
    body.append("</table>")
    qs = {k: v[0] for k, v in q.items() if k in ("status", "mode", "size") and v}
    def link(p):
        d = dict(qs)
        d["page"] = p
        return "/?" + urllib.parse.urlencode(d)
    if pages > 1:
        nav = ('<a href="%s">上一页</a> <span class="muted">第 %d/%d 页（共 %d 条）</span> '
               '<a href="%s">下一页</a>') % (link(max(1, pg - 1)), pg, pages, total, link(min(pages, pg + 1)))
    else:
        nav = '<span class="muted">共 %d 条</span>' % total
    body.append("<nav>%s</nav>" % nav)
    return page("proxy-node 私人测速", "\n".join(body), refresh=auto)


def render_run(rid):
    p = os.path.join(RUNS, rid, "meta.json")
    if not os.path.isfile(p):
        return None
    with open(p, encoding="utf-8") as f:
        meta = json.load(f)
    sm = meta.get("summary") or {}
    rows = [("任务", meta.get("id")), ("模式", meta.get("mode")), ("状态", meta.get("status")),
            ("开始", meta.get("started_at")), ("耗时", "%ss" % meta.get("duration")),
            ("退出码", meta.get("exit")), ("参数", " ".join(meta.get("args") or [])),
            ("可达", "%s/%s" % (sm.get("available"), sm.get("nodes"))),
            ("测速成功", sm.get("speed_ok")), ("高速", sm.get("fast")), ("最终", sm.get("final"))]
    body = ["<table>"]
    for k, v in rows:
        body.append("<tr><th>%s</th><td>%s</td></tr>" % (esc(k), esc(v)))
    body.append("</table>")
    body.append("<p><a href=\"/log/%s\">完整日志（分页）</a> | <a href=\"/download/%s\">下载 aio-cn.yaml</a> | <a href=\"/\">返回</a></p>"
                % (esc(rid), esc(rid)))
    return page("任务 %s" % rid, "\n".join(body))


def render_log(rid, q):
    path = os.path.join(RUNS, rid, "run.log")
    if not os.path.isfile(path):
        return None
    with open(path, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    size = max(20, min(2000, int(q.get("size", ["200"])[0] or 200)))
    pg = max(1, int(q.get("page", ["1"])[0] or 1))
    pages = max(1, (len(lines) + size - 1) // size)
    pg = min(pg, pages)
    chunk = lines[(pg - 1) * size: pg * size]
    body = ["<p>任务 %s · 第 %d/%d 页 · 每页 %d 行 · <a href=\"/run/%s\">详情</a> <a href=\"/\">返回</a></p>"
            % (esc(rid), pg, pages, size, esc(rid))]
    body.append("<nav><a href=\"/log/%s?page=%d&size=%d\">上一页</a> "
                "<a href=\"/log/%s?page=%d&size=%d\">下一页</a></nav>"
                % (esc(rid), max(1, pg - 1), size, esc(rid), min(pages, pg + 1), size))
    body.append("<pre>%s</pre>" % esc("".join(chunk)))
    return page("日志 %s" % rid, "\n".join(body))


class Handler(BaseHTTPRequestHandler):
    server_version = "proxy-node-webui/1.0"

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path
        if path == "/":
            return self._send(200, render_index(q))
        if path == "/api/status":
            return self._send(200, json.dumps(public_state(), ensure_ascii=False),
                              "application/json; charset=utf-8")
        if path == "/api/history":
            size = max(1, min(200, int(q.get("size", ["20"])[0] or 20)))
            pg = max(1, int(q.get("page", ["1"])[0] or 1))
            hist = load_history()
            return self._send(200, json.dumps({"total": len(hist), "page": pg, "size": size,
                                               "items": hist[(pg - 1) * size: pg * size]},
                                              ensure_ascii=False), "application/json; charset=utf-8")
        m = re.match(r"^/run/([\w.-]+)$", path)
        if m:
            b = render_run(m.group(1))
            return self._send(200 if b else 404, b or "not found")
        m = re.match(r"^/log/([\w.-]+)$", path)
        if m:
            b = render_log(m.group(1), q)
            return self._send(200 if b else 404, b or "not found")
        m = re.match(r"^/download/([\w.-]+)$", path)
        if m:
            fp = os.path.join(RUNS, m.group(1), "aio-cn.yaml")
            if not os.path.isfile(fp):
                return self._send(404, "not found")
            with open(fp, "rb") as f:
                data = f.read()
            return self._send(200, data, "text/yaml; charset=utf-8",
                              {"Content-Disposition": "attachment; filename=\"%s.yaml\"" % m.group(1)})
        if path == "/start":
            return self._send(405, "use POST")
        return self._send(404, "not found")

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path != "/start":
            return self._send(404, "not found")
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace")
        form = urllib.parse.parse_qs(raw)
        mode = form.get("mode", ["local"])[0] or "local"
        if mode not in ("full", "local"):
            mode = "local"
        def num(k):
            try:
                return max(0, int(form.get(k, ["0"])[0] or 0))
            except ValueError:
                return 0
        extra = {"limit": num("limit"), "speed_max_nodes": num("speed_max_nodes"),
                 "speed_concurrency": num("speed_concurrency"), "chunk_size": num("chunk_size")}
        rid, err = start_run(mode, extra)
        if err:
            return self._send(409, page("无法启动", "<p class=\"fail\">%s</p><p><a href=\"/\">返回</a></p>" % esc(err)))
        self.send_response(303)
        self.send_header("Location", "/")
        self.end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (now(), fmt % args))


def main():
    ensure_dirs()
    # 重启后用最近一次历史填充"上次任务"信息
    hist = load_history()
    if hist:
        h = hist[0]
        with LOCK:
            STATE.update(id=h.get("id"), exit=h.get("exit"), mode=h.get("mode"),
                         last_duration=h.get("duration"),
                         phase="完成" if h.get("status") == "ok" else "失败")
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("[webui] listening on 0.0.0.0:%d data=%s" % (PORT, DATA), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
