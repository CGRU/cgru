"""One-click course checks, each run in its own native cluster and disk image."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import tempfile

import cv2
import numpy as np

from control import read_events, terminate_attempt
from image_acceptance import serial_reference
from image_job import submit_encoded
from image_store import read
from integration import check_full_image, shutdown, start, until
from preset_archive import write_record


SAMPLES = (
    ("彩色鹦鹉", "kodim23.png"),
    ("灯塔", "kodim19.png"),
    ("标尺与细线", "sipi-ruler.512.png"),
    ("赛车", "kodim05.png"),
    ("花窗", "kodim07.png"),
)
DATASET = Path(__file__).resolve().parents[1] / "dataset"
PRESET_SAMPLES = {"images": (0, 2, 4), "priority": (3, 0, 1), "recovery": (0,), "sessions": (0, 1)}

PRESETS = {
    "images": ("图片分块与像素校验", "课程要求",
               "先看 384×256 鹦鹉图的 6×4 分块，再用标尺和花窗检查半宽、窄边及单像素。",
               "对比整图计算结果，像素差应为 0，同时核对边缘块尺寸。"),
    "priority": ("四进程与优先级", "课程要求",
                 "赛车图切成 5×3。等四个 PID 同时计算，再提交鹦鹉和灯塔两个高优先级单块作业。",
                 "已运行的普通块继续执行。下两个空位按入队顺序派给高优先级作业。"),
    "recovery": ("终止一个进程并重派", "课程要求",
                 "鹦鹉图切成 3×3。分别通过管理员接口和 Linux 信号，各终止一个计算 PID。",
                 "其他块继续运行。受影响的块重新入队，换 PID 后只提交一次，整张图最终完成。"),
    "storage": ("镜像满盘与重启导出", "课程要求 · B",
                "用 64×64 棋盘格测试独立镜像满盘、释放空间后的重试，以及正常重启导出。",
                "满盘时不增加完成数。腾出空间后提交成功，重启导出的 PNG 与重启前一致。"),
    "sessions": ("双客户端并发与权限", "课程要求",
                 "两个普通账号同时提交鹦鹉与灯塔，测试错误文件拒绝和跨账号访问。",
                 "错误输入不创建作业，两个有效作业都完成，普通账号只能查询和下载自己的作业。"),
    "load": ("1 / 2 / 4 执行端负载对照", "补充实验",
             "对同一批 20 个图块、4 个作业，用 1、2、4 个执行端分别跑 FIFO 和优先级，各跑一轮。",
             "关闭演示延时，报告整批时间、吞吐和高优先级首派等待，自动核对成品。"),
}


def require(condition, description):
    if not condition:
        raise RuntimeError(description)


def sample(index, width, height, suffix=".png"):
    source = cv2.imread(str(DATASET / SAMPLES[index][1]), cv2.IMREAD_COLOR)
    require(source is not None, "无法读取仓库样图")
    h, w = source.shape[:2]
    crop_w, crop_h = min(w, max(1, h*width//height)), min(h, max(1, w*height//width))
    x, y = (w-crop_w)//2, (h-crop_h)//2
    raster = cv2.resize(source[y:y+crop_h, x:x+crop_w], (width, height), interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(suffix, raster)
    require(ok, "样图编码失败")
    return data.tobytes()


def done(job):
    import af

    return any(item["id"] == job and "DON" in item.get("state", "").split()
               for item in af.Cmd().getJobList(ids=[job]) or [])


def records(directory, state):
    return [e for e in read_events(directory.name)[1] if e["state"] == state]


def publish(output, columns, rows):
    write_record(output / "evidence.json", dict(columns=columns, rows=rows))


def finished(job, directory, encoded, operation, width, height):
    until("等待作业完成", lambda: done(job))
    count = ((width + 63) // 64) * ((height + 63) // 64)
    commits = Counter(e["tile"] for e in records(directory, "committed"))
    require(commits == Counter(range(count)), "正式图块缺失或有图块被重复提交")
    result = read(directory, "result.png")
    decoded = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_COLOR)
    actual = cv2.imdecode(np.frombuffer(result, np.uint8), cv2.IMREAD_UNCHANGED)
    require(np.array_equal(actual, serial_reference(decoded, operation)), "逐像素校验失败")
    return result


def images(runtime, output):
    start(runtime)
    evidence = []
    for index, width, height, suffix, op, label in (
        (0, 384, 256, ".png", "gray", "鹦鹉 · 等大分块"),
        (2, 160, 160, ".png", "invert", "标尺 · 可见边缘"),
        (4, 65, 63, ".jpg", "invert", "花窗 · 1 像素窄边"),
        (2, 1, 1, ".png", "invert", "单像素"),
    ):
        encoded = sample(index, width, height, suffix)
        job, directory = submit_encoded(encoded, op, delay_ms=900, filename=label)
        result = finished(job, directory, encoded, op, width, height)
        cols, rows = (width+63)//64, (height+63)//64
        edge_w, edge_h = (width-1)%64+1, (height-1)%64+1
        boundary = {r*cols+cols-1 for r in range(rows)} | {(rows-1)*cols+c for c in range(cols)}
        for tile in boundary:
            w = min(64, width-(tile%cols)*64)
            h = min(64, height-(tile//cols)*64)
            require(len(read(directory, f"tile-{tile}.rgb")) == w*h*3, f"边缘图块 {tile} 尺寸不符")
        evidence.append(dict(cells=[label, f"{width}×{height} {suffix[1:].upper()}",
                                    f"{cols} 列 × {rows} 行", f"{edge_w}×{edge_h}", "0"],
                             job=directory.name, tile=cols*rows-1))
        publish(output, ["样图", "尺寸与格式", "分块", "右下块", "差异像素"], evidence)
        print(f"{width}×{height} {suffix[1:].upper()} · {'灰度' if op == 'gray' else '反色'}"
              f" · {cols*rows} 块，末块 {edge_w}×{edge_h} · 0 个像素差异")
        if op == "gray":
            (output / "result.png").write_bytes(result)


def four_active(directory):
    active = {}
    for event in read_events(directory.name)[1]:
        identity = event["tile"], event["attempt"]
        if event["state"] == "started":
            active[identity] = event
        elif event["state"].startswith(("exit-", "signal-")):
            active.pop(identity, None)
    return list(active.values()) if len({e["pid"] for e in active.values()}) == 4 else None


def priority(runtime, output):
    start(runtime)
    encoded = sample(3, 320, 192)
    normal, directory = submit_encoded(encoded, "gray", delay_ms=4000, filename="普通 · 赛车")
    initial = until("四个 PID 同时计算普通作业", lambda: four_active(directory), 25)
    print("普通作业同时运行的四个 PID：" + "、".join(str(e["pid"]) for e in initial))
    singles = [sample(i, 64, 64) for i in (0, 1)]
    high = [submit_encoded(data, "invert", "high", filename=name)
            for data, name in zip(singles, ("高优 1 · 鹦鹉", "高优 2 · 灯塔"))]
    for (job, path), data in zip(high, singles):
        finished(job, path, data, "invert", 64, 64)
    finished(normal, directory, encoded, "gray", 320, 192)
    group = sorted((e["dispatch_sequence"], label, e["tile"], e["worker"], path.name)
                   for label, path in zip(("普通", "高一", "高二"), [directory, *(item[1] for item in high)])
                   for e in records(path, "dispatched"))
    require([row[1] for row in group[:6]] == ["普通"]*4 + ["高一", "高二"], "实际派发顺序不符")
    require([row[2] for row in group if row[1] == "普通"] == list(range(15)), "普通队列的派发顺序不符")
    require(len(records(directory, "exit-0")) == 15 and not records(directory, "requeued"),
            "普通块未正常退出或发生了重派")
    publish(output, ["实际派发序号", "作业优先级", "图块", "执行端"],
            [dict(cells=[seq, label, tile, worker or "旧日志"], job=key, tile=tile)
             for seq, label, tile, worker, key in group[:6]])
    print("前六次派发：" + " → ".join(f"{label}块 {tile}" for _, label, tile, _, _ in group[:6]))
    print("普通块未被抢占，同级按入队顺序。三张成品均与串行参考一致。")


def session_clients(app, *accounts):
    from web import account

    password = secrets.token_urlsafe(20)
    clients = []
    for name, role in accounts:
        account(name, password, role)
        client = app.test_client()
        response = client.post("/api/login", json={"name": name, "password": password},
                               headers={"X-Image-Lab": "1"})
        require(response.status_code == 200, "测试会话登录失败")
        clients.append(client)
    return clients


def recovery(runtime, output):
    from web import create_app

    start(runtime)
    manager, = session_clients(create_app(), ("manager", "admin"))
    encoded = sample(0, 192, 192)
    evidence = []
    for method, expected_signal in (("管理员接口", signal.SIGTERM), ("Linux 信号", signal.SIGKILL)):
        job, directory = submit_encoded(encoded, "invert", delay_ms=3000, filename=f"{method}故障重派")
        active = until("四个 PID 同时计算", lambda: four_active(directory), 25)
        target = active[0]
        tile, attempt, pid = (target[field] for field in ("tile", "attempt", "pid"))
        if method == "管理员接口":
            response = manager.post(f"/api/jobs/{directory.name}/terminate",
                                    json=dict(tile=tile, attempt=attempt, pid=pid),
                                    headers={"X-Image-Lab": "1"})
            require(response.status_code == 200, f"终止接口返回 {response.status_code}")
        else:
            terminate_attempt(directory.name, tile, attempt, pid, signum=expected_signal)
        print(f"{method} · 已发送终止信号给 PID {pid}（图块 {tile}，第 {attempt} 次）")
        result = finished(job, directory, encoded, "invert", 192, 192)
        exits = records(directory, f"signal-{int(expected_signal)}")
        requeued = records(directory, "requeued")
        new = [e for e in records(directory, "started") if e["tile"] == tile and e["attempt"] > attempt]
        require(any(e["pid"] == pid for e in exits) and [e["tile"] for e in requeued] == [tile]
                and len(new) == 1 and new[0]["pid"] != pid, "终止与重派事件不符")
        unaffected = {e["tile"] for e in active[1:]}
        require(unaffected <= {e["tile"] for e in records(directory, "committed") if e["attempt"] == 1},
                "其他计算进程的图块没有在首次尝试中提交")
        exited = next(e for e in exits if e["pid"] == pid)
        evidence.append(dict(cells=[method, tile, f"{pid} → {new[0]['pid']}",
                                    f"{new[0]['time_ms']-exited['time_ms']} ms", "1 次"],
                             job=directory.name, tile=tile, focus=True))
        publish(output, ["触发方式", "重派图块", "旧 PID → 新 PID", "退出至接手", "正式提交"], evidence)
        print(f"PID {pid} 退出 → 图块 {tile} 重新入队 → PID {new[0]['pid']} 接手 → 只提交 1 次")
        (output / "result.png").write_bytes(result)


def storage(runtime, output):
    start(runtime, image_blocks=128)
    y, x = np.indices((64, 64))
    checker = (((x//8 + y//8) % 2)*255).astype(np.uint8)
    pixels = np.repeat(checker[:, :, None], 3, axis=2).tobytes()
    evidence = []

    def full(_):
        evidence.append(dict(cells=["空间不足", "0 / 1", "成品未发布"]))
        publish(output, ["阶段", "已提交图块", "观察结果"], evidence)
        print("镜像满时已提交 0 块，成品未发布。")

    print("正在独立小镜像中保留一个空闲块，等待计算进程返回。")
    job, directory = check_full_image(done, full, pixels=pixels, filename="棋盘格 · 满盘与重启")
    result = read(directory, "result.png")
    actual = cv2.imdecode(np.frombuffer(result, np.uint8), cv2.IMREAD_GRAYSCALE)
    require(np.array_equal(actual, 255-checker), "棋盘格成品像素不符")
    print("释放空间后提交 1 块并生成 PNG，正在正常关闭并重启。")
    shutdown()
    start(runtime, image_blocks=128)
    until("重启后找回作业", lambda: done(job))
    require(read(directory, "result.png") == result, "重启导出的 PNG 内容不同")
    evidence.extend([dict(cells=["释放空间后重试", "1 / 1", "棋盘格反色完成"], job=directory.name),
                     dict(cells=["正常重启后导出", "1 / 1", "两次 PNG 逐字节一致"], job=directory.name)])
    publish(output, ["阶段", "已提交图块", "观察结果"], evidence)
    (output / "result.png").write_bytes(result)
    print("已从重开的镜像导出同一份 PNG，文件逐字节一致。")


def sessions(runtime, output):
    from web import create_app

    start(runtime)
    alice, bob, manager = session_clients(create_app(), ("alice", "user"), ("bob", "user"), ("manager", "admin"))
    fixtures = [("鹦鹉.png", 192, 128, sample(0, 192, 128)),
                ("灯塔.png", 128, 192, sample(1, 128, 192))]

    def post_image(client, encoded, name):
        return client.post("/api/jobs", data={"image": (io.BytesIO(encoded), name), "operation": "invert"},
                           headers={"X-Image-Lab": "1"})

    require(post_image(alice, b"not an image", "无效文件.png").status_code == 400 and alice.get("/api/jobs").json == [],
            "无效图片未被拒绝或留下了作业")
    print("无效文件被拒绝，作业列表没有残留。")

    def upload(client, fixture):
        name, _, _, encoded = fixture
        response = post_image(client, encoded, name)
        require(response.status_code == 201, f"提交失败，HTTP {response.status_code}")
        return response.json

    with ThreadPoolExecutor(max_workers=2) as pool:
        submissions = list(pool.map(upload, (alice, bob), fixtures))
    print("两个普通账号已通过独立会话提交作业。")
    evidence = [dict(cells=["alice", "无效文件", "拒绝提交", "HTTP 400 · 作业列表为空"])]
    for index, client in enumerate((alice, bob)):
        own, other = submissions[index], submissions[1 - index]
        require({e["key"] for e in client.get("/api/jobs").json} == {own["key"]}, "作业列表归属错误")
        require(client.get("/api/queue").status_code == 403, "普通账号可以读取管理队列")
        require(client.post(f"/api/jobs/{own['key']}/terminate", json={},
                            headers={"X-Image-Lab": "1"}).status_code == 403, "普通账号可以调用终止接口")
        for suffix in ("", "/events", "/tiles/0", "/download"):
            require(client.get(f"/api/jobs/{other['key']}{suffix}").status_code == 404, "跨账号读取未被拒绝")
        name, width, height, encoded = fixtures[index]
        result = finished(own["id"], runtime / own["key"], encoded, "invert", width, height)
        response = client.get(f"/api/jobs/{own['key']}/download")
        require(response.status_code == 200 and response.data == result, "本人下载结果不正确")
        evidence.append(dict(cells=[("alice", "bob")[index], name, "本人可下载", "跨账号访问 HTTP 404"],
                             job=own["key"]))
    require({e["key"] for e in manager.get("/api/jobs").json} == {job["key"] for job in submissions},
            "管理员未看到两个作业")
    evidence.append(dict(cells=["manager", "两个作业", "均可查看", "作业总数 2"]))
    publish(output, ["会话", "验证对象", "结果", "实际证据"], evidence)
    print("两个账号均可下载自己的正确成品，跨账号读取被拒绝，管理员可查看两个作业。")


def load(runtime, output):
    from types import SimpleNamespace
    from workload_benchmark import Job, make_inputs, run_trial

    jobs = [Job(256, 256), Job(128, 64), Job(64, 64, "high", 2500), Job(64, 64, "high", 2500)]
    inputs = make_inputs(runtime, {"mixed": jobs})
    reports = []
    evidence = []
    for workers in (1, 2, 4):
        args = SimpleNamespace(workers=workers, image_blocks=16384, side=64, timeout=90, window_ms=5000)
        policies = ("priority", "fifo") if workers == 2 else ("fifo", "priority")
        for policy in policies:
            print(f"正在测量 {workers} 执行端 · {policy}")
            directory = runtime / f"{workers}-{policy}"
            directory.mkdir()
            report = run_trial(args, directory, jobs, inputs, policy)
            reports.append(dict(report, workers=workers))
            (output / "report.json").write_text(json.dumps(reports, indent=2), encoding="utf-8")
            stats = report["summary"]
            wait = stats["by_priority"]["high"]["first_dispatch_wait_ms"]["median"]
            throughput = stats["jobs_per_second"]
            elapsed = stats["batch_makespan_ms"]
            evidence.append(dict(cells=[workers, "FIFO" if policy == "fifo" else "优先级",
                                        f"{elapsed/1000:.2f} 秒" if elapsed is not None else "—",
                                        f"{wait/1000:.2f} 秒" if wait is not None else "—",
                                        f"{throughput:.2f} 作业/秒" if throughput is not None else "—",
                                        "通过" if report["ok"] else "未通过"],
                                 job=next((item.get("job_key") for item in report["jobs"] if item.get("job_key")), None)))
            publish(output, ["执行端", "策略", "整批用时", "高优首派中位数", "吞吐", "校验"], evidence)
            if not report["ok"]:
                states = "、".join(row["status"] for row in report["jobs"])
                detail = report.get("error") or f"作业状态 {states}，同级派发顺序错误 {report['per_job_fifo_violations']} 处"
                print(f"{workers} 执行端 · {policy} 未通过：{detail}。继续下一组。")
                continue
            print(f"  整批 {stats['batch_makespan_ms']} ms · {stats['jobs_per_second']:.2f} 作业/秒"
                  f" · 高优先级首派等待中位数 {wait} ms")
    eligible = sum(report["ok"] for report in reports)
    require(eligible == len(reports), f"六组中通过 {eligible} 组。完整结果见 JSON。")
    print("六组均通过逐像素校验。每组一轮，结果适合初步对照。")


CHECKS = dict(images=images, priority=priority, recovery=recovery, storage=storage, sessions=sessions, load=load)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("preset", choices=CHECKS)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)

    def interrupted(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    socket.setdefaulttimeout(5)
    os.environ.pop("IMAGE_LAB_AUTH_DB", None)
    os.environ["IMAGE_LAB_SCHEDULER"] = "priority"
    os.environ["IMAGE_LAB_DEMO_DELAY_MS"] = "0"
    os.environ["IMAGE_LAB_PRESET_ROOT"] = str(output)
    runtime = Path(tempfile.mkdtemp(prefix="cluster-", dir=output))
    status = "failed"
    try:
        CHECKS[args.preset](runtime, output)
        status = "passed"
    except Exception as error:
        print(f"验证失败：{error}", flush=True)
        raise
    finally:
        shutdown()
        write_record(output / "status.json", dict(status=status))


if __name__ == "__main__":
    main()
