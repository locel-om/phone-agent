#!/usr/bin/env python3
"""phone-agent — runs on the phone (Termux) as a loop."""

import json
import os
import subprocess
import time
import traceback
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent
CMDS = REPO / "commands.json"
STATE = REPO / "state.json"
RESULTS = Path("/storage/emulated/0/Download/pally-agent")

TOPIC = "pally-om-7f3k9qz2xv"
NTFY = "https://ntfy.sh/" + TOPIC

ROOT = "/storage/emulated/0"
POLL_SECONDS = 1
MAX_ENTRIES = 80
RISH = "/data/local/tmp/rish/rish"


def sh(args, timeout=1800, env=None):
    try:
        e = dict(os.environ)
        if env:
            e.update(env)
        p = subprocess.run(args, capture_output=True, text=True, errors="replace",
                           timeout=timeout, env=e)
        return ((p.stdout or "") + (p.stderr or "")).strip()
    except Exception as ex:
        return "ERR:" + str(ex)


def fetch_commands():
    sh(["git", "-c", "core.askPass=true", "pull", "--ff-only", "origin", "main"], timeout=60)
    try:
        return json.loads(CMDS.read_text(encoding="utf-8"))
    except Exception:
        return []


def human(n):
    n = float(n or 0)
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if n < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def du_bytes(path):
    out = sh(["du", "-sk", path])
    try:
        return int(out.split()[0]) * 1024
    except Exception:
        return 0


def act_scan(args):
    root = args.get("root", ROOT)
    try:
        names = os.listdir(root)
    except Exception as e:
        return {"error": str(e), "root": root}

    rows = []
    for name in names:
        p = os.path.join(root, name)
        if os.path.isdir(p):
            rows.append({"name": name + "/", "path": p, "size": du_bytes(p), "kind": "dir"})
        else:
            try:
                rows.append({"name": name, "path": p, "size": os.path.getsize(p), "kind": "file"})
            except Exception:
                pass

    rows.sort(key=lambda r: -r["size"])
    top = rows[: int(args.get("limit", MAX_ENTRIES))]
    for r in top:
        r["human"] = human(r["size"])
    return {"root": root, "count": len(rows), "top": top}


def act_largest(args):
    root = args.get("root", ROOT)
    minimum = args.get("min_mb", 5)
    limit = int(args.get("limit", 40))
    out = sh(["find", root, "-type", "f", "-size", "+%dM" % int(minimum),
              "-printf", "%s\t%p\n"], timeout=900)
    rows = []
    for line in out.splitlines():
        if "\t" not in line:
            continue
        size, path = line.split("\t", 1)
        try:
            size_i = int(size)
        except Exception:
            continue
        rows.append({"size": size_i, "path": path, "human": human(size_i)})
    rows.sort(key=lambda r: -r["size"])
    return {"count": len(rows), "top": rows[:limit]}


def act_list_dir(args):
    root = args.get("root", ROOT)
    try:
        names = sorted(os.listdir(root))
    except Exception as e:
        return {"error": str(e), "root": root}
    items = []
    for name in names[:400]:
        p = os.path.join(root, name)
        try:
            size = du_bytes(p) if os.path.isdir(p) else os.path.getsize(p)
        except Exception:
            size = 0
        items.append({"name": name, "path": p, "size": size, "human": human(size)})
    return {"root": root, "items": items}


def act_delete(args):
    paths = args.get("paths") or []
    dry = args.get("dry_run", True)
    dry = not (dry is False or dry == "false" or dry is False)

    report = []
    for p in paths:
        p = os.path.abspath(str(p))
        if not (p == ROOT or p.startswith(ROOT + os.sep)):
            report.append({"path": p, "status": "refused: outside storage", "size": 0})
            continue
        if not os.path.exists(p):
            report.append({"path": p, "status": "missing", "size": 0})
            continue
        try:
            size = du_bytes(p) if os.path.isdir(p) else os.path.getsize(p)
        except Exception:
            size = 0
        if dry:
            report.append({"path": p, "status": "would delete", "size": size, "human": human(size)})
            continue
        try:
            if os.path.isdir(p):
                sh(["rm", "-rf", p])
            else:
                os.remove(p)
            report.append({"path": p, "status": "deleted", "size": size, "human": human(size)})
        except Exception as e:
            report.append({"path": p, "status": "error", "error": str(e), "size": 0})

    freed = sum(i.get("size", 0) for i in report if i["status"] in ("deleted", "would delete"))
    return {"dry_run": dry, "items": report, "freed": freed, "freed_human": human(freed)}


def act_adb(args):
    cmd = str(args.get("cmd") or "").strip()
    if not cmd:
        return {"error": "no cmd"}
    out = sh(["sh", RISH, "-c", cmd], timeout=120,
             env={"RISH_APPLICATION_ID": "com.termux"})
    return {"cmd": cmd, "out": out[-4000:]}


def act_ui(args):
    dump = sh(["sh", RISH, "-c",
               "uiautomator dump /data/local/tmp/ui.xml >/dev/null 2>&1; cat /data/local/tmp/ui.xml"],
              timeout=120, env={"RISH_APPLICATION_ID": "com.termux"})
    if "<hierarchy" not in dump:
        return {"error": "no dump", "out": dump[-500:]}
    import re
    out = []
    for m in re.finditer(r'(?:text|content-desc)="([^"]+)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', dump):
        label, x1, y1, x2, y2 = m.group(1), *map(int, m.groups()[1:])
        out.append({"t": label.strip(), "x": (x1 + x2) // 2, "y": (y1 + y2) // 2})
    return {"count": len(out), "items": out[:150]}


def act_shot(args):
    """Take a screenshot and upload it to the topic so Pally can see it."""
    target = RESULTS / "shot.png"
    sh(["sh", RISH, "-c", "screencap -p /sdcard/Download/pally-agent/shot.png"],
       timeout=60, env={"RISH_APPLICATION_ID": "com.termux"})
    try:
        data = target.read_bytes()
    except Exception as e:
        return {"error": "no screenshot: %s" % e}
    try:
        req = urllib.request.Request(
            NTFY, data=data, method="PUT",
            headers={"Filename": "shot.png", "X-Title": "shot"})
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
    except Exception as e:
        return {"error": "upload failed: %s" % e, "size": len(data)}
    return {"ok": True, "size": len(data)}


ACTIONS = {
    "scan": act_scan,
    "largest": act_largest,
    "list_dir": act_list_dir,
    "delete": act_delete,
    "adb": act_adb,
    "ui": act_ui,
    "shot": act_shot,
}


def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def post(rec):
    body = json.dumps(rec, ensure_ascii=False).encode("utf-8")
    for _ in range(2):
        try:
            req = urllib.request.Request(
                NTFY,
                data=body,
                headers={"Content-Type": "application/json", "Markdown": "no",
                         "X-Title": rec.get("id", "result")},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                r.read()
            return True
        except Exception:
            time.sleep(3)
    return False


def run_new_commands():
    cmds = fetch_commands()
    if not isinstance(cmds, list):
        return
    state = load(STATE, {"done": []})
    done = set(state.get("done", []))
    RESULTS.mkdir(parents=True, exist_ok=True)

    changed = False
    for c in cmds:
        cid = str(c.get("id") or "").strip()
        if not cid or cid in done:
            continue
        action = c.get("action")
        fn = ACTIONS.get(action)
        if fn is None:
            res = {"error": "unknown action: %s" % action}
        else:
            print("running", cid, action, flush=True)
            try:
                res = fn(c.get("args") or {})
            except Exception:
                res = {"error": traceback.format_exc()}

        out = {
            "id": cid,
            "action": action,
            "finished": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "result": res,
        }
        (RESULTS / (cid + ".json")).write_text(
            json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
        ok = post(out)
        print("done", cid, action, "posted" if ok else "POST FAILED", flush=True)
        done.add(cid)
        changed = True

    if changed:
        state["done"] = sorted(done)
        STATE.write_text(json.dumps(state, indent=1), encoding="utf-8")


def main():
    print("phone-agent loop. storage root:", ROOT, "topic:", TOPIC, flush=True)
    while True:
        try:
            run_new_commands()
        except KeyboardInterrupt:
            raise
        except Exception:
            traceback.print_exc()
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
