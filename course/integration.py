"""Isolated Linux acceptance run against built afserver / afrender binaries."""
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

from image_store import read, names, fs
from submit import submit
from control import read_events, terminate_attempt

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "course-runtime"
runtime = None
processes = []


def until(description, check, timeout=100):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(0.1)
    raise RuntimeError("timeout: " + description)


def launch(binary, name, directory=None):
    path = shutil.which(binary)
    if not path:
        raise RuntimeError("missing " + binary)
    with ((directory or runtime) / (name+".log")).open("a") as log:
        process = subprocess.Popen([path], env=dict(os.environ, AF_HOSTNAME=name),
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    processes.append(process)


def events(directory):
    file = directory / "events.tsv"
    if not file.exists():
        return []
    return [[str(e[name]) for name in ("time_ms", "tile", "attempt", "state", "pid", "dispatch_sequence")]
            for e in read_events(directory.name, root=directory.parent)[1]]


def start(directory=None, *, workers=4, image_blocks=2048):
    directory = directory or runtime
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = directory / "config.json"
    if config.exists():
        port = json.loads(config.read_text())["cgru_config"]["af_serverport"]
    config.write_text(json.dumps({"cgru_config": {"af_servername": "127.0.0.1",
                      "af_serverport": port, "af_store_folder": str(directory / "server"),
                      "af_render_nice": 0}}))
    (directory/"home").mkdir(exist_ok=True)
    paths = [str(ROOT/"afanasy/python"), str(ROOT/"lib/python")]
    sys.path[:0] = [p for p in paths if p not in sys.path]
    os.environ.update(CGRU_LOCATION=str(ROOT), AF_ROOT=str(ROOT/"afanasy"),
                      HOME=str(directory/"home"), CGRU_CUSTOM_CONFIG=str(config),
                      IMAGE_LAB_ROOT=str(directory), PYTHONPATH=os.pathsep.join(paths))
    fs("init", image_blocks)
    import afnetwork
    # Its Python config is cached even when the next trial uses a new directory/port.
    afnetwork.cgruconfig.VARS.update(af_servername="127.0.0.1", af_serverport=port)
    def request(data):
        ok, reply = afnetwork.sendServer(json.dumps(data))
        return (reply or {}) if ok else {}
    launch("afserver", "image-manager", directory)
    def listening():
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            return False
    until("server socket ready", listening)
    until("server ready", lambda: request({"get":{"type":"pools"}}).get("pools"))
    # Limit the entire render (including across jobs) to one calculation.
    from console_cluster import configure_pool
    configure_pool(request)
    for n in range(workers):
        launch("afrender", f"image-render-{n}", directory)
    until(f"{workers} registered renders", lambda: len(request({"get":{"type":"renders"}}).get("renders",[])) == workers)


def check_full_image(done, report=print, *, pixels=None, filename=None):
    import af

    pixels = bytes(64*64*3) if pixels is None else pixels
    job, directory = submit(pixels, 64, 64, "invert", delay_ms=3500, filename=filename)
    until("ENOSPC test worker started", lambda: any(e[3]=="started" for e in events(directory)))
    fs("put", "/filler", data=bytes((int(fs("free"))-1)*4092))
    try:
        until("failed stage", lambda: any(e[3]=="failed" for e in events(directory)))
        assert not {"tile-0.rgb", "result.png"}.intersection(names(directory))
        assert not any(e[3]=="committed" for e in events(directory))
        assert "DON" not in af.Cmd().getJobList(ids=[job])[0]["state"]
        report("PASS ENOSPC: no formal tile, no completion")
    finally:
        fs("rm", "/filler")
    until("retry after freeing blocks", lambda: done(job))
    assert read(directory, "tile-0.rgb") == bytes(255-value for value in pixels)
    assert sum(e[3]=="committed" for e in events(directory)) == 1
    return job, directory


def run():
    os.environ["IMAGE_LAB_SCHEDULER"] = "priority"
    def done(job):
        import af
        state = af.Cmd().getJobList(ids=[job]) or []
        if state and "ERR" in state[0].get("state",""):
            raise RuntimeError("job error: " + str(state))
        return state and "DON" in state[0].get("state","")
    if os.environ.get("IMAGE_LAB_SCHEDULER_TEST") == "1":
        from scheduling_benchmark import check_schedulers
        check_schedulers(runtime, start, shutdown, until, done)
        return

    start()
    import af
    job, single = submit(bytes([20,40,80]),1,1,"gray")
    until("single tile committed", lambda: done(job))
    reference = (77*20+150*40+29*80+128)//256
    assert read(single,"tile-0.rgb") == bytes([reference])*3
    print("PASS single tile", job, events(single))
    pixels = bytes(range(27))
    normal, low_dir = submit(pixels,9,1,"invert",side=1,delay_ms=12000)
    first = until("four simultaneous PIDs", lambda: events(low_dir) if
                  len([e for e in events(low_dir) if e[3]=="started"])>=4 else [])
    starts = [e for e in first if e[3]=="started"]
    assert len({r[4] for r in starts}) == 4
    high, hi_dir = submit(bytes(range(6)),2,1,"invert","high",side=1)
    victim = starts[0]
    # Only terminate a live calculation of this test job.
    pid = int(victim[4])
    assert Path(f"/proc/{pid}/exe").resolve().name == "af-image-worker"
    assert ("IMAGE_JOB_KEY="+low_dir.name).encode() in Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    os.kill(pid, signal.SIGKILL)
    until("high job", lambda: done(high))
    until("normal job with retry", lambda: done(normal), 160)
    logs = events(low_dir)
    # Dispatch sequence is assigned by the server; process start order may differ.
    sequence = [(d.name,int(r[1]),int(r[2]),int(r[5])) for d in (low_dir,hi_dir)
                for r in events(d) if r[3]=="dispatched"]
    sequence.sort(key=lambda row:row[3])
    assert [(d,t) for d,t,a,s in sequence[4:6]] == [(hi_dir.name,0),(hi_dir.name,1)], sequence
    assert [t for d,t,a,s in sequence if d==low_dir.name and a==1] == list(range(9)), sequence
    assert any(r[1]==victim[1] and r[2]=="2" and r[3]=="started" and r[4]!=victim[4] for r in logs)
    assert sum(n.startswith("tile-") and n.endswith(".rgb") for n in names(low_dir)) == 9
    assert b"".join(read(low_dir,f"tile-{t}.rgb") for t in range(9)) == bytes(255-p for p in pixels)
    assert any(r[1:4] == [victim[1],"1","requeued"] for r in logs)
    assert any(r[1:5] == [victim[1],"1","signal-9",str(pid)] for r in logs)
    assert len([r for r in logs if r[3]=="committed"]) == 9
    cursor, records = read_events(low_dir.name)
    assert len(records) == len(logs) and read_events(low_dir.name, cursor) == (cursor, [])
    print("PASS four PIDs:", [r[4] for r in starts], "killed:", pid, "dispatch:", sequence)


    admin_job, admin_dir = submit(bytes([1,2,3]),1,1,"invert",delay_ms=4000)
    active = until("admin target started", lambda: next((e for e in events(admin_dir) if e[3]=="started"), None))
    admin_pid = int(active[4])
    try:
        terminate_attempt(admin_dir.name, 0, 2, admin_pid)
    except ValueError:
        pass
    else:
        raise AssertionError("stale admin request was accepted")
    terminate_attempt(admin_dir.name, 0, 1, admin_pid)
    until("admin recovery", lambda: done(admin_job))
    assert read(admin_dir,"tile-0.rgb") == bytes([254,253,252])
    print("PASS admin termination", events(admin_dir))
    from image_acceptance import check_images
    completed = check_images(runtime, until, done)
    check_full_image(done)
    print("PASS ENOSPC: no formal tile, no completion, successful retry after freeing space")

    import hashlib
    from image_job import export_png
    # A completed pre-inode job can be migrated, including its uneven final block.
    legacy = runtime/("e"*32)
    legacy.mkdir()
    (legacy/"manifest").write_text("3 1 2 invert")
    (legacy/"source.rgb").write_bytes(bytes(range(9)))
    (legacy/"tile-0.rgb").write_bytes(bytes(255-x for x in range(6)))
    (legacy/"tile-1.rgb").write_bytes(bytes(255-x for x in range(6,9)))
    import cv2
    recovered = export_png(legacy, runtime/"legacy.png")
    assert cv2.imread(str(recovered))[:,:,::-1].tobytes() == bytes(255-x for x in range(9))
    print("PASS completed legacy job migration")
    expected = {job: hashlib.sha256(path.read_bytes()).hexdigest() for job, _, path in completed}
    active_job, active_dir = submit(bytes(range(18)), 6, 1, "invert", side=1, delay_ms=8000)
    until("four commits", lambda: all(f"tile-{i}.rgb" in names(active_dir) for i in range(4)))
    until("second batch running", lambda: any(e[3]=="started" and int(e[1])>=4 for e in events(active_dir)))
    assert not done(active_job)
    backup = runtime/"online-backup.img"
    fs("backup", backup)
    assert not done(active_job)
    isolated = runtime/"image-only"
    isolated.mkdir()
    fs("restore", backup, isolated)
    restored_env = dict(os.environ, IMAGE_LAB_ROOT=str(isolated))

    def restored_fs(*args):
        return subprocess.check_output(["af-image-fs", *args], env=restored_env)

    restored_dirs = set(restored_fs("list","/").decode().splitlines())
    assert active_dir.name in restored_dirs
    active_files = set(restored_fs("list","/"+active_dir.name).decode().splitlines())
    assert {"manifest","source.rgb",*(f"tile-{i}.rgb" for i in range(4))} <= active_files
    assert not {"tile-4.rgb","tile-5.rgb","result.png"} & active_files
    for job, directory, _ in completed:
        assert directory.name in restored_dirs
        files = set(restored_fs("list","/"+directory.name).decode().splitlines())
        assert {"manifest","source.rgb","result.png",*(f"tile-{i}.rgb" for i in range(9))} <= files
        assert {"original.png","original.jpg"} & files
        for name in files:
            assert restored_fs("read",f"/{directory.name}/{name}") == read(directory,name)
        result = restored_fs("read",f"/{directory.name}/result.png")
        assert hashlib.sha256(result).hexdigest()==expected[job]
    duplicate = subprocess.run(["af-image-fs","restore",str(backup),str(isolated)], capture_output=True)
    assert duplicate.returncode != 0
    until("live job completed after online backup", lambda: done(active_job))
    assert "result.png" in names(active_dir)
    assert "result.png" not in restored_fs("list","/"+active_dir.name).decode().splitlines()
    print("PASS online backup: running job checkpoint 4/6, four restored directories and PNG SHA-256:",
          expected)
    shutdown()
    start()
    for job, directory, path in completed:
        until("restored job visible", lambda: done(job))
        assert set(p.name for p in directory.iterdir()) <= {"events.tsv"}
        restored = export_png(directory, runtime/("reopened-"+path.name))
        assert hashlib.sha256(restored.read_bytes()).hexdigest()==expected[job]
    print("PASS graceful server restart: four matching PNG hashes exported from disk.img")
    if os.environ.get("IMAGE_LAB_BROWSER_TEST") == "1":
        from web_acceptance import check_console
        check_console(runtime, until)

    if os.environ.get("IMAGE_LAB_CRASH_TEST") == "1":
        from crash_acceptance import check_crashes
        check_crashes(runtime, start, shutdown, launch, processes, events, until, done)

    if os.environ.get("IMAGE_LAB_CACHE_TEST") == "1":
        # Restart every participant so the server, renders, workers and CLI inherit
        # the same capacity. Re-submit the images; reading old outputs tests less.
        baseline = {path.name: expected[job] for job, _, path in completed}
        for capacity in (0, 1, 2, 4):
            shutdown()
            os.environ["IMAGE_LAB_CACHE_BLOCKS"] = str(capacity)
            start()
            evidence = runtime / f"cache-{capacity}"
            evidence.mkdir()
            results = check_images(evidence, until, done)
            hashes = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for _, _, path in results}
            assert hashes == baseline, (capacity, hashes, baseline)
            print(f"PASS cache capacity {capacity}: four pixel references and four baseline PNG hashes")

def shutdown():
    for proc in reversed(processes):
        if proc.poll() is None:
            os.killpg(proc.pid,signal.SIGTERM)
    for proc in processes:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid,signal.SIGKILL)
            proc.wait()
    processes.clear()


def main():
    global runtime
    OUT.mkdir(exist_ok=True)
    runtime = Path(tempfile.mkdtemp(prefix="integration-", dir=OUT))
    try:
        run()
    finally:
        shutdown()
        for path in runtime.glob("*.log"):
            print(path.name, path.read_text(errors="replace")[-3500:])


if __name__ == "__main__":
    main()
