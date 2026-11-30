"use strict";

function timelineModel(sources) {
    const attempts = [], arrivals = [];
    let first = Infinity, last = -Infinity;
    for (const {job, events} of sources) {
        const byAttempt = new Map();
        let firstQueue = null;
        for (const event of events) {
            first = Math.min(first, event.time_ms);
            last = Math.max(last, event.time_ms);
            if (event.state === "queued" && firstQueue === null) firstQueue = event.time_ms;
            const identity = event.tile + "/" + event.attempt;
            if (!byAttempt.has(identity)) byAttempt.set(identity, {job, tile:event.tile, attempt:event.attempt});
            const item = byAttempt.get(identity);
            if (event.state === "dispatched") item.worker = event.worker;
            if (event.state === "started") item.start = event;
            if (/^(exit|signal)-/.test(event.state)) item.end = event;
            if (event.state === "committed") item.commit = event;
            if (event.state === "commit_failed") item.failure = event;
            if (event.state === "requeued") item.retry = event;
        }
        attempts.push(...[...byAttempt.values()].filter(item => item.start));
        if (job.priority === "high" && firstQueue !== null) arrivals.push({name:job.filename,time:firstQueue});
    }
    const fallback = [];
    attempts.sort((a,b) => a.start.time_ms-b.start.time_ms);
    for (const item of attempts) {
        if (item.worker) continue;
        let index = fallback.findIndex(end => end <= item.start.time_ms);
        if (index === -1) index = fallback.length;
        fallback[index] = item.end?.time_ms ?? Infinity;
        item.worker = "并行位置 " + (index + 1) + "（旧日志）";
    }
    return {attempts, arrivals, first, last};
}

function drawTimeline(target, model, options) {
    const {attempts, arrivals} = model;
    if (!attempts.length) {
        target.replaceChildren(create("p", "等待执行端启动计算…"));
        return;
    }
    const seconds = ms => (ms / 1000).toLocaleString("zh-CN", {maximumFractionDigits:2}) + " 秒";
    const now = options.live && attempts.some(item => !item.end)
        ? Math.max(Date.now(), model.last) : model.last;
    const isSelected = item => item.job.key === options.key && item.tile === options.tile;
    const portion = options.range === "tile" ? attempts.filter(isSelected) : attempts;
    if (!portion.length) {
        target.replaceChildren(create("p", "所选图块尚无执行记录。"));
        return;
    }
    let from = model.first, to = Math.max(now, from + 1000);
    if (options.range === "recent") from = Math.max(from, to - 30000);
    if (options.range === "tile") {
        from = Math.max(model.first, portion[0].start.time_ms - 600);
        to = Math.max(from + 1000, ...portion.map(item => Math.max(
            item.end?.time_ms ?? now, item.commit?.time_ms ?? 0, item.retry?.time_ms ?? 0))) + 400;
    }
    const left = time => (time - from) / (to - from) * 100;
    const host = create("div");
    host.className = "timeline-chart";
    const axis = create("div");
    axis.className = "timeline-row";
    const ruler = create("div");
    ruler.className = "timeline-ruler";
    const provisional = (to - from) / 5;
    const scale = 10 ** Math.floor(Math.log10(provisional));
    const step = [1, 2, 5, 10].find(amount => amount * scale >= provisional) * scale;
    const ticks = [];
    for (let offset = Math.ceil((from - model.first)/step)*step; offset <= to-model.first; offset += step) {
        const position = left(model.first + offset) + "%";
        ticks.push(position);
        const label = create("span", seconds(offset));
        label.style.left = position;
        ruler.append(label);
    }
    axis.append(create("strong", "执行端"), ruler);
    host.append(axis);
    const workerRuns = new Map();
    for (const item of attempts) {
        if (!workerRuns.has(item.worker)) workerRuns.set(item.worker, []);
    }
    for (const item of portion) {
        workerRuns.get(item.worker).push(item);
    }
    const workers = [...workerRuns.keys()].sort((a,b) => a.localeCompare(b, "zh-CN", {numeric:true}));
    const visibleArrivals = arrivals.filter(item => item.time >= from && item.time <= to);
    for (const worker of workers) {
        const row = create("div");
        row.className = "timeline-row";
        const title = create("span", worker.replace(/^image-render-(\d+)$/, (_, n) => "执行端 " + (Number(n) + 1)));
        title.title = worker;
        const track = create("div");
        track.className = "timeline-track";
        for (const position of ticks) {
            const line = create("span");
            line.className = "timeline-gridline";
            line.style.left = position;
            track.append(line);
        }
        for (const arrival of visibleArrivals) {
            const marker = create("span");
            marker.className = "arrival-line";
            marker.style.left = left(arrival.time) + "%";
            marker.title = arrival.name + " · 高优入队 · " + seconds(arrival.time-model.first);
            track.append(marker);
        }
        for (const item of workerRuns.get(worker)) {
            const {job, tile, attempt, start, end, commit, failure, retry} = item;
            const until = Math.max(start.time_ms, end?.time_ms ?? now);
            const fault = Boolean(failure || (end && end.state !== "exit-0"));
            const caption = (job.key === options.key ? "" : job.filename + " · ")
                + "图块 " + tile + " · 第 " + attempt + " 次 · PID " + start.pid;
            if (start.time_ms <= to && until >= from) {
                const bar = create("button", tile + " · " + attempt);
                bar.type = "button";
                bar.className = "timeline-bar";
                bar.dataset.pid = start.pid;
                bar.dataset.state = fault ? "failed" : commit ? "done" : end || !options.live ? "exited" : "running";
                bar.dataset.priority = job.priority;
                bar.classList.toggle("timeline-selected", isSelected(item));
                bar.style.left = left(Math.max(from,start.time_ms)) + "%";
                bar.style.width = Math.max(0,left(Math.min(to,until))-left(Math.max(from,start.time_ms))) + "%";
                bar.title = caption + " · " + (end ? "计算 " + seconds(until-start.time_ms)
                    : options.live ? "计算中" : "没有退出记录");
                bar.setAttribute("aria-label", caption);
                bar.onclick = () => options.pick(job.key,tile);
                track.append(bar);
            }
            for (const [event, type, icon, description] of [
                [fault ? failure || end : null, "failed", "×", "异常失败"],
                [commit, "done", "✓", "持久化完成"],
                [retry, "retry", "↻", "重新入队"],
            ]) {
                if (!event || event.time_ms < from || event.time_ms > to) continue;
                const point = create("button", icon);
                point.type = "button";
                point.className = "timeline-point " + type;
                point.style.left = left(event.time_ms) + "%";
                point.title = caption + " · " + description;
                point.setAttribute("aria-label",point.title);
                point.onclick = () => options.pick(job.key,tile);
                track.append(point);
            }
        }
        row.append(title, track);
        host.append(row);
    }
    target.replaceChildren(host);
}
