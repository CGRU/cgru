"use strict";
const el = id => document.getElementById(id);
const create = (tag, text) => Object.assign(document.createElement(tag), {textContent:text || ""});
let user, key, cursor = 0, events = [], selected = 0, job, busy = false, version = 0, listSignature;
let presetList, presetSignature, presetBusy = false, presetRunning = false, presetPolling = false, presetVersion = 0;
let presetSelection, followRun, followTrial, scrollToJob = false, currentPresetRun;
let jobRunFilter;
let jobItems = [], queueOffset = 0, queueSignature, lastQueueQuery;
let related = new Map();
let focusAttempt = false, lastJobDetail = 0, completedAt = 0, timelineRevision = 0, cachedTimeline;
let workerSnapshot = null, workerPanelSignature;
let lastTermination;
const pendingStops = new Set();
const labels = {queued:"进入队列",dispatched:"派发", started:"开始", killed:"已终止", failed:"失败", requeued:"重新入队",
                committed:"提交完成", recovered:"已恢复提交", commit_failed:"提交失败"};
const fmt = ms => new Date(ms).toLocaleTimeString("zh-CN", {hour12:false, fractionalSecondDigits:3,hour:"2-digit",minute:"2-digit",second:"2-digit"});
function message(error) { el("notice").textContent = error.message || String(error); }
async function api(path, options={}) {
    const r = await fetch("/api/"+path, options);
    if (!r.ok) {
        const error=new Error(({400:"输入或图片格式无效",401:"请登录或检查账号密码",403:"权限不足",404:"作业或图块不可用",409:"当前尝试已结束或结果尚未完成",413:"图片超过上传大小限制"})[r.status] || "服务暂时不可用");
        error.status=r.status;
        throw error;
    }
    return r.json();
}
function post(path, data) {
    const form = data instanceof FormData;
    return api(path,{method:"POST",headers:form?{"X-Image-Lab":"1"}:{"X-Image-Lab":"1","Content-Type":"application/json"},
                     body:form?data:JSON.stringify(data)});
}
function signedIn(info) {
    user=info; el("login").hidden=true; el("console").hidden=false; el("logout").hidden=false;
    el("identity").textContent=info.name+" · "+(info.role==="admin"?"管理员":"普通用户");
    el("jobsTitle").textContent=info.role==="admin"?"全部作业":"我的作业";
    el("presetPanel").hidden=el("manualDemo").hidden=info.role!=="admin";
    el("jobFilterLabel").hidden=info.role!=="admin";
    refresh();
}
el("login").onsubmit=async e=>{
    e.preventDefault();
    try {signedIn(await post("login",Object.fromEntries(new FormData(e.target))));e.target.reset();el("notice").textContent="";}
    catch(err){message(err);}
};
el("logout").onclick=async()=>{try{await post("logout",{});location.reload();}catch(e){message(e);}};
el("upload").onsubmit=async e=>{
    e.preventDefault(); const button=e.target.querySelector("button"); button.disabled=true;
    try {const result=await post("jobs",new FormData(e.target));e.target.reset();el("jobFilter").value="";followRun=null;choose(result.key);el("notice").textContent="";}
    catch(err){message(err);} finally{button.disabled=false;}
};
el("manualDemo").onclick=async()=>{
    const button=el("manualDemo");
    button.disabled=true;
    try {
        const result=await post("jobs/demo",{});
        el("notice").textContent="";
        el("jobFilter").value="regular";
        followRun=null;
        choose(result.key,0,true);
    } catch(error) {
        message(error);
    } finally {
        button.disabled=false;
    }
};
function choose(id, tile=0, scroll=false, focus=false) {
    key=id;version++;cursor=0;events=[];selected=tile;job=null;listSignature=null;related=new Map();
    focusAttempt=focus;lastJobDetail=0;completedAt=0;cachedTimeline=null;
    workerSnapshot=null;workerPanelSignature=null;
    el("equalTiles").checked=false;
    const preset=Boolean(jobItems.find(item=>item.key===id)?.run_id);
    el("queueScopeLabel").hidden=!preset;
    el("queueScope").value=preset?"test":"regular";
    el("queueFilter").value="";
    queueOffset=0;
    queueSignature=null;
    lastQueueQuery=null;
    scrollToJob=scroll;
    el("workspace").hidden=true;el("canvas").replaceChildren();refresh();
}

function setPresetButtons(disabled) {
    for (const button of el("presetCards").querySelectorAll("button")) button.disabled=disabled;
}

function isolateJobList(run) {
    jobRunFilter=run;
    el("jobRunFilter").hidden=false;
    el("jobFilter").value="run";
}

function showPresetRun(run) {
    const previous=currentPresetRun;
    currentPresetRun=run;
    presetRunning=Boolean(run?.active);
    setPresetButtons(presetRunning);
    const signature=JSON.stringify(run);
    if (signature===presetSignature) return;
    presetSignature=signature;
    el("presetResult").hidden=!run;
    if (!run) return;
    const statusLabels={running:"进行中",passed:"已通过",failed:"未通过",archived:"旧记录"};
    const title=id=>presetList.cards.find(card=>card.id===id)?.title || id;
    el("presetResultTitle").textContent=title(run.preset);
    el("presetStatus").textContent=statusLabels[run.status];
    el("presetStatus").dataset.status=run.status;
    const history=el("presetHistory");
    history.replaceChildren(...run.history.map(record=>new Option(title(record.preset)+" · "+statusLabels[record.status]
        +" · "+new Date(record.updated_ms).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"}),
        record.id)));
    history.value=run.id;
    el("presetJobs").disabled=!jobItems.some(item=>item.run_id===run.id);
    el("presetLog").textContent=run.log || "正在启动测试集群…";
    if (previous?.id!==run.id || Boolean(previous.evidence)!==Boolean(run.evidence)) {
        el("presetLogDetails").open=!run.evidence;
    }
    showEvidence(run.evidence);
    el("presetFiles").replaceChildren(...run.files.map(name=>{
        const link=create("a",{"result.png":"下载验证成品 PNG","report.json":"下载详细负载报告 JSON",
                               "check.log":"下载完整测试日志"}[name]);
        link.href="/api/presets/run/"+run.id+"/"+name;
        link.download=name;
        return link;
    }));
}

function showEvidence(evidence) {
    const view=el("presetEvidence");
    view.hidden=!evidence;
    if(!evidence)return;
    const table=create("table"), head=create("thead"), body=create("tbody"), header=create("tr");
    table.setAttribute("aria-label","验收证据");
    const showLinks=evidence.rows.some(row=>row.job);
    for(const title of evidence.columns)header.append(create("th",title));
    if(showLinks)header.append(create("th","作业"));
    head.append(header);
    for(const row of evidence.rows){
        const tr=create("tr");
        for(const value of row.cells)tr.append(create("td",String(value)));
        if(showLinks){
            const cell=create("td");
            if(row.job){
                const button=create("button",row.focus?"查看重派":"查看作业");
                button.type="button";
                button.onclick=()=>{
                    followRun=null;
                    choose(row.job,row.tile??0,true,Boolean(row.focus));
                };
                cell.append(button);
            }
            tr.append(cell);
        }
        body.append(tr);
    }
    table.append(head,body);
    view.replaceChildren(table);
}

async function runPreset(id) {
    if (presetRunning || presetBusy) return;
    presetBusy=true;
    presetVersion++;
    setPresetButtons(true);
    try {
        const run=await post("presets/"+id,{});
        presetSelection=followRun=run.id;
        followTrial=null;
        isolateJobList(run.id);
        showPresetRun(run);
        el("notice").textContent="";
        refresh();
    } catch (error) {
        message(error.status===409 ? new Error("已有测试运行中，请等待当前测试结束。") : error);
    } finally {
        presetBusy=false;
        setPresetButtons(presetRunning);
        refreshPresets();
    }
}

async function refreshPresets() {
    if (user?.role!=="admin" || !el("presetPanel").open || presetBusy || presetPolling) return;
    presetPolling=true;
    const version=presetVersion;
    try {
        if (!presetList) {
            presetList=await api("presets");
            el("presetCards").replaceChildren(...presetList.cards.map(card=>{
                const item=create("section");
                item.className="preset-card";
                item.append(create("span",card.category),create("h3",card.title),
                            create("p",card.scenario),create("p","通过条件："+card.expected));
                if (card.samples?.length) {
                    const gallery=create("div");
                    gallery.className="sample-gallery";
                    gallery.append(...card.samples.map(({id,label})=>{
                        const image=create("img");
                        image.src="/api/presets/samples/"+id;
                        image.alt=image.title=label;
                        image.loading="lazy";
                        return image;
                    }));
                    item.append(gallery);
                }
                const button=create("button","运行测试");
                button.setAttribute("aria-label","运行"+card.title);
                button.onclick=()=>runPreset(card.id);
                item.append(button);
                return item;
            }));
        }
        const run=await api("presets/run"+(presetSelection?"?id="+encodeURIComponent(presetSelection):""));
        if (version===presetVersion) showPresetRun(run);
    } catch (error) {
        message(error);
    } finally {
        presetPolling=false;
    }
}

function stopIdentity(jobKey,event) {
    return [jobKey,event.tile,event.attempt,event.pid].join("/");
}

async function stopCalculation(jobKey,start,button) {
    const identity=stopIdentity(jobKey,start);
    if (pendingStops.has(identity)) return;
    pendingStops.add(identity);
    button.disabled=true;
    button.textContent="正在发送…";
    try {
        await post("jobs/"+jobKey+"/terminate",{tile:start.tile,attempt:start.attempt,pid:start.pid});
        lastTermination={jobKey,start};
        el("notice").textContent="";
        if (key===jobKey && job) {
            selected=start.tile;
            render();
            refresh();
        } else {
            followRun=null;
            choose(jobKey,start.tile);
        }
    } catch (error) {
        pendingStops.delete(identity);
        message(error.status===409 ? new Error("这个 PID 已退出或已换成新的尝试，请查看最新执行记录。") : error);
        workerPanelSignature=null;
        if (job) render();
        refresh();
    }
}

function showTermination(tileEvents) {
    const status=el("terminateStatus");
    status.hidden=lastTermination?.jobKey!==key;
    if (status.hidden) return;
    const {start}=lastTermination;
    const history=tileEvents.get(start.tile)||[];
    const retry=history.find(e=>e.state==="started" && e.attempt>start.attempt);
    const requeued=history.some(e=>e.state==="requeued" && e.attempt>=start.attempt);
    const committed=history.some(e=>e.state==="committed" && e.attempt>=start.attempt);
    const ended=history.some(e=>e.attempt===start.attempt && e.state.startsWith("signal-"));
    const target="图块 "+start.tile+" · PID "+start.pid;
    if (retry) {
        status.textContent=target+" 已退出，PID "+retry.pid+" 已接手"+(committed?"并完成提交。":"，等待提交。");
    } else if (committed) {
        status.textContent=target+" 对应图块已提交。";
    } else if (requeued) {
        status.textContent=target+" 已退出，图块已重新入队。";
    } else if (ended) {
        status.textContent=target+" 已退出，等待调度结果。";
    } else {
        status.textContent=target+" 已发送终止信号，正在等待执行端确认。";
    }
}

el("presetHistory").onchange=()=>{
    presetSelection=el("presetHistory").value;
    presetVersion++;
    refreshPresets();
};
el("presetJobs").onclick=()=>{
    const record=jobItems.find(item=>item.run_id===currentPresetRun?.id);
    if (record) {
        followRun=null;
        isolateJobList(record.run_id);
        choose(record.key,0,true);
    }
};
el("jobTestResult").onclick=async()=>{
    presetSelection=job.run_id;
    presetVersion++;
    el("presetPanel").open=true;
    await refreshPresets();
    el("presetResult").scrollIntoView({block:"nearest"});
};

function renderJobs() {
    const filter=el("jobFilter").value;
    const visible=jobItems.filter(item=>!filter || (filter==="run" ? item.run_id===jobRunFilter
        : (filter==="preset")===Boolean(item.run_id)));
    const signature=JSON.stringify([visible,key]);
    if(signature===listSignature) return;
    listSignature=signature;
    el("jobs").replaceChildren(...visible.map(item=>{
        const state=["DON","ERR","RUN","RDY"].find(s=>item.state?.includes(s));
        const title=item.filename===item.key?"作业 #"+item.id:item.filename;
        const detail=item.preset
            ? "测试 · "+({load:item.trial,images:"图片校验",priority:"优先级",recovery:"故障重派",storage:"镜像",sessions:"双客户端"})[item.preset]
                +({running:" · 本轮进行中",passed:" · 本轮通过",failed:" · 本轮未通过"}[item.run_status]||"")
            : ({DON:"完成",ERR:"错误",RUN:"运行中",RDY:"就绪"}[state]||item.state);
        const button=create("button",title+" · "+detail+(user.role==="admin"&&item.owner?" · "+item.owner:""));
        button.setAttribute("aria-current",String(item.key===key));
        button.onclick=()=>{followRun=null;choose(item.key);};
        return button;
    }));
}

function renderQueue(result) {
    el("queuePanel").hidden=false;
    queueOffset=result.offset;
    const signature=JSON.stringify(result);
    if (queueSignature===signature) return;
    queueSignature=signature;
    el("queueSummary").textContent=(result.scope==="test"?"当前测试":"全局作业")+" · "+
        (result.total ? "待派发 "+result.total+" 块 · 高优 "+result.high+" 块" : "队列为空");
    el("queueDetails").hidden=!result.total;
    const filter=el("queueFilter"), previous=filter.value;
    filter.replaceChildren(new Option("全部作业",""),...result.groups.map(
        group=>new Option(group.filename+"（"+group.count+" 块）",group.key)));
    if (result.groups.some(group=>group.key===previous)) filter.value=previous;
    const list=el("queue");
    list.start=result.offset+1;
    list.replaceChildren(...result.rows.map(row=>{
        const item=create("li"), button=create("button",(row.priority==="high"?"高优":"普通")+" · "+row.filename+" · 块 "+row.tile);
        button.onclick=()=>{followRun=null;choose(row.key,row.tile);};
        item.append(button);
        return item;
    }));
    el("queuePrev").disabled=result.offset===0;
    el("queueNext").disabled=result.offset+result.rows.length>=result.count;
    el("queueRange").textContent=result.count ? (result.offset+1)+"–"+(result.offset+result.rows.length)+" / "+result.count : "0 块";
}

el("jobFilter").onchange=renderJobs;
el("queueScope").onchange=()=>{
    el("queueFilter").value="";queueOffset=0;queueSignature=null;refresh();
};
el("queueFilter").onchange=()=>{queueOffset=0;queueSignature=null;refresh();};
el("queuePrev").onclick=()=>{queueOffset=Math.max(0,queueOffset-16);refresh();};
el("queueNext").onclick=()=>{queueOffset+=16;refresh();};
el("timelineScope").onchange=()=>{if (job) {render();refresh();}};
el("timelineRange").onchange=()=>{if (job) render();};
el("equalTiles").onchange=()=>{if(job)render();};

async function refresh() {
    if (!user || busy) return;
    busy=true;const at=version;
    try {
        const queueScope=el("queueScope").value==="test" ? key||"" : "";
        const queuePath="queue?offset="+queueOffset+"&job="+encodeURIComponent(el("queueFilter").value)+"&scope="+queueScope;
        const queueStatus=queueScope && jobItems.find(item=>item.key===queueScope)?.run_status;
        const queueQuery=queuePath+"@"+queueStatus;
        const queueArchived=queueStatus && queueStatus!=="running";
        const needsQueue=user.role==="admin" && (!queueArchived || queueQuery!==lastQueueQuery);
        const watchWorkers=user.role==="admin" && key && !jobItems.find(item=>item.key===key)?.run_id;
        const [jobs,ready,workerRows]=await Promise.all([
            api("jobs"),needsQueue?api(queuePath):Promise.resolve(null),
            watchWorkers?api("workers").catch(()=>null):Promise.resolve(null),
        ]);
        if(at!==version)return;
        const workersChanged=JSON.stringify(workerRows)!==JSON.stringify(workerSnapshot);
        workerSnapshot=workerRows;
        if(ready) {lastQueueQuery=queueQuery;renderQueue(ready);}
        jobItems=jobs;
        el("presetJobs").disabled=!jobs.some(item=>item.run_id===currentPresetRun?.id);
        const incoming=followRun && jobs.find(item=>item.run_id===followRun);
        if (incoming && incoming.trial!==followTrial) {
            const first=!followTrial;
            followTrial=incoming.trial;
            if (incoming.run_status!=="running") followRun=null;
            choose(incoming.key,0,first);
            renderJobs();
            return;
        }
        if (incoming && incoming.run_status!=="running") followRun=null;
        renderJobs();
        if(!key)return;
        const path="jobs/"+key;
        const listed=jobs.find(entry=>entry.key===key);
        const retired=listed?.run_status;
        const archived=Boolean(retired && retired!=="running");
        const frozen=Boolean(job && (job.run_id ? archived&&job.runStatus===retired
            : job.complete&&Date.now()-completedAt>2500));
        const peerJobs=listed?.run_id && el("timelineScope").value==="trial"
            ? jobs.filter(peer=>peer.key!==key && peer.run_id===listed.run_id && peer.trial===listed.trial) : [];
        const peersToRead=peerJobs.filter(peer=>!archived || !related.get(peer.key)?.finished);
        if(frozen && !peersToRead.length){
            if(workersChanged)render();
            return;
        }
        const [delta,peerDeltas]=await Promise.all([
            frozen?{events:[],cursor}:api(path+"/events?cursor="+cursor),
            Promise.all(peersToRead.map(async peer=>{
            const old=related.get(peer.key);
            return [peer,await api("jobs/"+peer.key+"/events?cursor="+(old?.cursor||0))];
            }))
        ]);
        if(at!==version)return;
        const needsDetail=!frozen && (!job || job.runStatus!==retired || Date.now()-lastJobDetail>3000 ||
            delta.events.some(event=>event.state==="committed" || event.state==="recovered"));
        const item=needsDetail?await api(path):job;
        if(at!==version)return;
        const changed=!job || delta.events.length || peerDeltas.some(([,delta])=>delta?.events.length)
            || job.committed.length!==item.committed.length || job.complete!==item.complete
            || job.runStatus!==retired;
        if(needsDetail)lastJobDetail=Date.now();
        if(item.complete&&!job?.complete)completedAt=Date.now();
        if (!job) el("timelineRange").value=focusAttempt?"tile":
            Math.ceil(item.width/item.side)*Math.ceil(item.height/item.side)>128?"recent":"all";
        for (const [peer, addition] of peerDeltas) {
            if (!addition) continue;
            const previous=related.get(peer.key)?.events||[];
            related.set(peer.key,{job:peer,events:previous.concat(addition.events),cursor:addition.cursor,finished:archived});
        }
        if(delta.events.length || peerDeltas.some(([,addition])=>addition.events.length))timelineRevision++;
        item.runStatus=retired;
        job=item;cursor=delta.cursor;events.push(...delta.events);
        el("workspace").hidden=false;el("empty").hidden=true;
        if(changed||workersChanged)render();
        if(scrollToJob){el("workspace").scrollIntoView({block:"start"});scrollToJob=false;}
    } catch(e){if(at===version)message(e);} finally{busy=false;if(at!==version)refresh();}
}
function render(){
    const {width,height,side,committed}=job, cols=Math.ceil(width/side), rows=Math.ceil(height/side);
    const total=rows*cols, done=new Set(committed), tileEvents=new Map();
    for(const e of events){
        if(!tileEvents.has(e.tile))tileEvents.set(e.tile,[]);
        tileEvents.get(e.tile).push(e);
    }
    el("title").textContent=job.filename;
    el("summary").textContent=width+" × "+height+" · "+(job.operation==="gray"?"灰度":"反色")
        +" · "+(job.priority==="high"?"高":"普通")+"优先级 · "+side+" 像素切块";
    el("progress").textContent=done.size+" / "+total+" 块已提交 · "+cols+" 列 × "+rows+" 行";
    const dimensions=[Math.min(side,width-(selected%cols)*side),Math.min(side,height-Math.floor(selected/cols)*side)];
    el("download").hidden=!job.complete;el("download").href="/api/jobs/"+key+"/download";
    const pick=(id,tile)=>{if(id===key){selected=tile;render();}else{followRun=null;choose(id,tile);}};
    const test=Boolean(job.run_id);
    el("jobTestResult").hidden=!test;
    el("timelineScopeLabel").hidden=!test;
    const peers=test&&el("timelineScope").value==="trial" ? [...related.values()] : [];
    const scope=el("timelineScope").value;
    if(cachedTimeline?.revision!==timelineRevision || cachedTimeline?.scope!==scope) {
        cachedTimeline={revision:timelineRevision,scope,model:timelineModel([{job,events},...peers])};
    }
    const model=cachedTimeline.model;
    const live=test ? job.runStatus==="running" : !job.complete;
    drawTimeline(el("timeline"),model,{key,tile:selected,range:el("timelineRange").value,pick,
        live});
    const runs=model.attempts.filter(item=>item.job.key===key);
    for(const {start,end} of runs){
        if(end) pendingStops.delete(stopIdentity(key,start));
    }
    const assignments=tileWorkers(runs,test?null:workerSnapshot,key,done,live);
    const currentTile=assignments.get(selected);
    const tileOwner=currentTile ? " · "+workerStyle(currentTile.worker).label : "";
    el("tileDimensions").textContent="图块 "+selected+" · "+dimensions.join(" × ")+" 像素"+tileOwner;
    const tileState=tile=>{
        const history=tileEvents.get(tile)||[];
        const assignment=assignments.get(tile);
        const running=["running","finishing","dispatched"].includes(assignment?.state);
        return {label:done.has(tile)?"已完成":running?"运行中":"等待",assignment,
                retry:history.some(e=>e.attempt>1||e.state==="requeued")};
    };
    renderCanvas({width,height,side,cols,rows,total,done,tileState,pick});
    const canStop=user.role==="admin"&&!test;
    const globalWorkers=canStop&&workerSnapshot!==null;
    const workers=globalWorkers ? workerSnapshot : observedWorkers(model,job,live);
    const monitorSignature=JSON.stringify([key,globalWorkers,workers,[...pendingStops]]);
    if(monitorSignature!==workerPanelSignature){
        workerPanelSignature=monitorSignature;
        el("workerScope").textContent=test?"自动测试":globalWorkers?"主集群":"当前作业";
        el("workerHint").textContent=test ? "同色边框对应执行端。手动终止请使用普通作业。"
            : canStop ? "同色边框对应执行端。终止计算后，图块会自动重派。"
            : "同色边框对应处理此作业的执行端。";
        renderWorkerCards(el("workerCards"),workers,{key,canStop,pick,
            pending:(id,event)=>pendingStops.has(stopIdentity(id,event)),stop:stopCalculation,
            name:id=>jobItems.find(item=>item.key===id)?.filename||"其他作业"});
    }
    showTermination(tileEvents);
    const history=tileEvents.get(selected)||[], attemptsForTile=runs.filter(r=>r.start.tile===selected);
    el("attemptSummary").hidden=!attemptsForTile.length;
    el("attemptSummary").textContent=attemptsForTile.map(({start,end,commit,failure})=>{
        const result=commit?"已提交":failure?"提交失败":end?.state.startsWith("signal-")
            ? "信号 "+end.state.split("-")[1]+" 退出":end?"已退出":"计算中";
        return "第 "+start.attempt+" 次 · PID "+start.pid+"（"+result+"）";
    }).join(" → ");
    el("historyTitle").textContent="图块 "+selected+" · 执行历史";
    const native=new TaskItem(null,null,selected);native.element=create("div");native.monitor={document};native.init();
    native.elName.textContent="图块 "+selected;
    native.updateProgress({state:done.has(selected)?"DON":attemptsForTile.some(r=>!r.end)?"RUN":"RDY",
                           str:attemptsForTile.length,err:history.filter(e=>e.state==="killed"||e.state==="failed").length});
    el("nativeTask").replaceChildren(native.element);
    el("history").replaceChildren(...history.map(e=>{
        const state=labels[e.state]||e.state.replace(/^signal-/,"信号退出 ").replace(/^exit-/,"退出码 ");
        return create("li",fmt(e.time_ms)+(e.attempt?" · 第 "+e.attempt+" 次":"")+" · "+state+
            (e.worker?" · "+e.worker:"")+(e.pid?" · PID "+e.pid:"")+
            (e.state==="dispatched"?" · 派发序号 "+e.dispatch_sequence:""));
    }));
}

function renderCanvas({width,height,side,cols,rows,total,done,tileState,pick}) {
    const large=total>128;
    const uneven=(cols>1&&width%side!==0)||(rows>1&&height%side!==0);
    el("equalTilesLabel").hidden=large||!uneven;
    el("canvas").hidden=large;
    el("largeCanvas").hidden=!large;
    if(large) {
        const map=el("tileMap"), ctx=map.getContext("2d");
        map.width=480;map.height=Math.max(96,Math.min(480,Math.round(480*height/width)));
        const cellWidth=map.width/cols,cellHeight=map.height/rows;
        for(let tile=0;tile<total;tile++){
            const state=tileState(tile);
            ctx.fillStyle=state.label==="已完成"?"#248472":state.label==="运行中"?"#edbd63":"#d8e0e5";
            ctx.fillRect((tile%cols)*cellWidth,Math.floor(tile/cols)*cellHeight,Math.max(1,cellWidth-1),Math.max(1,cellHeight-1));
            const assignment=state.assignment;
            if(assignment&&(state.label==="运行中"||assignment.latest)){
                const appearance=workerStyle(assignment.worker);
                const x=(tile%cols)*cellWidth, y=Math.floor(tile/cols)*cellHeight;
                ctx.strokeStyle=appearance.color;
                ctx.lineWidth=Math.min(2,cellWidth/2,cellHeight/2);
                ctx.strokeRect(x,y,cellWidth,cellHeight);
                if(cellWidth>=22&&cellHeight>=16){
                    ctx.font="bold 10px system-ui";
                    ctx.fillStyle=appearance.color;
                    ctx.fillText(appearance.badge,x+3,y+12);
                }
            }
        }
        ctx.strokeStyle="#143f5a";ctx.lineWidth=2;
        ctx.strokeRect((selected%cols)*cellWidth,Math.floor(selected/cols)*cellHeight,cellWidth,cellHeight);
        map.onclick=e=>{
            const bounds=map.getBoundingClientRect();
            const col=Math.min(cols-1,Math.floor((e.clientX-bounds.left)*cols/bounds.width));
            const row=Math.min(rows-1,Math.floor((e.clientY-bounds.top)*rows/bounds.height));
            pick(key,Math.max(0,row*cols+col));
        };
        const input=el("tileNumber");
        input.max=total-1;
        if(document.activeElement!==input) input.value=selected;
        input.onchange=()=>pick(key,Math.max(0,Math.min(total-1,Math.trunc(Number(input.value))||0)));
        const thumbnail=el("tileInspectImage");
        thumbnail.hidden=!done.has(selected);
        const source="/api/jobs/"+key+"/tiles/"+selected;
        if(!thumbnail.hidden&&thumbnail.getAttribute("src")!==source) thumbnail.src=source;
        return;
    }
    const grid=el("canvas");grid.style.aspectRatio=width+"/"+height;
    grid.style.gridTemplateColumns="repeat("+cols+", minmax(0, 1fr))";
    grid.style.gridTemplateRows="repeat("+rows+", minmax(0, 1fr))";
    const equal=uneven&&el("equalTiles").checked;
    if(!equal&&cols>1)grid.style.gridTemplateColumns="repeat("+(cols-1)+",minmax(0,1fr)) minmax(0,"+((width-(cols-1)*side)/side)+"fr)";
    if(!equal&&rows>1)grid.style.gridTemplateRows="repeat("+(rows-1)+",minmax(0,1fr)) minmax(0,"+((height-(rows-1)*side)/side)+"fr)";
    for(let t=0;t<total;t++){
        let b=grid.children[t];
        if(!b){
            b=create("button");
            b.className="tile";
            const number=create("span",String(t)), badge=create("span");
            number.className="tile-number";
            badge.className="tile-worker";
            badge.hidden=true;
            b.append(number,badge);
            b.setAttribute("aria-label","图块 "+t);
            b.onclick=()=>{selected=t;render();};
            grid.append(b);
        }
        const {label:state,retry,assignment}=tileState(t);
        const appearance=assignment ? workerStyle(assignment.worker) : null;
        const badge=b.querySelector(".tile-worker");
        badge.hidden=!appearance?.badge;
        badge.textContent=appearance?.badge||"";
        b.dataset.worker=assignment?.worker||"";
        b.style.setProperty("--worker-color",appearance?.color||"");
        b.title="图块 "+t+" · "+state+(appearance?" · "+appearance.label:"");
        b.classList.toggle("running",state==="运行中");
        b.classList.toggle("worker-outline",Boolean(appearance?.badge&&(state==="运行中"||assignment.latest)));
        b.classList.toggle("retry",retry);
        b.classList.toggle("selected",t===selected);
        if(done.has(t)&&!b.querySelector("img")){const img=create("img");img.alt="已处理图块 "+t;img.src="/api/jobs/"+key+"/tiles/"+t;b.append(img);}
    }
}
el("presetPanel").ontoggle=refreshPresets;
api("me").then(signedIn).catch(()=>{});
setInterval(refresh,800);
setInterval(refreshPresets,1500);
