"""Authenticated single-machine web console for the image_tile service."""
import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from threading import Lock
import time
from contextlib import closing
from collections import Counter

# Apply the upload pixel limit before OpenCV initializes its decoder.
os.environ.setdefault("OPENCV_IO_MAX_IMAGE_PIXELS", str(16 * 1024 * 1024))
import cv2
import numpy as np
from flask import Flask, Response, abort, g, jsonify, request, send_from_directory
from werkzeug.exceptions import NotFound
from werkzeug.security import check_password_hash, generate_password_hash

from control import directory, read_events, terminate_attempt
from image_job import submit_encoded
from image_store import fs, names, read
from preset_checks import DATASET, PRESETS, PRESET_SAMPLES, SAMPLES, sample
from preset_archive import read_record, runs

BROWSER = Path(__file__).resolve().parents[1] / "afanasy/browser"
STATIC = BROWSER / "image_lab"
COOKIE = "image_lab_session"


def connect():
    default = Path(os.environ["IMAGE_LAB_ROOT"]) / "web.sqlite"
    db = sqlite3.connect(os.environ.get("IMAGE_LAB_AUTH_DB", default), timeout=10)
    db.row_factory = sqlite3.Row
    return db


def initialize():
    Path(os.environ["IMAGE_LAB_ROOT"]).mkdir(parents=True,exist_ok=True,mode=0o700)
    with closing(connect()) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS users(name TEXT PRIMARY KEY, password TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('user','admin')));
            CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, name TEXT NOT NULL, expires INTEGER NOT NULL);
        """)


def account(name, password, role):
    if not re.fullmatch(r"[\w.-]{1,64}", name) or not password or role not in ("user", "admin"):
        raise ValueError("invalid account")
    initialize()
    with closing(connect()) as db, db:
        db.execute("INSERT OR REPLACE INTO users VALUES(?,?,?)",
                   (name, generate_password_hash(password, method="pbkdf2:sha256:600000"), role))
        db.execute("DELETE FROM sessions WHERE name=?", (name,))


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def manifest(key):
    if not re.fullmatch("[0-9a-f]{32}", key):
        abort(404)
    path = directory(key)
    try:
        lines = read(path, "manifest").decode().splitlines()
    except subprocess.CalledProcessError:
        abort(404)
    fields = lines[0].split()
    identity = json.loads(lines[1]) if len(lines) > 1 else {}
    width, height, side = map(int, fields[:3])
    return dict(key=key, owner=identity.get("owner"), filename=identity.get("filename") or key,
                width=width, height=height, side=side, operation=fields[3],
                priority=fields[4] if len(fields)>4 else "normal")


def encoded_image(rgb):
    ok, buf = cv2.imencode(".png", cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR))
    if not ok:
        abort(500)
    return Response(buf.tobytes(), mimetype="image/png")


def create_app():
    initialize()
    app = Flask(__name__, static_folder=None)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
    run_lock = Lock()
    queue_lock = Lock()
    queue_cache = {}
    worker_lock = Lock()
    worker_events = {}
    current_run = None
    archive = Path(os.environ["IMAGE_LAB_ROOT"]).resolve() / "preset-runs"

    def run_summary(folder):
        status = "archived"
        if current_run is not None and current_run[1] == folder:
            code = current_run[2].poll()
            status = "running" if code is None else "passed" if code == 0 else "failed"
        elif (folder / "status.json").is_file():
            status = read_record(folder / "status.json")["status"]
        return dict(id=folder.name, preset=folder.name.split("-", 1)[0], status=status,
                    updated_ms=(folder / "check.log").stat().st_mtime_ns // 1_000_000)

    def preset_status(selected=None):
        history = [run_summary(folder) for folder in runs(archive)]
        run = next((item for item in history if selected is None or item["id"] == selected), None)
        if run is None:
            return None
        folder = archive / run["id"]
        with (folder / "check.log").open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 16000))
            evidence = log.read().decode("utf-8", errors="replace")
        files = [name for name in ("result.png", "report.json", "check.log")
                 if run["status"] != "running" and (folder / name).is_file()]
        report = folder / "evidence.json"
        return dict(run, log=evidence, files=files, history=history,
                    evidence=read_record(report) if report.is_file() else None,
                    active=any(item["status"] == "running" for item in history))

    def test_records(key=None):
        pattern = f"{key}.json" if key else "*.json"
        for folder in runs(archive):
            for path in (folder / "jobs").glob(pattern):
                record = read_record(path)
                runtime = (folder / record["root"]).resolve()
                if runtime.is_relative_to(folder) and (runtime / "disk.img").is_file():
                    yield record, runtime

    def public_test_job(record):
        info = {name: value for name, value in record.items() if name != "root"}
        info["filename"] = info["filename"] or f'{info["width"]}×{info["height"]} · 作业 #{info["id"]}'
        info["trial"] = Path(record["root"]).name
        info["preset"] = record["run_id"].split("-", 1)[0]
        return info

    def job_for_session(key):
        if not re.fullmatch("[0-9a-f]{32}", key):
            abort(404)
        test = next(test_records(key), None) if g.user["role"] == "admin" else None
        if test:
            record, runtime = test
            return public_test_job(record), runtime
        job = manifest(key)
        if g.user["role"] != "admin" and job["owner"] != g.user["name"]:
            abort(404)
        return job, None

    @app.before_request
    def authorize():
        if request.host.split(":")[0] not in ("localhost","127.0.0.1"):
            abort(400)
        if request.method == "POST":
            if request.headers.get("X-Image-Lab") != "1" or request.headers.get("Origin",request.host_url.rstrip("/")) != request.host_url.rstrip("/"):
                abort(403)
        if request.path.startswith("/api/") and request.path != "/api/login":
            token = request.cookies.get(COOKIE,"")
            with closing(connect()) as db:
                g.user = db.execute("""SELECT users.name,role FROM users JOIN sessions USING(name)
                    WHERE token=? AND expires>?""",(digest(token),int(time.time()))).fetchone()
            if g.user is None:
                abort(401)

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'; form-action 'self'"
        return response

    @app.get("/")
    def page():
        return send_from_directory(STATIC, "index.html")

    @app.get("/assets/<name>")
    def assets(name):
        if name in ("common.js","tasks.js","style.css"):
            return send_from_directory(BROWSER, name)
        if name in ("console.js","console.css","timeline.js","worker_panel.js"):
            return send_from_directory(STATIC, name)
        abort(404)

    @app.post("/api/login")
    def login():
        form = request.get_json()
        with closing(connect()) as db, db:
            row = db.execute("SELECT * FROM users WHERE name=?", (form.get("name"),)).fetchone()
            if row is None or not check_password_hash(row["password"], form.get("password","")):
                abort(401)
            token = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires<=? OR token=?",
                       (int(time.time()),digest(request.cookies.get(COOKIE,""))))
            db.execute("INSERT INTO sessions VALUES(?,?,?)",(digest(token),row["name"],int(time.time())+28800))
        response = jsonify(name=row["name"], role=row["role"])
        response.set_cookie(COOKIE,token,max_age=28800,httponly=True,samesite="Strict")
        return response

    @app.get("/api/me")
    def me():
        return jsonify(dict(g.user))

    @app.post("/api/logout")
    def logout():
        with closing(connect()) as db, db:
            db.execute("DELETE FROM sessions WHERE token=?",(digest(request.cookies[COOKIE]),))
        response = jsonify(ok=True)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/api/presets")
    def presets():
        if g.user["role"] != "admin":
            abort(403)
        cards = [dict(id=key, title=title, category=category, scenario=scenario, expected=expected,
                      samples=[dict(id=index, label=SAMPLES[index][0]) for index in PRESET_SAMPLES.get(key, ())])
                 for key, (title, category, scenario, expected) in PRESETS.items()]
        return jsonify(cards=cards, samples=[label for label, _ in SAMPLES])

    @app.get("/api/presets/samples/<int:index>")
    def preset_sample(index):
        if g.user["role"] != "admin":
            abort(403)
        if index >= len(SAMPLES):
            abort(404)
        return send_from_directory(DATASET, SAMPLES[index][1])

    @app.post("/api/presets/<preset>")
    def start_preset(preset):
        nonlocal current_run
        if g.user["role"] != "admin":
            abort(403)
        if preset not in PRESETS:
            abort(404)
        with run_lock:
            if current_run is not None and current_run[2].poll() is None:
                abort(409)
            archive.mkdir(mode=0o700, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix=preset + "-", dir=archive))
            script = Path(__file__).with_name("preset_checks.py").resolve()
            with (folder / "check.log").open("wb") as log:
                process = subprocess.Popen([sys.executable, "-u", str(script), preset, str(folder.resolve())],
                                           stdout=log, stderr=subprocess.STDOUT,
                                           env=dict(os.environ, PYTHONIOENCODING="utf-8"))
            current_run = (preset, folder, process)
            return jsonify(preset_status(folder.name)), 202

    @app.get("/api/presets/run")
    def latest_preset():
        if g.user["role"] != "admin":
            abort(403)
        with run_lock:
            return jsonify(preset_status(request.args.get("id")))

    @app.get("/api/presets/run/<run_id>/<name>")
    def preset_file(run_id, name):
        if g.user["role"] != "admin":
            abort(403)
        with run_lock:
            run = preset_status(run_id)
            if run is None or name not in run["files"]:
                abort(404)
            return send_from_directory(archive / run_id, name, as_attachment=name != "result.png")

    @app.get("/api/jobs")
    def jobs():
        regular = visible_jobs()
        if g.user["role"] != "admin":
            return jsonify(regular)
        tests = []
        with run_lock:
            states = {folder.name: run_summary(folder)["status"] for folder in runs(archive)}
        for record, runtime in test_records():
            info = public_test_job(record)
            info["run_status"] = states.get(record["run_id"], "archived")
            tests.append(info)
        return jsonify(sorted(tests, key=lambda item: item["created"], reverse=True) + regular)

    def visible_jobs():
        import af
        result = []
        native_jobs = af.Cmd().getJobList()
        if native_jobs is None:
            abort(503)
        for native in native_jobs:
            match = re.fullmatch(r"Image ([0-9a-f]{32})",native.get("name",""))
            if not match:
                continue
            try:
                item = manifest(match[1])
            except NotFound:
                continue
            if g.user["role"] == "admin" or item["owner"] == g.user["name"]:
                result.append(dict(item, state=native.get("state",""), id=native["id"]))
        return sorted(result,key=lambda j:j["id"],reverse=True)

    @app.get("/api/workers")
    def workers():
        if g.user["role"] != "admin":
            abort(403)
        import afnetwork

        ok, reply = afnetwork.sendServer(json.dumps({"get": {"type": "renders"}}))
        if not ok or not reply or "renders" not in reply:
            abort(503)

        workers = []
        for render in reply["renders"]:
            name = render.get("name", "")
            if not re.fullmatch(r"image-render-\d+", name):
                continue
            online = "ONL" in render.get("state", "").split()
            worker = dict(worker=name, state="idle" if online else "offline")
            tasks = render.get("tasks", [])
            if online and tasks:
                worker["state"] = "busy"
                task = tasks[0]
                match = re.fullmatch(r"Image ([0-9a-f]{32})", task.get("job_name", ""))
                if task.get("service") == "image_tile" and match:
                    worker.update(key=match[1], tile=task["task_num"], attempt=task.get("number", 0),
                                  state="dispatched")
            workers.append(worker)

        with worker_lock:
            assigned = {worker["key"] for worker in workers if "key" in worker}
            for key in worker_events.keys() - assigned:
                del worker_events[key]
            for key in assigned:
                cursor, latest = worker_events.get(key, (0, {}))
                cursor, delta = read_events(key, cursor)
                for event in delta:
                    tile, attempt = event["tile"], event["attempt"]
                    if event["state"] == "started":
                        latest[tile] = (attempt, event["pid"])
                    elif event["state"].startswith(("exit-", "signal-")) and latest.get(tile, (None,))[0] == attempt:
                        latest[tile] = (attempt, None)
                worker_events[key] = cursor, latest
            for worker in workers:
                if "key" not in worker:
                    continue
                _, latest = worker_events[worker["key"]]
                attempt, pid = latest.get(worker["tile"], (None, None))
                if attempt == worker["attempt"]:
                    worker.update(pid=pid, state="running" if pid else "finishing")

        return jsonify(sorted(workers, key=lambda worker: int(worker["worker"].rsplit("-", 1)[1])))

    @app.get("/api/queue")
    def queue():
        if g.user["role"] != "admin":
            abort(403)
        ready = []
        scope = request.args.get("scope")
        runtime = None
        if scope:
            _, runtime = job_for_session(scope)
            if runtime is None:
                abort(404)
            active = {record["key"]: public_test_job(record) for record, location in test_records()
                      if location == runtime}
        else:
            active = {job["key"]: job for job in visible_jobs() if {"RUN", "RDY"} & set(job["state"].split())}
        with queue_lock:
            if runtime is None:
                for key in queue_cache.keys() - active.keys():
                    del queue_cache[key]
            for key, job in active.items():
                cursor, pending = queue_cache.get(key, (0, {})) if runtime is None else (0, {})
                cursor, delta = read_events(key, cursor, root=runtime)
                for event in delta:
                    if event["state"] in ("queued", "requeued"):
                        pending[event["tile"]] = event["dispatch_sequence"]
                    elif event["state"] in ("dispatched", "committed", "recovered"):
                        pending.pop(event["tile"], None)
                if runtime is None:
                    queue_cache[key] = cursor, pending
                ready.extend(dict(key=key, filename=job["filename"], priority=job["priority"], tile=tile, sequence=seq)
                             for tile, seq in pending.items())
        fifo = runtime.name.endswith("-fifo") if runtime else os.getenv("IMAGE_LAB_SCHEDULER") == "fifo"
        ready.sort(key=lambda e: (not fifo and e["priority"] != "high", e["sequence"]))
        groups = Counter(item["key"] for item in ready)
        requested = request.args.get("job")
        rows = [item for item in ready if not requested or item["key"] == requested]
        limit = 16
        offset = min(max(request.args.get("offset", 0, type=int), 0), max(0, (len(rows)-1)//limit*limit))
        return jsonify(scope="test" if runtime else "regular", total=len(ready),
                       high=sum(item["priority"] == "high" for item in ready),
                       groups=[dict(key=key, filename=active[key]["filename"], count=count)
                               for key, count in groups.items()],
                       count=len(rows), offset=offset, rows=rows[offset:offset+limit])

    @app.post("/api/jobs")
    def upload():
        upload = request.files.get("image")
        if upload is None or not upload.filename:
            abort(400)
        op,priority = request.form.get("operation","gray"), request.form.get("priority","normal")
        if op not in ("gray","invert") or priority not in ("normal","high"):
            abort(400)
        try:
            job,d = submit_encoded(upload.read(),op,priority,owner=g.user["name"], adaptive=True,
                                   filename=Path(upload.filename).name[:160],
                                   delay_ms=int(os.getenv("IMAGE_LAB_DEMO_DELAY_MS","0")))
        except (ValueError,cv2.error):
            abort(400)
        return jsonify(id=job,key=d.name),201

    @app.post("/api/jobs/demo")
    def manual_demo():
        if g.user["role"] != "admin":
            abort(403)
        job, path = submit_encoded(sample(0, 192, 192), "gray", owner=g.user["name"],
                                   filename="手动演示 · 鹦鹉.png", delay_ms=6500)
        return jsonify(id=job, key=path.name), 201

    @app.get("/api/jobs/<key>")
    def detail(key):
        job, root = job_for_session(key)
        files = names(directory(key), root=root)
        job["committed"] = sorted(int(n[5:-4]) for n in files if re.fullmatch(r"tile-\d+\.rgb",n))
        job["complete"] = "result.png" in files
        if root is not None:
            job["related"] = [public_test_job(record) for record, location in test_records()
                              if location == root and record["key"] != key]
        return jsonify(job)

    @app.get("/api/jobs/<key>/events")
    def events(key):
        _, root = job_for_session(key)
        cursor = request.args.get("cursor",0,type=int)
        if not 0 <= cursor < 2**63:
            abort(400)
        offset, records = read_events(key,cursor,root=root)
        return jsonify(cursor=offset,events=records)

    @app.get("/api/jobs/<key>/tiles/<int:tile>")
    def preview(key,tile):
        job, root = job_for_session(key)
        w,h,side = job["width"],job["height"],job["side"]
        cols=(w+side-1)//side
        x,y=(tile%cols)*side,(tile//cols)*side
        if y>=h:
            abort(404)
        try:
            payload = read(directory(key),f"tile-{tile}.rgb",root=root)
        except subprocess.CalledProcessError:
            abort(404)
        return encoded_image(np.frombuffer(payload,np.uint8).reshape(min(side,h-y),min(side,w-x),3))

    @app.get("/api/jobs/<key>/download")
    def download(key):
        _, root = job_for_session(key)
        try:
            data = read(directory(key),"result.png",root=root)
        except subprocess.CalledProcessError:
            abort(409)
        return Response(data,mimetype="image/png",
                        headers={"Content-Disposition":f'attachment; filename="{key}.png"'})

    @app.post("/api/jobs/<key>/terminate")
    def terminate(key):
        if g.user["role"] != "admin":
            abort(403)
        _, root = job_for_session(key)
        if root is not None:
            abort(409)
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not all(type(body.get(k)) is int for k in ("tile","attempt","pid")):
            abort(400)
        try:
            terminate_attempt(key,body["tile"],body["attempt"],body["pid"])
        except (ValueError,OSError,OverflowError):
            abort(409)
        return jsonify(ok=True)

    return app


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    cmds=parser.add_subparsers(dest="command",required=True)
    add=cmds.add_parser("account")
    add.add_argument("name")
    add.add_argument("--role",choices=["user","admin"],default="user")
    serve=cmds.add_parser("serve")
    serve.add_argument("--port",type=int,default=8080)
    args=parser.parse_args()
    if args.command=="account":
        account(args.name,getpass.getpass(),args.role)
    else:
        create_app().run(host="127.0.0.1",port=args.port,threaded=True)
