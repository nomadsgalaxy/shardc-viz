// The fleet cards are regular, accessible HTML. This canvas only draws the
// connecting tracks and real job transitions between the client and workers.
(() => {
  const canvas = $("map"), ctx = canvas.getContext("2d");
  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const compact = matchMedia("(max-width: 700px)");
  let points = {}, paths = {}, flights = [], previous = null, lastHits = null, lastAt = null;
  let width = 0, height = 0, frameId = null;
  const colours = Object.fromEntries(["line-hi","running","done","lost","failed","hit"].map(k=>[k,css("--"+k)]));

  function measure(){
    const bounds = $("map-wrap").getBoundingClientRect(), scale = devicePixelRatio || 1;
    width = bounds.width; height = bounds.height;
    canvas.width = width*scale; canvas.height = height*scale; ctx.setTransform(scale,0,0,scale,0,0);
    points = {}; paths = {};
    for (const card of document.querySelectorAll(".machine, .route-node")) {
      const r = card.getBoundingClientRect();
      const id = card.dataset.worker || card.dataset.id;
      points[id] = {x:r.left-bounds.left+r.width/2,y:r.top-bounds.top,height:r.height};
    }
    const coordinator=points.coord, client=points.client;
    if (!coordinator || !client) return;
    const busY=coordinator.y-38;
    paths.client = [{x:client.x,y:client.y},{x:client.x,y:busY},{x:coordinator.x,y:busY},{x:coordinator.x,y:coordinator.y}];
    for (const card of document.querySelectorAll(".machine")) {
      const id=card.dataset.worker, p=points[id];
      paths[id] = [{x:coordinator.x,y:coordinator.y},{x:coordinator.x,y:busY},{x:p.x,y:busY},{x:p.x,y:p.y+p.height}];
    }
  }

  function draw(time){
    frameId=null; ctx.clearRect(0,0,width,height);
    if (compact.matches) { flights=[]; return; }
    ctx.strokeStyle=colours["line-hi"]; ctx.lineWidth=1; ctx.globalAlpha=.65;
    for (const [id,path] of Object.entries(paths)) {
      // A wrapping grid keeps its upper rows free of tracks crossing other cards.
      if (id!=="client" && points[id].y+points[id].height < Math.max(...Object.values(points).filter(p=>p!==points.client && p!==points.coord).map(p=>p.y+p.height))-20) continue;
      ctx.beginPath(); path.forEach((p,i)=>i?ctx.lineTo(p.x,p.y):ctx.moveTo(p.x,p.y)); ctx.stroke();
    }
    ctx.globalAlpha=1;
    if (reduced.matches || downSince || document.hidden) flights=[];
    flights=flights.filter(f=>time-f.start<1800);
    for (const f of flights) {
      const route = f.hit ? [...(paths.client||[]),...(paths.client||[]).slice().reverse()] : [...(paths.client||[]),...(paths[f.worker]||[])];
      if (!route.length) continue;
      if (f.back) route.reverse();
      const lengths=route.slice(1).map((p,i)=>Math.hypot(p.x-route[i].x,p.y-route[i].y));
      let remaining=Math.max(0,(time-f.start)/1800)*lengths.reduce((a,b)=>a+b,0);
      for(let i=0;i<lengths.length;i++) {
        if(remaining>lengths[i]) { remaining-=lengths[i]; continue; }
        const ratio=lengths[i]?remaining/lengths[i]:0, a=route[i], b=route[i+1];
        ctx.beginPath();ctx.arc(a.x+(b.x-a.x)*ratio,a.y+(b.y-a.y)*ratio,3,0,Math.PI*2);ctx.fillStyle=f.colour;ctx.fill();break;
      }
    }
    if(flights.length) frameId=requestAnimationFrame(draw);
  }
  function paint(){ if(frameId===null) frameId=requestAnimationFrame(draw); }
  function update(){
    measure();
    if(S && S.at!==lastAt) {
      const current = new Map((S.jobs||[]).filter(j=>j.state==="running" && !j.local).map(j=>[j.id,j]));
      if(previous && !downSince && !reduced.matches && !compact.matches && !document.hidden) {
        for(const [id,j] of current) if(!previous.has(id)) flights.push({worker:j.worker,start:performance.now(),colour:colours.running});
        for(const [id,j] of previous) if(!current.has(id)) {
          const finished=(S.jobs||[]).find(k=>k.id===id);
          if(finished) flights.push({worker:j.worker,start:performance.now(),back:true,colour:colours[finished.state]||colours.done});
        }
        const hits=Number(S.status?.action_cache_hits||0);
        if(lastHits!==null && hits>lastHits) flights.push({hit:true,start:performance.now(),colour:colours.hit});
      }
      lastHits=Number(S.status?.action_cache_hits||0); previous=current; lastAt=S.at;
      flights=flights.slice(-48);
    }
    paint();
  }
  document.addEventListener("fleet-rendered",update);
  new ResizeObserver(()=>{measure();paint();}).observe($("map-wrap"));
  reduced.addEventListener("change",paint);compact.addEventListener("change",()=>{measure();paint();});
  document.addEventListener("visibilitychange",paint);
  update();
})();
