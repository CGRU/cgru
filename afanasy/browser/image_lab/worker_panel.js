"use strict";

const workerPalette = ["#17659e", "#6942a6", "#177765", "#9b5a12"];
const workerLabels = {
    idle:"空闲", offline:"离线", busy:"占用中", dispatched:"等待启动", running:"计算中",
    finishing:"等待提交", done:"已提交", failed:"异常退出", recorded:"已记录", unobserved:"未参与",
};

function workerStyle(name) {
    const numbered = /^image-render-(\d+)$/.exec(name);
    if (!numbered) return {label:name, color:"#536575", badge:""};
    const number = Number(numbered[1]) + 1;
    return {label:"执行端 " + number, color:workerPalette[(number-1)%workerPalette.length], badge:"W"+number};
}

function attemptPhase(item, live) {
    if (item.commit) return "done";
    if (item.failure || (item.end && item.end.state !== "exit-0")) return "failed";
    if (!live) return "recorded";
    return item.end ? "finishing" : "running";
}

function observedWorkers(model, job, live) {
    const trial = /^(\d+)-(fifo|priority)$/.exec(job.trial || "");
    const count = trial ? Number(trial[1]) : 4;
    const rows = new Map(Array.from({length:count}, (_, index)=>[
        "image-render-"+index, {worker:"image-render-"+index, state:"unobserved"},
    ]));
    for (const item of model.attempts) {
        rows.set(item.worker, {worker:item.worker, state:attemptPhase(item,live), key:item.job.key,
            tile:item.tile, attempt:item.attempt, pid:item.start.pid});
    }
    if (model.attempts.length && model.attempts.every(item=>!workerStyle(item.worker).badge)) {
        for (const [name,row] of rows) if (row.state === "unobserved") rows.delete(name);
    }
    return [...rows.values()];
}

function tileWorkers(attempts, snapshot, jobKey, done, live) {
    const tiles = new Map();
    const latest = new Map();
    for (const item of attempts) {
        if (item.commit && done.has(item.tile)) latest.set(item.worker,item.tile);
        tiles.set(item.tile,{worker:item.worker, state:attemptPhase(item,live), pid:item.start.pid, attempt:item.attempt});
    }
    for (const row of snapshot || []) {
        if (row.key === jobKey && row.state === "dispatched" && !done.has(row.tile)) {
            const known = tiles.get(row.tile);
            if (!known || known.attempt < row.attempt) tiles.set(row.tile,row);
        }
    }
    for (const tile of latest.values()) {
        if (tiles.get(tile)?.state === "done") tiles.get(tile).latest = true;
    }
    return tiles;
}

function renderWorkerCards(target, rows, options) {
    if (!rows.length) {
        const message = create("p","等待执行端连接。");
        message.className = "muted";
        target.replaceChildren(message);
        return;
    }
    const previous = document.activeElement?.dataset.workerAction;
    target.replaceChildren(...rows.map(row=>{
        const appearance = workerStyle(row.worker);
        const card = create("section");
        card.className = "worker-card";
        card.style.setProperty("--worker-color",appearance.color);
        card.dataset.worker = row.worker;
        card.dataset.state = row.state;
        if (row.key) {
            card.dataset.jobKey = row.key;
            card.dataset.tile = row.tile;
        }
        if (row.pid) card.dataset.pid = row.pid;
        const header = create("div");
        header.className = "worker-card-title";
        const name = create("strong",appearance.label);
        name.title = row.worker;
        const status = create("span",workerLabels[row.state]);
        status.className = "worker-state";
        header.append(name,status);
        const pid = create("div",row.pid ? "PID "+row.pid : "PID —");
        pid.className = "worker-pid";
        card.append(header,pid);
        if (row.key) {
            const title = create("p",row.key===options.key ? "当前作业" : options.name(row.key));
            title.className = "worker-job";
            title.title=title.textContent;
            const link = create("button","图块 "+row.tile+(row.attempt ? " · 第 "+row.attempt+" 次" : ""));
            link.type = "button";
            link.className = "worker-tile-link";
            link.dataset.workerAction = row.worker+"/tile";
            link.onclick = ()=>options.pick(row.key,row.tile);
            card.append(title,link);
            if (row.pid && row.state==="running" && options.canStop) {
                const pending = options.pending(row.key,row);
                const stop = create("button",pending?"等待退出…":"终止 PID "+row.pid);
                stop.type = "button";
                stop.className = "worker-stop";
                stop.dataset.workerAction = row.worker+"/stop/"+row.pid;
                stop.disabled = pending;
                stop.onclick = ()=>options.stop(row.key,row,stop);
                card.append(stop);
            }
        } else {
            const placeholder = create("p",row.state==="idle"?"等待图块派发":
                row.state==="unobserved"?"当前作业暂无执行记录":"—");
            placeholder.className = "worker-job";
            card.append(placeholder);
        }
        return card;
    }));
    if (previous) {
        [...target.querySelectorAll("[data-worker-action]")].find(button=>button.dataset.workerAction===previous)?.focus();
    }
}
