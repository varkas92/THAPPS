const networkView=(()=>{
 const $=id=>document.getElementById(id==='view'?'projection':id);
 const $$=sel=>Array.from(document.querySelectorAll(sel));
 const clip=(x,a,b)=>Math.min(b,Math.max(x,a));
 const nice=(x,n=2)=>Number(x.toFixed(n)).toString();
 const layers={},tip=$('floatingInfo');
 let modes=[],worldBounds,hover=null,drawFrame=0;
 const corners=b=>b.x.flatMap(x=>b.y.flatMap(y=>b.z.map(z=>[x,y,z])));
 const overLabels=()=>{tip.hidden=true;hover=null};
 const glyphs={
 orbit:'<path d="M19 8a8 8 0 1 0 .4 7M19 3v5h-5"/><circle cx="11.5" cy="12" r="2.5"/>',
 pan:'<path d="M2 12h20M12 2v20M9 5l3-3 3 3M9 19l3 3 3-3M5 9l-3 3 3 3M19 9l3 3-3 3"/>',
 reset:'<path d="M4 10a8 8 0 1 1 1 7M4 4v6h6M12 7v5l3 2"/>',
 sliders:'<path d="M3 6h4m5 0h9M3 12h9m5 0h4M3 18h3m5 0h10"/><circle cx="9.5" cy="6" r="2.3"/><circle cx="14.5" cy="12" r="2.3"/><circle cx="8.5" cy="18" r="2.3"/>',
 search:'<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
 add:'<path d="M5 12h14M12 5v14"/>',subtract:'<path d="M5 12h14"/>',check:'<path d="m4 12 5 5L20 6"/>',x:'<path d="m6 6 12 12M6 18 18 6"/>',
 cube:'<path d="m12 2 9 5v10l-9 5-9-5V7zm0 20V12L3 7m9 5 9-5"/>',
 filter:'<path d="M3 5h18l-7 8v5l-4 2v-7Z"/>',
 fit:'<path d="M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5"/>',
};
const ic=(id,size=17)=>'<svg width="'+size+'" height="'+size+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.75" aria-hidden="true">'+glyphs[id]+'</svg>';

 $$('[data-ico]').forEach(e=>e.insertAdjacentHTML('afterbegin',ic(e.dataset.ico)));
 const initialCamera={zoom:1,x:0,y:0,azimuth:-.45,elev:.56};
let dragMode='rotate',camera={...initialCamera};

 function sizeCanvas(canvas){
 const w=canvas.clientWidth,h=canvas.clientHeight,d=Math.min(3,Math.max(1,window.devicePixelRatio||1));
 if(w<1||h<1)return null;
 if(canvas.width!==Math.round(w*d)||canvas.height!==Math.round(h*d)){canvas.width=Math.round(w*d);canvas.height=Math.round(h*d)}
 const c=canvas.getContext('2d');c.setTransform(d,0,0,d,0,0);c.clearRect(0,0,w,h);return {c,w,h}
}
// These rotations reproduce each orthographic view, including the axis signs.
// Only the camera changes. Never filter, crop or slice the model to a plan.
const startAngles={top:[0,Math.PI/2],bottom:[0,-Math.PI/2],front:[0,0],
                   back:[Math.PI,0],left:[Math.PI/2,0],right:[-Math.PI/2,0]};
const trig=v=>Math.abs(v)<1e-14?0:v;
function projected(p){
 const [x,y,z]=p,a=camera.azimuth,e=camera.elev;
 switch($('view').value){
 case 'top':return [x,y,z];case 'bottom':return [x,-y,-z];case 'front':return [x,z,-y];case 'back':return [-x,z,y];case 'left':return [-y,z,-x];case 'right':return [y,z,x];
 default:{
  const ca=trig(Math.cos(a)),sa=trig(Math.sin(a)),ce=trig(Math.cos(e)),se=trig(Math.sin(e));
  const across=x*ca-y*sa,depth=x*sa+y*ca;
  return [across,depth*se+z*ce,-depth*ce+z*se]
 }
 }
}

 // Every configuration shares the same physical bounds. A preset changes
 // framing alone, never the list of links to draw.
 function projectionFrame(w,h,bounds=worldBounds){
  const pts=corners(bounds).map(projected);
  let x0=Infinity,y0=Infinity,x1=-Infinity,y1=-Infinity;
  for(const [x,y] of pts){x0=Math.min(x0,x);y0=Math.min(y0,y);x1=Math.max(x1,x);y1=Math.max(y1,y)}
  const factor=Math.max(.01,Math.min((w-(w<460?46:70))/Math.max(x1-x0,.01),(h-65)/Math.max(y1-y0,.01)));
  return {factor,midX:(x1+x0)/2,midY:(y1+y0)/2}
 }
 function transform(w,h,items){
  const {factor,midX,midY}=projectionFrame(w,h);
  const scale=factor*camera.zoom,u=midX-camera.x,v=midY-camera.y;
  const from=([x,y,z])=>[(x-u)*scale+w/2,h/2+6-(y-v)*scale,z],world=p=>from(projected(p));
  const pts=items.map((item,i)=>{
   const [a,b]=item.points.map(world);return {i,a,b,item,z:(a[2]+b[2])/2}
  });
  pts.sort((a,b)=>a.item.level-b.item.level||a.z-b.z);
  return {w,h,pts,from,world,scale,factor,u,v,midX,midY,items}
 }
 function unitStep(distance){
 const pow=Math.pow(10,Math.floor(Math.log10(distance||1)));
 return ([1,2,5,10].find(v=>pow*v>=distance)||10)*pow
}
function grid(c,g){
 const {w,h,scale,u,v}=g;
 const three=$('view').value==='3d',d=unitStep((w>550?72:46)/scale),step=d*scale;
 const xRef=w/2-u*scale,yRef=h/2+6+v*scale;
 c.font='10px "Segoe UI",system-ui,sans-serif';c.lineWidth=1;c.strokeStyle='#e5ebef';c.fillStyle='#668090';c.textAlign='center';
 if($('grid').checked&&!three){
  c.beginPath();
  for(let i=Math.ceil(-xRef/step);i<=(w-xRef)/step;i++){
   const x=Math.round(xRef+i*step)+.5;c.moveTo(x,0);c.lineTo(x,h-19);
   if(x>37&&x<w-48)c.fillText(nice(i*d,4),x,h-6)
  }
  c.textAlign='left';
  for(let j=Math.ceil((yRef-h)/step);j<=yRef/step;j++){
   const y=Math.round(yRef-j*step)+.5;c.moveTo(0,y);c.lineTo(w,y);
   if(y>14&&y<h-25)c.fillText(nice(j*d,4),5,y-4)
  }
  c.stroke();
  const [horizontal,vert]=({top:['X','Y'],bottom:['X','−Y'],front:['X','Z'],back:['−X','Z'],left:['−Y','Z'],right:['Y','Z']})[$('view').value];
  c.textAlign='right';c.fillText(horizontal+' (m)',w-6,h-6);c.textAlign='left';c.fillText(vert+' (m)',6,h-6)
 }else{
  c.strokeStyle='#7691a0';c.beginPath();c.moveTo(11,h-16);c.lineTo(11,h-10);c.lineTo(11+step,h-10);c.lineTo(11+step,h-16);c.stroke();c.fillText(nice(d,4)+' m',11+step/2,h-20)
 }
 if(three){
  const o=projected([0,0,0]),ox=46,oy=46;
  [[1,0,0],[0,1,0],[0,0,1]].forEach((p,j)=>{
   const [a,b]=projected(p);c.strokeStyle=c.fillStyle=['#c85941','#267c68','#336dc4'][j];c.beginPath();c.moveTo(ox,oy);c.lineTo(ox+24*a,oy-24*b);c.stroke();c.textAlign='center';c.fillText('XYZ'[j],ox+33*a,oy-33*b+3)
  })
 }
}

 function dot(c,x,y,r,fill,stroke,w=1.2){
 c.beginPath();c.arc(x,y,r,0,2*Math.PI);if(fill){c.fillStyle=fill;c.fill()}if(stroke){c.lineWidth=w;c.strokeStyle=stroke;c.stroke()}
}
function pipe(c,seg,col,width){
 const {a,b}=seg;
 c.strokeStyle=col;c.lineWidth=width;c.lineCap='round';
 if(Math.abs(a[0]-b[0])+Math.abs(a[1]-b[1])<.35){dot(c,a[0],a[1],width/2,col);return}
 c.beginPath();c.moveTo(a[0],a[1]);c.lineTo(b[0],b[1]);c.stroke()
}
function labels(c,g,model){
 if(!$('labels').checked)return;
 const {w,h}=g,blocks=$('view').value==='3d'?[[0,0,84,84]]:[[w-124,0,124,45]];
 c.textAlign='left';c.textBaseline='middle';c.font='600 11px "Segoe UI",system-ui,sans-serif';
 const tags=[];
 for(const n of model.nodes){
   if(!['tmv','demand','toilet','shower','basin'].includes(n.role)&&n.id!=='C0000')continue;
   const [x,y]=g.world([n.x,n.y,n.z]);
   if(x<-5||y<-5||x>w+4||y>h+4)continue;
   if(n.role==='tmv'){
    const local=n.id.includes('LOCAL'),central=n.id==='TMV_CENTRAL';
    if(!local&&!central&&camera.zoom<2.8)continue;
    tags.push({x,y,name:central?'Central TMV':local?'TMV '+n.id.split('_').pop():n.id,col:'#734eab',p:central?0:2,tmv:true})
   }else if(n.id==='C0000')tags.push({x,y,name:'Source',col:'#175da3',p:0});
   else tags.push({x,y,name:n.id,col:'#3a5366',p:3})
 }
 (model.pumps||[]).forEach(p=>{const [x,y]=g.world(p.point);tags.push({x,y,name:'Pump',col:'#558025',p:1})});
 tags.sort((a,b)=>a.p-b.p);
 for(const t of tags.slice().reverse()){
  if(t.tmv){c.save();c.translate(t.x,t.y);c.rotate(Math.PI/4);c.fillStyle=t.col;c.fillRect(-3.4,-3.4,6.8,6.8);c.strokeStyle='white';c.lineWidth=1;c.strokeRect(-3.4,-3.4,6.8,6.8);c.restore()}
  else if(t.p!==3)dot(c,t.x,t.y,4.5,t.col,'white');
  else dot(c,t.x,t.y,2.2,'white',t.col,1.25)
 }
 for(const {name,col,x,y,p} of tags){
   if(x<0||x>w||y<0||y>h)continue;
   const width=c.measureText(name).width+6,ht=15;
   const shifts=p===3?[[4,-17],[-width-4,-17],[5,1],[-width-4,1]]:[[6,-17],[5,3],[-width-5,-18],[-width-5,4],[-width/2,11],[-width/2,-26]];
   if(p===3&&camera.zoom<1.5&&w<560&&name!=='B1')continue;
   if(p===3&&camera.zoom<2&&w<640)continue;
   if(p===2&&camera.zoom<1.5&&w<560&&name!=='TMV 1')continue;
   if(p===3&&camera.zoom<1.18&&name.length>1&&name[0]!=='B'&&!['S1','S22','S7'].includes(name))continue;
   for(const [dx,dy] of shifts){
    const a=x+dx,b=y+dy;if(a<1||b<1||a+width>w-1||b+ht>h-18)continue;
    if(blocks.some(([u,v,ww,hh])=>a<u+ww+2&&u<a+width+2&&b<v+hh+1&&v<b+ht+1))continue;
    blocks.push([a,b,width,ht]);c.fillStyle='rgba(255,255,255,.87)';c.fillRect(a,b,width,ht);c.fillStyle=col;c.fillText(name,a+3,b+ht/2);break
   }
 }
 c.textBaseline='alphabetic'
}
const centre=({a,b})=>[(a[0]+b[0])/2,(a[1]+b[1])/2];

 function peakLabel(c,g,s){
  const segment=s.visible.find(v=>v.item.token===s.callout);
  if(!segment)return;
  const [x,y]=centre(segment);
  if(x<3||y<3||x>g.w-3||y>g.h-3)return;
  c.save();c.font='600 12px "Segoe UI",system-ui,sans-serif';c.textAlign='center';c.textBaseline='middle';
  const half=c.measureText(s.callout).width/2+9;
  const tx=clip(x+(x>g.w/2?16:-16),half,g.w-half);
  const ty=y+(y>g.h-54?-39:39),end=ty+(ty>y?-10:10);
  c.lineJoin='round';c.lineCap='round';
  c.beginPath();c.moveTo(x,y);c.lineTo(tx,end);
  c.strokeStyle='#fff';c.lineWidth=3.5;c.stroke();c.lineWidth=1.2;c.strokeStyle='#263d51';c.stroke();
  dot(c,x,y,4,'white','#fff',2);dot(c,x,y,3.3,segment.item.color,'#19374b',1.4);
  c.strokeStyle='#fffffff7';c.lineWidth=4;c.strokeText(s.callout,tx,ty);
  c.fillStyle='#15354a';c.fillText(s.callout,tx,ty);c.restore()
 }
 function paint(s,output=null){
  const f=sizeCanvas(s.canvas);if(!f)return;
  const {w,h}=f,c=output||f.c;
  const g=s.geo=transform(w,h,s.items);
  c.fillStyle='#fcfdfe';c.fillRect(0,0,w,h);grid(c,g);
  s.visible=g.pts.filter(({a,b})=>!(Math.min(a[0],b[0])>w+6||Math.min(a[1],b[1])>h+6||Math.max(a[0],b[0])< -6||Math.max(a[1],b[1])< -6));
  if(s.model&&$('shells').checked)drawEnvelopes(c,g,s.model);
  for(const seg of s.visible){
   const a=seg.item;
   const width=a.level===0?1.55:a.diameter?
     clip(Math.sqrt(a.diameter)*.72,1.45,11):
     a.width||clip(w/320,2.1,3.6)+clip((camera.zoom-1)*.4,0,2);
   seg.thickness=width;
   if(a.bright)pipe(c,seg,'#304663a6',width+1.5);
  }
  // Keep outlines behind adjacent sections so a continuous line stays continuous.
  for(const seg of s.visible)pipe(c,seg,seg.item.color,seg.thickness);
  if(s.model&&$('shells').checked&&$('labels').checked)tankLabels(c,g,s.model);
  if(s.model)labels(c,g,s.model);
  if(s.callout&&$('labels').checked)peakLabel(c,g,s);
  for(const seg of s.visible){
   const a=seg.item;
   if(!hover||hover.s!==s||hover.item.token!==a.token)continue;
   const col='#00746b',thick=6;
   pipe(c,seg,'white',thick+2);pipe(c,seg,col,thick);pipe(c,seg,a.color,Math.max(2,thick-3));
   if(!a.tank){const [x,y]=centre(seg);dot(c,x,y,7.5,null,'white',4);dot(c,x,y,7.5,null,col,2);dot(c,x,y,2.3,col,'white',.9)}
  }
 }
 function drawMaps(){for(const m of modes)paint(layers[m])}
 function queueMaps(){if(!drawFrame)drawFrame=requestAnimationFrame(()=>{drawFrame=0;drawMaps()})}
 function firstGeo(){return layers[modes[0]]?.geo}
 function hideTips(){
  tip.hidden=true;if(hover){const s=hover.s;hover=null;if(modes.includes(s.id))paint(s)}
 }
 function placeInfo(e,content){
  const w=innerWidth,h=innerHeight,x=e.clientX,y=e.clientY,margin=10,gap=18;
  const right=w-x>=x,space=(right?w-x:x)-margin-gap;
  tip.innerHTML=content;tip.hidden=false;
  tip.style.maxWidth=Math.max(120,Math.min(space<200?w-2*margin:space,338))+'px';
  tip.style.maxHeight=(h-2*margin)+'px';
  const tw=tip.offsetWidth,th=tip.offsetHeight;
  tip.style.left=clip(right?x+gap:x-gap-tw,margin,Math.max(margin,w-tw-margin))+'px';
  tip.style.top=clip(space<200?(y>h/2?y-th-gap:y+gap):y-th/2,margin,Math.max(margin,h-th-margin))+'px'
 }
 function focusBox(bounds){
  const g=firstGeo();if(!g)return;
  const local=projectionFrame(g.w,g.h,bounds);
  camera.x=g.midX-local.midX;camera.y=g.midY-local.midY;camera.zoom=clip(local.factor/g.factor,.6,400);
  overLabels();drawMaps()
 }
 function focusPipe(points){
  const g=firstGeo();if(!g)return;
  const [a,b]=points,q=a.map((x,i)=>(x+b[i])/2),[x,y]=projected(q);
  const len=Math.hypot(...a.map((x,i)=>x-b[i]));
  camera.x=g.midX-x;camera.y=g.midY-y;
  camera.zoom=clip(Math.min(g.w-80,g.h-65)/(Math.max(3,len*1.7)*g.factor),1,65);
  overLabels();drawMaps()
 }
 function fit(){
 if(document.getElementById('view')&&document.getElementById('view').value!=='room')document.getElementById('view').value='full';
 camera={...camera,zoom:1,x:0,y:0};hideTips();drawMaps()
}
function resetCamera(){
 if(document.getElementById('view')&&document.getElementById('view').value!=='room')document.getElementById('view').value='full';
 camera={...initialCamera};setTool('rotate');hideTips();drawMaps()
}
function mapCursor(){
 return $('view').value!=='3d'||dragMode==='pan'?'grab':dragMode==='rotate'?'crosshair':'zoom-in'
}
const cameraText=document.createElement('span');
const switch3D=document.createElement('button');
switch3D.type='button';
switch3D.textContent='Switch to 3D from this view';
function setTool(tool){
 dragMode=tool;
 const in3D=$('view').value==='3d';
 document.querySelector('.cameraModes').hidden=!in3D;
 $('cameraReset').hidden=!in3D;
 $$('[data-tool]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.tool===tool)));
 cameraText.textContent=in3D
  ? {rotate:'Drag to rotate · Shift-drag to pan · Scroll to zoom',pan:'Drag to move the network · Scroll to zoom',zoom:'Drag up to zoom in or down to zoom out'}[tool]
  : 'Drag to pan · Scroll to zoom · ';
 switch3D.hidden=in3D;
 for(const m of modes)layers[m].canvas.style.cursor=mapCursor();
 hideTips()
}
function setupCamera(){
 $('cameraHint').replaceChildren(cameraText,switch3D);
 switch3D.onclick=()=>{
  const projection=$('view');
  projection.value='3d';
  projection.dispatchEvent(new Event('change',{bubbles:true}));
  document.querySelector('[data-tool="rotate"]').focus({preventScroll:true})
 };
 $$('[data-tool]').forEach(b=>b.onclick=()=>setTool(b.dataset.tool));
 $('cameraFit').onclick=fit;
 $('cameraReset').onclick=resetCamera;
 $('cameraIn').onclick=()=>zoom(firstGeo(),1.55);
 $('cameraOut').onclick=()=>zoom(firstGeo(),1/1.55);
 let source=$('view').value,entry=null;
 $('view').onchange=()=>{
  const next=$('view').value;
  if(next===source)return;
  if(next==='3d'){
   entry={view:source,frame:{...camera}};
   const [azimuth,elev]=startAngles[source];
   camera={...camera,azimuth,elev}
  }else if(source==='3d'&&entry?.view===next)camera={...entry.frame};
  else camera={...initialCamera};
  source=next;setTool('rotate');drawMaps();if(next!=='3d'&&entry?.view!==next&&document.getElementById('view')&&document.getElementById('view').value!=='room')document.getElementById('view').value='full'
 };
 setTool('rotate')
}
// At full extent the bounding box follows the rotation. In a close-up, use
// the nearest point to the centre of the view as the pivot, so a pipe
// at a maximum stays under inspection while the camera turns.
function rotationPivot(g){
 if(camera.zoom===1&&!camera.x&&!camera.y)return null;
 let best=Infinity,pivot=null;
 for(const {a,b,i} of g.pts){
  const dx=b[0]-a[0],dy=b[1]-a[1],len2=dx*dx+dy*dy;
  const ax=a[0]-g.w/2,ay=a[1]-g.h/2-6;
  const t=len2?clip(-(dx*ax+dy*ay)/len2,0,1):.5;
  const x=ax+t*dx,y=ay+t*dy,d2=x*x+y*y;
  if(d2>=best)continue;
  const [p,q]=g.items[i].points;
  pivot={xyz:p.map((v,j)=>v+(q[j]-v)*t),x,y};best=d2;
  if(d2<1e-8)break
 }
 return pivot
}
function orbit(g,cam,pivot,da,de){
 camera.azimuth=cam.azimuth+da;camera.elev=cam.elev+de;
 if(!pivot)return;
 const {midX,midY,factor}=projectionFrame(g.w,g.h),[x,y]=projected(pivot.xyz);
 camera.zoom=clip(g.scale/factor,.6,400);
 camera.x=midX-x+pivot.x/(factor*camera.zoom);
 camera.y=midY-y-pivot.y/(factor*camera.zoom)
}

 function zoom(g,n,x=g.w/2,y=g.h/2+6){
 const prev=camera.zoom;camera.zoom=clip(prev*n,.6,400);
 camera.x+=(x-g.w/2)*(prev/camera.zoom-1)/g.scale;
 camera.y-=(y-g.h/2-6)*(prev/camera.zoom-1)/g.scale;
 hideTips();queueMaps()
}

 function hit(s,x,y){
  const best=new Map();
  for(const {a,b,item} of s.visible){
   if(!item.hoverable)continue;
   const dx=b[0]-a[0],dy=b[1]-a[1],t=clip(((x-a[0])*dx+(y-a[1])*dy)/(dx*dx+dy*dy||1),0,1);
   const d=Math.hypot(a[0]+t*dx-x,a[1]+t*dy-y);
   if(d>Math.max(7,(item.width||3)/2+3))continue;
   const dist=d-.45*item.level;
   if(!best.has(item.token)||best.get(item.token).dist>dist)best.set(item.token,{dist,depth:a[2]+t*(b[2]-a[2]),item})
  }
  const r=[...best.values()].sort((a,b)=>a.dist-b.dist||b.depth-a.depth);
  return r.filter(p=>p.dist<=r[0].dist+3).map(p=>p.item)
 }
 function mapEvents(m){
 const s=layers[m],c=s.canvas;
 let drag=null;
 const loc=e=>{const r=c.getBoundingClientRect();return [e.clientX-r.left,e.clientY-r.top]};
 c.tabIndex=0;
 c.onkeydown=e=>{
  if(e.ctrlKey||e.metaKey||e.altKey)return;
  const step={ArrowLeft:[-1,0],ArrowRight:[1,0],ArrowUp:[0,-1],ArrowDown:[0,1]}[e.key];
  if(step){
   const [dx,dy]=step;
   if(e.shiftKey&&$('view').value==='3d')orbit(s.geo,camera,rotationPivot(s.geo),dx*Math.PI/24,dy*Math.PI/24);
   else{camera.x+=dx*32/s.geo.scale;camera.y-=dy*32/s.geo.scale}
   hideTips();drawMaps()
  }else if(e.key==='+'||e.key==='=')zoom(s.geo,1.25);
  else if(e.key==='-')zoom(s.geo,.8);
  else if(e.key==='Home')fit();
  else return;
  e.preventDefault()
 };
 c.onpointerdown=e=>{
  if(drag||!(e.button===0||e.button===1))return;
  if(e.button===1)e.preventDefault();
  hideTips();c.setPointerCapture(e.pointerId);
  const [x,y]=loc(e),tool=e.shiftKey||e.button===1||$('view').value!=='3d'?'pan':dragMode;
  drag={id:e.pointerId,x,y,cam:{...camera},geo:s.geo,moved:false,tool}
 };
 c.onpointermove=e=>{
  const [x,y]=loc(e);
  if(drag){
   if(e.pointerId!==drag.id)return;
   const dx=x-drag.x,dy=y-drag.y;if(!drag.moved&&Math.hypot(dx,dy)<4)return;
   if(!drag.moved&&drag.tool==='rotate')drag.pivot=rotationPivot(drag.geo);
   drag.moved=true;c.style.cursor=drag.tool==='zoom'?'ns-resize':'grabbing';
   if(drag.tool==='pan'){
    camera.x=drag.cam.x+dx/drag.geo.scale;camera.y=drag.cam.y-dy/drag.geo.scale
   }else if(drag.tool==='zoom'){
    camera={...drag.cam};zoom(drag.geo,Math.exp(clip(-dy*.012,-7,7)),drag.x,drag.y);return
   }else orbit(drag.geo,drag.cam,drag.pivot,dx*.008,dy*.008);
   queueMaps();return
  }
  if(e.pointerType==='touch')return;
  const ask=hit(s,x,y);if(!ask.length){hideTips();c.style.cursor=mapCursor();return}
  c.style.cursor='help';const item=ask[0];
  if(hover?.s!==s||hover?.item!==item){
   hideTips();hover={s,item};paint(s)
  }
  placeInfo(e,item.tip()+(ask.length>1?'<div class="tipFine">'+ask.length+' nearby · zoom for detail</div>':''))
 };
 c.onpointerup=e=>{
  if(!drag||drag.id!==e.pointerId)return;
  const peek=!drag.moved&&e.pointerType==='touch';drag=null;c.style.cursor=mapCursor();hideTips();
  if(peek){
   const item=hit(s,...loc(e))[0];
   if(item){hover={s,item};paint(s);placeInfo(e,item.tip())}
  }
 };
 c.onpointercancel=c.onlostpointercapture=e=>{
  if(drag?.id===e.pointerId){drag=null;hideTips();c.style.cursor=mapCursor()}
 };
 c.onpointerleave=()=>{if(!drag)hideTips()};
 c.ondblclick=e=>{
   e.preventDefault();const [x,y]=loc(e);camera.x-=(x-s.geo.w/2)/s.geo.scale;camera.y+=(y-s.geo.h/2-6)/s.geo.scale;zoom(s.geo,2.4)
 };
 c.addEventListener('wheel',e=>{if(e.ctrlKey)return;e.preventDefault();if(drag)return;zoom(s.geo,Math.exp(clip(-e.deltaY*.0015,-.55,.55)),...loc(e))},{passive:false});
}

 function png(s){
  hideTips();
  const c=s.canvas,d=document.createElement('canvas'),r=2,w=c.clientWidth,h=c.clientHeight;
  const key=s.keyForPNG;
  const ctx=d.getContext('2d'),cells=[];
  let bars=0;
  if(key?.entries){
   ctx.font='12px system-ui';
   let x=14;
   for(const [colour,label] of key.entries){
    const span=ctx.measureText(label).width+31;
    if(x>14&&x+span>w-6){bars++;x=14}
    cells.push({x,row:bars,colour,label});x+=span;
   }
   bars++;
  }
  const extra=key?.stops?92:bars?58+bars*19:56;
  d.width=w*r;d.height=(h+extra)*r;
  ctx.scale(r,r);ctx.fillStyle='white';ctx.fillRect(0,0,w,h+extra);
  ctx.fillStyle='#152f43';ctx.font='600 14px system-ui';ctx.fillText(s.title,14,22,w-28);
  ctx.save();ctx.translate(0,32);paint(s,ctx);ctx.restore();paint(s);
  ctx.fillStyle='#395363';ctx.font='12px system-ui';
  if(key?.stops){
   const grad=ctx.createLinearGradient(14,0,w-14,0);
   for(const [pct,colour] of key.stops)grad.addColorStop(pct,colour);
   ctx.save();ctx.fillStyle=grad;ctx.fillRect(14,h+41,w-28,10);
   ctx.strokeStyle='#45677b77';ctx.strokeRect(14.5,h+41.5,w-29,9);ctx.restore();
   key.limits.forEach((name,j)=>{
    ctx.textAlign=['left','center','right'][j];
    ctx.fillText(name,[14,w/2,w-14][j],h+67,(w-30)/3);
   });
   ctx.textAlign='left';
  }
  for(const {x,row,colour,label} of cells){
   const y=h+40+row*19;
   ctx.fillStyle=colour;ctx.fillRect(x,y,11,9);
   ctx.fillStyle='#395363';ctx.fillText(label,x+16,y+9);
  }
  if(s.footer)ctx.fillText(s.footer,14,h+extra-8,w-28);
  d.toBlob(blob=>{const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=s.file+'.png';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),2000)})
 }
 function update(scenes,bounds){
  overLabels();worldBounds=bounds;modes=scenes.map(s=>s.id);
  $('cameraBar').hidden=!modes.length;
  for(const d of scenes){
   let s=layers[d.id];
   if(!s){
    const target=$(d.id),canvas=document.createElement('canvas');
    const btn=$('save'+d.id);
    target.replaceChildren(canvas);
    s=layers[d.id]={canvas};mapEvents(d.id);
    btn.onclick=()=>png(s)
   }
   Object.assign(s,d);s.canvas.setAttribute('aria-label',s.title);
   s.canvas.style.cursor=mapCursor();
  }
  drawMaps();window.mapReady=true
 }
 function roomView(){
  $('view').value='3d';$('view').onchange();
  camera={...initialCamera,azimuth:2.35,elev:.24};setTool('rotate');drawMaps()
 }
 function drawEnvelopes(c,g,model){
  const loc=new Map(model.nodes.map(n=>[n.id,n]));
  const tankPorts=model.tanks.map(t=>t.ports.filter(id=>loc.has(id)).map(id=>{
    const {x,y,z}=loc.get(id),d=Math.hypot(x-t.x,y-t.y),f=d>0?Math.min(1,t.radius_m/d):0;
    return [[x,y,z],[t.x+(x-t.x)*f,t.y+(y-t.y)*f,z]]
  }));
 c.save();c.lineWidth=1;c.fillStyle='#a1b6c548';c.strokeStyle='#6c91a9';
 for(const [idx,tank] of model.tanks.entries()){
  c.lineWidth=clip(g.scale*.045,1.3,4);
  for(const [p,q] of tankPorts[idx]){
   c.beginPath();c.moveTo(...g.world(p).slice(0,2));c.lineTo(...g.world(q).slice(0,2));c.stroke()
  }
  c.lineWidth=1;
  const rings=[tank.z0,tank.z1].map(z=>Array.from({length:32},(_,j)=>g.world([tank.x+tank.radius_m*Math.cos(j*Math.PI/16),tank.y+tank.radius_m*Math.sin(j*Math.PI/16),z])));
  for(const ring of rings){c.beginPath();ring.forEach(([x,y])=>c.lineTo(x,y));c.closePath();c.fill();c.stroke()}
  const edge=rings[0].reduce((acc,q,j)=>q[0]<rings[0][acc][0]?j:acc,0),other=(edge+16)%32;
  c.beginPath();for(const i of [edge,other]){c.moveTo(...rings[0][i].slice(0,2));c.lineTo(...rings[1][i].slice(0,2))}c.stroke()
 }
 c.restore()
}
function tankLabels(c,g,model){
 c.save();
 for(const tank of model.tanks){
  if(g.scale*tank.radius_m>=27){
   const [x,y]=g.world([tank.x,tank.y,(tank.z0+tank.z1)/2]);
   c.save();c.font='600 11px "Segoe UI",system-ui,sans-serif';c.textAlign='center';c.textBaseline='middle';
   c.lineJoin='round';c.lineWidth=2.5;c.strokeStyle='#f9fbfced';c.strokeText(tank.id,x,y);
   c.fillStyle='#425c72';c.fillText(tank.id,x,y);c.restore()
  }
 }
 c.restore()
}
 setupCamera();
 $('grid').onchange=drawMaps;
 window.addEventListener('resize',()=>{overLabels();queueMaps()});
 window.addEventListener('scroll',hideTips,{passive:true});
 window.addEventListener('keydown',e=>{if(e.key==='Escape')hideTips()});
 return {update,fit,resetCamera,focusPipe,focusBox,drawMaps,roomView,get state(){return {...camera}},get scenes(){return modes.map(m=>layers[m])}}
})();
const settings=document.getElementById('settings'), menu=document.getElementById('menu');
function showSettings(on){
 menu.hidden=!on;settings.setAttribute('aria-expanded',String(on))
}
settings.onclick=()=>showSettings(menu.hidden);
document.addEventListener('pointerdown',e=>{if(!menu.hidden&&!e.target.closest('.display'))showSettings(false)});
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!menu.hidden){showSettings(false);settings.focus()}});
