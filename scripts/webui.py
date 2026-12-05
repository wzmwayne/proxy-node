#!/usr/bin/env python3
"""常驻 WebUI：定时/手动跑国内实测，查看历史与实时状态。

- 仅标准库；CSS 仅表格/分页/日志必需
- 常驻服务：容器内调度线程按配置间隔自动跑（也可在面板手动触发）
- 监听 0.0.0.0:PORT（compose 映射，局域网使用，无鉴权）
- 数据：webdata/config.json（调度配置）、webdata/runs/<id>/{meta.json,run.log,aio-cn.yaml}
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
CONFIG = os.path.join(DATA, "config.json")
PORT = int(os.environ.get("WEB_PORT", "8099"))
GH_PROXY = os.environ.get("GH_PROXY", "https://ghproxy.net,https://gh-proxy.com")
OUTPUT = os.path.join(ROOT, "output", "aio-cn.yaml")

DEFAULT_CONFIG = {
    "enabled": False, "interval_hours": 6.0, "mode": "full",
    "limit": 0, "speed_max_nodes": 0, "speed_concurrency": 16, "chunk_size": 600,
    "next_run": None, "last_run": None, "last_status": None,
}

LOCK = threading.Lock()
CFG_LOCK = threading.Lock()
STATE = {
    "running": False, "id": None, "mode": None, "started": None,
    "phase": "空闲", "detail": "", "pid": None, "exit": None,
    "nodes": 0, "chunks": 0, "chunk": 0, "tested": 0, "available": 0,
    "speed_total": 0, "speed_chunks": 0, "speed_chunk": 0, "speed_ok": 0,
    "fast": 0, "final": 0, "lines": [], "line_no": 0, "line_base": 0,
    "last_duration": None, "proc": None, "stopping": False,
}

PHASE_RE = re.compile(r"^\[(\d)/(\d)\]\s*(.*)")
CHUNK_RE = re.compile(r"批次 (\d+)/(\d+): 实测 (\d+) 个,可用 (\d+)(?:\(累计可用 (\d+)/(\d+), (\d+)s\))?")
SPEED_RE = re.compile(r"批次 (\d+)/(\d+): Google 通过 (\d+)/(\d+)")
TOTAL_RE = re.compile(r"(?:可达性测试|Google 测试): (\d+) 个节点,分 (\d+) 批")
SPEED_TOTAL_RE = re.compile(r"L2 页面探测: (\d+) 个节点,分 (\d+) 批")
AVAIL_RE = re.compile(r"Google 通过: (\d+)/(\d+)")
FINAL_RE = re.compile(r"AIO 已写入 (\S+): (\d+) 个节点")
NODES_RE = re.compile(r"去重后待测节点: (\d+)")


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def fmt_ts(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "-"


def ensure_dirs():
    os.makedirs(RUNS, exist_ok=True)


def _load_unlocked():
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(CONFIG):
        try:
            with open(CONFIG, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def _save_unlocked(cfg):
    ensure_dirs()
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG)


def load_config():
    with CFG_LOCK:
        return _load_unlocked()


def update_config(mutator):
    """原子地读-改-写配置(避免调度线程与面板同时写导致字段互相覆盖)。"""
    with CFG_LOCK:
        cfg = _load_unlocked()
        mutator(cfg)
        _save_unlocked(cfg)
        return cfg


def public_state(since=None):
    """since=None 返回末 120 行;since=N 只返回第 N 行之后的新增行(差分日志)。

    返回字段:
      lines      新增行(或末 120 行)
      next       下一次请求应传的 since(已看到的总行数)
      reset      true 表示 since 太旧/已被裁剪,客户端应整体重绘
    """
    with LOCK:
        s = dict(STATE)
        s.pop("proc", None)
        total = STATE["line_no"]
        base = STATE["line_base"]
        all_lines = STATE["lines"]
        if since is None:
            s["lines"] = list(all_lines[-120:])
            s["reset"] = False
        else:
            try:
                since = int(since)
            except (TypeError, ValueError):
                since = total
            if since >= total:
                s["lines"] = []
                s["reset"] = False
            elif since < base:
                s["lines"] = list(all_lines[-120:])
                s["reset"] = True
            else:
                s["lines"] = list(all_lines[since - base:][-2000:])
                s["reset"] = False
        s["next"] = total
        s["line_no"] = total
        s["line_base"] = base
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
        STATE["line_no"] += 1
        if len(STATE["lines"]) > 4000:
            del STATE["lines"][:2000]
            STATE["line_base"] += 2000
        m = PHASE_RE.match(s.strip())
        if m:
            STATE["phase"] = "[%s/%s] %s" % (m.group(1), m.group(2), m.group(3))
        m = re.search(r"只做 Google 测试: (\d+) 个节点", s)
        if m:
            STATE["nodes"] = int(m.group(1))
        m = NODES_RE.search(s)
        if m:
            STATE["nodes"] = int(m.group(1))
        m = TOTAL_RE.search(s)
        if m:
            STATE["nodes"], STATE["chunks"] = int(m.group(1)), int(m.group(2))
            if "Google 测试" in s:
                STATE["speed_total"], STATE["speed_chunks"] = int(m.group(1)), int(m.group(2))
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
        m = re.search(r"低延迟\(≤(\d+)ms\) (\d+) 个", s)
        if m:
            STATE["fast"] = int(m.group(2))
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
                                    stderr=subprocess.STDOUT, text=True, bufsize=1,
                                    start_new_session=True)
            with LOCK:
                STATE["pid"] = proc.pid
                STATE["proc"] = proc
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
            stopped = STATE.get("stopping")
            meta["summary"] = {"nodes": STATE["nodes"], "available": STATE["available"],
                               "speed_ok": STATE["speed_ok"], "fast": STATE["fast"],
                               "final": STATE["final"]}
            if stopped:
                meta["status"] = "stopped"
                meta["note"] = "手动停止"
            else:
                meta["status"] = "ok" if rc == 0 else "fail"
            STATE.update(running=False, exit=rc, proc=None, stopping=False,
                         phase="已停止" if stopped else ("完成" if rc == 0 else "失败"),
                         last_duration=meta["duration"])
        save_meta(meta)
        if os.path.isfile(OUTPUT):
            try:
                shutil.copy2(OUTPUT, os.path.join(run_dir, "aio-cn.yaml"))
            except Exception:
                pass
        # 记录调度用状态(原子更新)
        def _mark(c):
            c["last_status"] = meta["status"]
            if c.get("enabled") and not c.get("next_run"):
                c["next_run"] = time.time() + float(c["interval_hours"]) * 3600
        update_config(_mark)


def start_run(mode, extra):
    with LOCK:
        if STATE["running"]:
            return None, "已有测试在运行"
        STATE["running"] = True
    rid = datetime.now().strftime("%Y%m%d-%H%M%S")
    threading.Thread(target=runner, args=(rid, mode, extra), daemon=True).start()
    return rid, None


def stop_run():
    """停止当前任务：向整个进程组发 SIGTERM，超时再 SIGKILL。"""
    import signal
    with LOCK:
        proc = STATE.get("proc")
        if not proc or proc.poll() is not None:
            return False, "当前没有运行中的任务"
        STATE["stopping"] = True
        try:
            pgid = os.getpgid(proc.pid)
        except OSError:
            pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError as e:
        return False, "发送停止信号失败: %s" % e
    for _ in range(20):
        if proc.poll() is not None:
            _advance_next()
            return True, "已停止"
        time.sleep(0.4)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass
    _advance_next()
    return True, "已强制停止"


def _advance_next():
    """手动停止后把下一次调度推后一个间隔，避免立即被调度器再次拉起。"""
    def _adv(c):
        if c.get("enabled"):
            c["next_run"] = time.time() + float(c["interval_hours"]) * 3600
    try:
        update_config(_adv)
    except Exception:
        pass


def scheduler_loop():
    """常驻调度：按配置间隔自动触发（配置持久化，读改写加锁避免与面板互相覆盖）。"""
    while True:
        time.sleep(15)
        try:
            if public_state().get("running"):
                continue
            now = time.time()
            plan = {}
            def _reserve(c):
                if not c.get("enabled"):
                    return
                nr = c.get("next_run") or 0
                if now < nr:
                    return
                plan.update(mode=c.get("mode") or "full",
                            extra={k: c.get(k, 0) for k in
                                   ("limit", "speed_max_nodes", "speed_concurrency", "chunk_size")})
                c["next_run"] = now + float(c["interval_hours"]) * 3600
                c["last_run"] = now
            cfg = update_config(_reserve)
            if not plan:
                continue
            rid, err = start_run(plan["mode"], plan["extra"])
            print("[scheduler] started %s (%s) next=%s%s" %
                  (rid, plan["mode"], fmt_ts(cfg.get("next_run")),
                   "" if not err else " err=" + err), flush=True)
        except Exception as e:  # noqa: BLE001
            print("[scheduler] error: %s" % e, flush=True)


LIVE_JS = """<script>
(function(){
  var logEl = document.getElementById('log');
  var stick = true;
  var since = logEl ? parseInt(logEl.getAttribute('data-no') || '0', 10) : 0;
  if (logEl) {
    logEl.addEventListener('scroll', function(){
      stick = (logEl.scrollTop + logEl.clientHeight) >= (logEl.scrollHeight - 8);
    });
    logEl.scrollTop = logEl.scrollHeight;
  }
  function set(k, v){
    var el = document.querySelector('[data-f="' + k + '"]');
    if (el) { el.textContent = v; }
  }
  function append(text){
    if (!logEl || !text) { return; }
    logEl.textContent = logEl.textContent ? (logEl.textContent + '\n' + text) : text;
  }
  function tick(){
    fetch('/api/status?since=' + since, {cache: 'no-store'}).then(function(r){ return r.json(); }).then(function(s){
      if (!s.running) { location.reload(); return; }
      if (logEl) {
        if (s.reset) {
          logEl.textContent = (s.lines || []).join('\n');
        } else {
          append((s.lines || []).join('\n'));
        }
        since = s.next;
        if (stick) { logEl.scrollTop = logEl.scrollHeight; }
      }
      set('phase', s.phase);
      set('elapsed', s.elapsed + 's');
      set('nodes', s.available + '/' + s.nodes + ' 可用');
      set('chunk', '批次 ' + s.chunk + '/' + s.chunks + '，实测 ' + s.tested);
      set('speed', '批次 ' + s.speed_chunk + '/' + s.speed_chunks + '，成功 ' + s.speed_ok + '/' + s.speed_total);
      set('pid', s.pid);
      setTimeout(tick, 3000);
    }).catch(function(){ setTimeout(tick, 5000); });
  }
  tick();
})();
</script>"""

SCROLL_JS = """<script>
(function(){
  var el = document.getElementById('log');
  if (el) { el.scrollTop = el.scrollHeight; }
})();
</script>"""


def esc(s):
    return html.escape(str(s))


def page(title, body, refresh=None, script=""):
    meta = '<meta http-equiv="refresh" content="%d">' % refresh if refresh else ""
    return ("<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">%s"
            "<title>%s</title><style>"
            "body{font-family:monospace;margin:12px;max-width:1400px}"
            "table{border-collapse:collapse;margin:6px 0}"
            "th,td{border:1px solid #999;padding:2px 6px;text-align:left;vertical-align:top}"
            "pre{border:1px solid #999;padding:6px;overflow:auto;max-height:520px}"
            ".muted{color:#666}.ok{color:#080}.fail{color:#b00}"
            "nav a{margin-right:8px}"
            "</style></head><body><h3>%s <span class=\"muted\">| <a href=\"/\">首页</a> | 常驻服务</span></h3>"
            "%s<hr><div class=\"muted\">proxy-node WebUI · 常驻 · 仅局域网 · 无鉴权</div>"
            "%s</body></html>") % (meta, esc(title), esc(title), body, script)


def badge(status):
    return {"ok": "<span class=\"ok\">成功</span>", "fail": "<span class=\"fail\">失败</span>",
            "stopped": "<span class=\"fail\">已停止</span>",
            "running": "<span class=\"muted\">运行中</span>"}.get(status, esc(status))


def render_index(q):
    s = public_state()
    cfg = load_config()
    body = ["<h4>当前状态</h4>"]
    auto = None
    script = ""
    if s["running"]:
        auto = None
        body.append("<table>")
        mode_txt = "全量（抓取→清洗→测试）" if s["mode"] == "full" else "不抓取（测现有文件）"
        rows = [("状态", "运行中", ""), ("任务", s["id"], ""), ("模式", mode_txt, ""),
                ("阶段", s["phase"], "phase"), ("已用时", "%ss" % s["elapsed"], "elapsed"),
                ("Google 通过", "%s/%s" % (s["available"], s["nodes"]), "nodes"),
                ("延迟进度", "批次 %s/%s，实测 %s" % (s["chunk"], s["chunks"], s["tested"]), "chunk"),
                ("Google 进度", "批次 %s/%s，通过 %s/%s" % (s["speed_chunk"], s["speed_chunks"], s["speed_ok"], s["speed_total"]), "speed"),
                ("PID", s["pid"], "pid")]
        for k, v, f in rows:
            attr = (' data-f="%s"' % f) if f else ""
            body.append("<tr><th>%s</th><td%s>%s</td></tr>" % (esc(k), attr, esc(v)))
        body.append("</table>")
        body.append("<h4>实时日志（差分更新，3s 自动刷新；已自动滚到底部）</h4>"
                    "<pre id=\"log\" data-no=\"%d\">%s</pre>"
                    "<script>(function(){var l=document.getElementById('log');"
                    "if(l){l.scrollTop=l.scrollHeight;}})();</script>"
                    % (int(s.get("line_no") or 0), esc("\n".join(s["lines"]))))
        body.append("<p><a href=\"/\">刷新</a> | <a href=\"/log/%s\">完整日志</a></p>"
                    "<form method=\"post\" action=\"/stop\" style=\"margin:4px 0\">"
                    "<button>停止任务</button></form>" % esc(s["id"]))
        script = LIVE_JS
    else:
        extra = ""
        if s.get("id"):
            extra = "（上次任务 %s，耗时 %ss，退出码 %s）" % (
                esc(s["id"]), esc(s.get("last_duration")), esc(s["exit"]))
        body.append("<p class=\"muted\">空闲%s</p>" % extra)

    # 常驻/定时
    enabled = bool(cfg.get("enabled"))
    nr = cfg.get("next_run") or 0
    next_txt = fmt_ts(nr) if nr else "-"
    if enabled and nr and nr > time.time():
        next_txt += "（%d 分钟后）" % int((nr - time.time()) / 60)
    body.append("<h4>常驻/定时</h4><table>")
    rows = [("状态", "已启用" if enabled else "已停用"),
            ("间隔", "%s 小时" % cfg.get("interval_hours")),
            ("下次运行", next_txt),
            ("上次运行", fmt_ts(cfg.get("last_run"))),
            ("上次结果", {"ok": "成功", "fail": "失败", "stopped": "已停止"}.get(
                cfg.get("last_status"), cfg.get("last_status") or "-")),
            ("调度模式", "全量（抓取→清洗→测试）" if cfg.get("mode") == "full" else "不抓取（测现有文件）")]
    for k, v in rows:
        body.append("<tr><th>%s</th><td>%s</td></tr>" % (esc(k), esc(v)))
    body.append("</table>")
    body.append("<form method=\"post\" action=\"/config\">"
                "启用 <select name=\"enabled\"><option value=\"1\"%s>是</option><option value=\"0\"%s>否</option></select> "
                "间隔(小时) <input name=\"interval_hours\" size=\"5\" value=\"%s\"> "
                "模式 <select name=\"mode\"><option value=\"full\"%s>全量（抓取最新→清洗→测试）</option><option value=\"local\"%s>不抓取（直接测现有文件）</option></select> "
                "limit <input name=\"limit\" size=\"5\" value=\"%s\"> "
                "L2 上限 <input name=\"speed_max_nodes\" size=\"5\" value=\"%s\"> "
                "测速并发 <input name=\"speed_concurrency\" size=\"4\" value=\"%s\"> "
                "分块 <input name=\"chunk_size\" size=\"4\" value=\"%s\"> "
                "<button>保存配置</button></form>"
                % (" selected" if enabled else "", "" if enabled else " selected",
                   esc(cfg.get("interval_hours")),
                   " selected" if cfg.get("mode") == "full" else "",
                   " selected" if cfg.get("mode") != "full" else "",
                   esc(cfg.get("limit", 0)), esc(cfg.get("speed_max_nodes", 0)),
                   esc(cfg.get("speed_concurrency", 16)), esc(cfg.get("chunk_size", 600))))

    body.append("<h4>立即运行一次（可改参数，不改常驻配置）</h4>"
                "<form method=\"post\" action=\"/start\">"
                "模式 <select name=\"mode\">"
                "<option value=\"full\"%s>全量（抓取最新→清洗→测试）</option>"
                "<option value=\"local\"%s>不抓取（直接测现有文件）</option></select> "
                "limit <input name=\"limit\" size=\"5\" value=\"%s\"> "
                "L2 上限 <input name=\"speed_max_nodes\" size=\"5\" value=\"%s\"> "
                "测速并发 <input name=\"speed_concurrency\" size=\"4\" value=\"%s\"> "
                "分块 <input name=\"chunk_size\" size=\"4\" value=\"%s\"> "
                "<button>立即运行一次</button></form>"
                "<p class=\"muted\">全量 = 先经 GH_PROXY 抓取各来源最新订阅并清洗，再测速；"
                "不抓取 = 跳过网络抓取，直接测 data/output 里已有文件（更快，但可能不是最新）。</p>"
                % (" selected" if cfg.get("mode") == "full" else "",
                   " selected" if cfg.get("mode") != "full" else "",
                   esc(cfg.get("limit", 0)), esc(cfg.get("speed_max_nodes", 0)),
                   esc(cfg.get("speed_concurrency", 16)), esc(cfg.get("chunk_size", 600))))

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
                "<th>Google通过</th><th>Google/低延迟</th><th>产物</th><th>操作</th></tr>")
    for h in rows:
        sm = h.get("summary") or {}
        body.append("<tr><td>%s</td><td>%s</td><td>%s</td><td>%ss</td>"
                    "<td>%s/%s</td><td>%s/%s</td><td>%s</td>"
                    "<td><a href=\"/run/%s\">详情</a> <a href=\"/log/%s\">日志</a> "
                    "<a href=\"/download/%s\">下载</a></td></tr>" % (
                        esc(h.get("started_at")), esc("全量" if h.get("mode") == "full" else "不抓取"),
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
    return page("proxy-node 私人测速", "\n".join(body), refresh=auto, script=script)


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
            ("L2 通过", sm.get("speed_ok")), ("低延迟", sm.get("fast")), ("最终", sm.get("final"))]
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
    body.append("<pre id=\"log\">%s</pre>" % esc("".join(chunk)))
    return page("日志 %s" % rid, "\n".join(body), script=SCROLL_JS)


class Handler(BaseHTTPRequestHandler):
    server_version = "proxy-node-webui/1.1"

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, loc):
        self.send_response(303)
        self.send_header("Location", loc)
        self.end_headers()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        path = u.path
        if path == "/":
            return self._send(200, render_index(q))
        if path == "/api/status":
            return self._send(200, json.dumps(public_state(q.get("since", [None])[0]),
                                              ensure_ascii=False),
                              "application/json; charset=utf-8")
        if path == "/api/config":
            return self._send(200, json.dumps(load_config(), ensure_ascii=False),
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
        return self._send(404, "not found")

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", "replace")
        form = urllib.parse.parse_qs(raw)

        if u.path == "/start":
            mode = form.get("mode", ["local"])[0] or "local"
            if mode not in ("full", "local"):
                mode = "local"
            def num(k):
                try:
                    return max(0, int(form.get(k, ["0"])[0] or 0))
                except ValueError:
                    return 0
            cfg = load_config()
            extra = {"limit": num("limit") or cfg.get("limit", 0),
                     "speed_max_nodes": num("speed_max_nodes") or cfg.get("speed_max_nodes", 0),
                     "speed_concurrency": num("speed_concurrency") or cfg.get("speed_concurrency", 16),
                     "chunk_size": num("chunk_size") or cfg.get("chunk_size", 600)}
            rid, err = start_run(mode, extra)
            if err:
                return self._send(409, page("无法启动", "<p class=\"fail\">%s</p><p><a href=\"/\">返回</a></p>" % esc(err)))
            return self._redirect("/")

        if u.path == "/stop":
            ok, msg = stop_run()
            if not ok:
                return self._send(409, page("无法停止", "<p class=\"fail\">%s</p><p><a href=\"/\">返回</a></p>" % esc(msg)))
            return self._redirect("/")

        if u.path == "/config":
            def fnum(k, cast, default):
                try:
                    return cast(form.get(k, [str(default)])[0] or default)
                except ValueError:
                    return default

            def _apply(c):
                c["enabled"] = form.get("enabled", ["0"])[0] == "1"
                c["mode"] = "full" if form.get("mode", ["full"])[0] == "full" else "local"
                c["interval_hours"] = max(0.05, fnum("interval_hours", float, 6.0))
                c["limit"] = max(0, fnum("limit", int, 0))
                c["speed_max_nodes"] = max(0, fnum("speed_max_nodes", int, 0))
                c["speed_concurrency"] = max(1, fnum("speed_concurrency", int, 16))
                c["chunk_size"] = max(100, fnum("chunk_size", int, 600))
                if c["enabled"]:
                    # 保存即按新间隔重排下一次（避免沿用旧计划）
                    c["next_run"] = time.time() + float(c["interval_hours"]) * 3600
                else:
                    c["next_run"] = None
            update_config(_apply)
            return self._redirect("/")

        return self._send(404, "not found")

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (now(), fmt % args))


def mark_interrupted():
    """服务重启时，把上次残留的 running 任务标记为中断。"""
    for h in load_history():
        if h.get("status") == "running":
            h["status"] = "fail"
            h["note"] = "服务重启中断"
            if not h.get("duration"):
                h["duration"] = int(time.time() - (h.get("started") or time.time()))
            save_meta(h)


def main():
    ensure_dirs()
    mark_interrupted()
    cfg = load_config()
    if cfg.get("enabled") and not cfg.get("next_run"):
        cfg["next_run"] = time.time() + float(cfg.get("interval_hours", 6)) * 3600
        save_config(cfg)
    hist = load_history()
    if hist:
        h = hist[0]
        with LOCK:
            STATE.update(id=h.get("id"), exit=h.get("exit"), mode=h.get("mode"),
                         last_duration=h.get("duration"),
                         phase="完成" if h.get("status") == "ok" else "失败")
    threading.Thread(target=scheduler_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("[webui] listening on 0.0.0.0:%d data=%s" % (PORT, DATA), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
