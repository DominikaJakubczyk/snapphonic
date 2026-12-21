'use strict';

window.SnapphonicAcoustic=(()=>{
  const model=window.SnapphonicAcousticModel;
  const NS='http://www.w3.org/2000/svg';
  const MOTOR_COLOR={Z:'#0f8f78',A:'#6a4ce2',B:'#e06a1c'};
  const STRONGER=['#f3cfc8','#e9a08f','#d3604f','#94291f'];
  const WEAKER=['#cfdff4','#97bde8','#4f8cd4','#1c57a3'];
  const NEUTRAL='#eeebf3';
  const STEPS=[6,12,18,24];
  let WIDTH=640,HEIGHT=292;
  const MARGIN={left:72,right:20,top:16,bottom:44};
  const state={view:'equalize',motor:'A',device:null,failed:false,loading:false,key:null,hover:null,
    mounted:false,context:null,nodes:{},locale:null,retryAt:0,identity:null,generation:0,pending:false,activeIdentity:null};

  const t=(key,vars)=>I18N.t(key,vars);
  const el=(tag,attributes={},...children)=>{
    const node=document.createElement(tag);
    for(const [name,value] of Object.entries(attributes)){
      if(value===null||value===undefined||value===false)continue;
      if(name==='class')node.className=value;
      else if(name.startsWith('on')&&typeof value==='function')node.addEventListener(name.slice(2),value);
      else node.setAttribute(name,value===true?'':String(value));
    }
    for(const child of children)if(child!==null&&child!==undefined)node.append(child);
    return node;
  };
  const svg=(tag,attributes={},...children)=>{
    const node=document.createElementNS(NS,tag);
    for(const [name,value] of Object.entries(attributes))node.setAttribute(name,String(value));
    for(const child of children)if(child!==null&&child!==undefined)node.append(child);
    return node;
  };
  const decimal=(value,digits=1)=>{
    const text=Number(value).toFixed(digits).replace('-','−');
    return I18N.language==='pl'?text.replace('.',','):text;
  };
  const hertz=value=>value>=995?decimal(value/1000,1)+' kHz':String(Math.round(value))+' Hz';
  const measure=()=>{
    const available=Math.round(state.nodes.wrap?.clientWidth||0);
    const width=Math.max(300,Math.min(780,available||640));
    if(width===WIDTH)return false;
    WIDTH=width;
    HEIGHT=width<460?Math.max(262,Math.round(width*.76)):Math.round(width*.42)+26;
    return true;
  };
  const logX=(hz,low,high)=>MARGIN.left+(Math.log2(hz/low)/Math.log2(high/low))*(WIDTH-MARGIN.left-MARGIN.right);
  const scaleY=(value,low,high)=>HEIGHT-MARGIN.bottom-(value-low)/(high-low)*(HEIGHT-MARGIN.top-MARGIN.bottom);

  function source(){return state.device??model.preview;}
  function equalization(){return model.equalization(source());}
  const live=()=>state.device!==null;

  function mount(){
    const card=document.getElementById('acousticCard');
    if(!card)return false;
    if(state.mounted&&state.locale===I18N.language)return true;
    const tabs=el('div',{class:'acoustic-tabs',role:'tablist'});
    const tabEqualize=el('button',{type:'button',class:'acoustic-tab',role:'tab','aria-selected':'true'});
    const tabBands=el('button',{type:'button',class:'acoustic-tab',role:'tab','aria-selected':'false'});
    tabEqualize.addEventListener('click',()=>setView('equalize'));
    tabBands.addEventListener('click',()=>setView('bands'));
    tabs.append(tabEqualize,tabBands);
    const title=el('strong'),description=el('p'),mode=el('span',{class:'acoustic-mode'});
    const head=el('div',{class:'acoustic-head'},el('div',{},title,description),mode);
    const motors=el('div',{class:'acoustic-motors',role:'group'});
    const motorButtons={};
    for(const motor of model.MOTORS){
      const button=el('button',{type:'button',class:'acoustic-motor',style:`--motor:${MOTOR_COLOR[motor]}`},motor);
      button.addEventListener('click',()=>{state.motor=motor;state.hover=null;render();});
      motorButtons[motor]=button;
      motors.append(button);
    }
    const chart=svg('svg',{class:'acoustic-chart',viewBox:`0 0 ${WIDTH} ${HEIGHT}`,role:'img',tabindex:'0'});
    const tip=el('div',{class:'acoustic-tip',role:'status','aria-live':'polite',hidden:''});
    const wrap=el('div',{class:'acoustic-chart-wrap'},chart,tip);
    const legend=el('div',{class:'acoustic-legend'});
    const summary=el('p',{class:'acoustic-summary'});
    const note=el('p',{class:'acoustic-note'});
    const unsupported=el('p',{class:'acoustic-note'});
    const combos=el('details',{class:'acoustic-details'},el('summary'),el('p',{class:'acoustic-note'}));
    const table=el('details',{class:'acoustic-details'},el('summary'),el('div',{class:'acoustic-table-wrap'}));
    const body=el('div',{class:'acoustic'},head,el('div',{class:'acoustic-controls'},tabs,motors),wrap,legend,summary,note,unsupported,combos,table);
    card.replaceChildren(body);
    state.observer?.disconnect();
    state.observer=new ResizeObserver(()=>{if(measure())renderChart();});
    state.observer.observe(wrap);
    chart.addEventListener('pointermove',event=>pointer(event));
    chart.addEventListener('pointerleave',()=>{state.hover=null;renderChart();});
    chart.addEventListener('keydown',event=>keyboard(event));
    chart.addEventListener('blur',()=>{state.hover=null;renderChart();});
    table.addEventListener('toggle',()=>{if(table.open)renderTable();});
    state.nodes={tabEqualize,tabBands,title,description,mode,motors,motorButtons,chart,tip,wrap,legend,summary,note,unsupported,
      combos,table};
    state.mounted=true;
    state.locale=I18N.language;
    return true;
  }
  function setView(view){
    if(state.view===view)return;
    state.view=view;
    state.hover=null;
    render();
  }
  function notesWithX(){
    if(state.view==='equalize'){
      const data=equalization();
      return (data?.rows??[]).map(row=>({note:row.note,x:logX(row.hz,38,365),y:scaleY(row.value,...range(data)),row}));
    }
    const split=HEIGHT*.43;
    return model.spectrum(state.motor).map(row=>({note:row.note,x:logX(row.hz,38,365),y:split*.6,row}));
  }
  function range(data){
    let low=data.target,high=data.target;
    for(const row of data.rows){
      low=Math.min(low,row.value,...(row.range??[]));
      high=Math.max(high,row.value,...(row.range??[]));
    }
    return [Math.floor((low-2)/5)*5,Math.ceil((high+2)/5)*5];
  }
  function pointer(event){
    const box=state.nodes.chart.getBoundingClientRect();
    const x=(event.clientX-box.left)/box.width*WIDTH,y=(event.clientY-box.top)/box.height*HEIGHT;
    let best=null;
    for(const candidate of notesWithX()){
      const distance=(candidate.x-x)**2+((candidate.y-y)*.5)**2;
      if(best===null||distance<best.distance)best={...candidate,distance};
    }
    state.hover=best&&best.distance<3600?best.note:null;
    renderChart();
  }
  function keyboard(event){
    const items=notesWithX().map(item=>item.note).filter((note,index,array)=>array.indexOf(note)===index).sort((a,b)=>a-b);
    if(!items.length)return;
    let index=items.indexOf(state.hover);
    if(event.key==='ArrowRight')index=Math.min(items.length-1,index<0?0:index+1);
    else if(event.key==='ArrowLeft')index=Math.max(0,index<0?items.length-1:index-1);
    else if(event.key==='Escape')index=-1;
    else return;
    event.preventDefault();
    state.hover=index<0?null:items[index];
    renderChart();
  }
  function gridLine(chart,y,text,width=1){
    chart.append(svg('line',{class:'acoustic-grid',x1:MARGIN.left,x2:WIDTH-MARGIN.right,y1:y,y2:y}));
    chart.append(svg('text',{class:'acoustic-axis-text',x:MARGIN.left-8,y:y+4,'text-anchor':'end'},text));
  }
  function axisTitle(chart,text,x,y,rotate){
    chart.append(svg('text',{class:'acoustic-axis-title',x,y,'text-anchor':'middle',...(rotate?{transform:`rotate(-90 ${x} ${y})`}:{})},text));
  }
  function xTicks(chart,ticks,low,high){
    for(const tick of ticks){
      const x=logX(tick,low,high);
      chart.append(svg('line',{class:'acoustic-tick',x1:x,x2:x,y1:HEIGHT-MARGIN.bottom,y2:HEIGHT-MARGIN.bottom+5}));
      chart.append(svg('text',{class:'acoustic-axis-text',x,y:HEIGHT-MARGIN.bottom+18,'text-anchor':'middle'},hertz(tick)));
    }
  }
  const dense=()=>WIDTH<460;
  function marker(x,y,row){
    const color=MOTOR_COLOR[row.motor];
    if(row.limited==='quiet'||row.limited==='loud'){
      const size=dense()?4.5:6.5,points=row.limited==='quiet'?
        `${x-size},${y-size*.6} ${x+size},${y-size*.6} ${x},${y+size}`:
        `${x-size},${y+size*.6} ${x+size},${y+size*.6} ${x},${y-size}`;
      return svg('polygon',{class:'acoustic-marker',points,fill:color});
    }
    return svg('circle',{class:'acoustic-marker',cx:x,cy:y,r:dense()?3.2:4.5,fill:color});
  }
  function drawEqualization(chart){
    const data=equalization();
    chart.replaceChildren();
    if(!data){
      chart.append(svg('text',{class:'acoustic-empty',x:WIDTH/2,y:HEIGHT/2,'text-anchor':'middle'},t('acoustic.noData')));
      return;
    }
    const [low,high]=range(data);
    const step=high-low>50?10:5;
    for(let value=Math.ceil(low/step)*step;value<=high;value+=step)gridLine(chart,scaleY(value,low,high),decimal(value,0));
    xTicks(chart,WIDTH<460?[50,100,200,300]:[50,75,100,150,200,300],38,365);
    axisTitle(chart,t('acoustic.axisFrequency')+' [Hz]',(MARGIN.left+WIDTH-MARGIN.right)/2,HEIGHT-4,false);
    axisTitle(chart,t('acoustic.axisRelative'),12,HEIGHT/2-10,true);
    const targetY=scaleY(data.target,low,high);
    chart.append(svg('line',{class:'acoustic-target',x1:MARGIN.left,x2:WIDTH-MARGIN.right,y1:targetY,y2:targetY}));
    const line=[];
    for(const row of data.rows){
      const x=logX(row.hz,38,365);
      if(row.range){
        const top=scaleY(row.range[1],low,high),bottom=scaleY(row.range[0],low,high);
        const width=dense()?3:5;
        chart.append(svg('rect',{class:'acoustic-range',x:x-width/2,y:top,width,height:Math.max(2,bottom-top),rx:2,fill:MOTOR_COLOR[row.motor]}));
      }
    }
    let previous=null;
    for(const row of data.rows){
      const x=logX(row.hz,38,365),y=scaleY(row.value,low,high);
      line.push((previous!==null&&row.note-previous===1?'L':'M')+x.toFixed(1)+' '+y.toFixed(1));
      previous=row.note;
    }
    chart.append(svg('path',{class:'acoustic-result',d:line.join(' ')}));
    for(const row of data.rows)chart.append(marker(logX(row.hz,38,365),scaleY(row.value,low,high),row));
    chart.append(svg('text',{class:'acoustic-target-text',x:WIDTH-MARGIN.right,y:MARGIN.top-4,'text-anchor':'end'},t('acoustic.tipTarget',{value:decimal(data.target)})));
    if(state.hover!==null){
      const row=data.rows.find(item=>item.note===state.hover);
      if(row)hoverEqualization(chart,row,data,low,high);
    }
  }
  function hoverEqualization(chart,row,data,low,high){
    const x=logX(row.hz,38,365),y=scaleY(row.value,low,high);
    chart.append(svg('line',{class:'acoustic-cross',x1:x,x2:x,y1:MARGIN.top,y2:HEIGHT-MARGIN.bottom}));
    chart.append(svg('circle',{class:'acoustic-focus',cx:x,cy:y,r:7}));
    const lines=[
      ['strong',t('acoustic.tip',{note:model.noteName(row.note),hz:decimal(row.hz,row.hz<100?1:0)})],
      ['key',row.motor,row.motor+' · '+decimal(row.level*100,0)+'%'],
      ['plain',t('acoustic.tipRelative',{value:decimal(row.value)})],
      ['plain',t('acoustic.tipTarget',{value:decimal(data.target)})],
    ];
    if(row.range)lines.push(['plain',t('acoustic.tipRange',{low:decimal(row.range[0]),high:decimal(row.range[1])})]);
    if(row.f0!==null&&row.f0!==undefined)lines.push(['plain',t('acoustic.tipF0',{value:decimal(row.f0)})]);
    lines.push(['plain',t('acoustic.class.'+row.pitch)]);
    if(row.limited)lines.push(['plain',t('acoustic.limited.'+row.limited)]);
    showTip(x/WIDTH*100,y/HEIGHT*100,lines);
  }
  const TOP_HEIGHT=.43;
  function cellColor(value){
    if(value===null)return null;
    const size=Math.abs(value);
    const index=STEPS.findIndex(step=>size<=step);
    if(size<STEPS[0])return NEUTRAL;
    const color=(value>0?STRONGER:WEAKER)[index===-1?3:index];
    return color;
  }
  function plotX(hz){return logX(hz,38,365);}
  function topScale(level,low=-60,high=0){
    const bottom=HEIGHT*TOP_HEIGHT-10;
    return bottom-(level-low)/(high-low)*(bottom-MARGIN.top);
  }
  function columnWidth(){return Math.max(5,(plotX(2**(1/12)*100)-plotX(100))-2);}
  function drawBands(chart){
    chart.replaceChildren();
    const rows=model.spectrum(state.motor);
    const areaBottom=HEIGHT*TOP_HEIGHT-10;
    for(const value of [-60,-40,-20,0]){
      chart.append(svg('line',{class:'acoustic-grid',x1:MARGIN.left,x2:WIDTH-MARGIN.right,y1:topScale(value),y2:topScale(value)}));
      chart.append(svg('text',{class:'acoustic-axis-text',x:MARGIN.left-8,y:topScale(value)+4,'text-anchor':'end'},decimal(value,0)));
    }
    axisTitle(chart,t('acoustic.axisReference'),14,(MARGIN.top+areaBottom)/2,true);
    const bars=[];
    for(const row of rows){
      if(row.low===null||row.high===null)continue;
      const x=plotX(row.hz);
      bars.push(svg('rect',{class:'acoustic-range',x:x-2.5,y:topScale(row.high),width:5,
        height:Math.max(2,topScale(row.low)-topScale(row.high)),rx:2,fill:'#6a4ce2'}));
    }
    chart.append(...bars);
    const line=[];
    let last=null;
    for(const row of rows){
      if(row.f0===null){last=null;continue;}
      line.push((last!==null&&row.note-last===1?'L':'M')+plotX(row.hz).toFixed(1)+' '+topScale(row.f0).toFixed(1));
      last=row.note;
    }
    chart.append(svg('path',{class:'acoustic-line',d:line.join(' '),stroke:'#4733a8'}));
    const after=live()?model.fundamentalAfter(state.device,state.motor):[];
    if(after.length>1){
      const path=[];
      let previous=null;
      for(const point of after){
        path.push((previous!==null&&point.note-previous===1?'L':'M')+plotX(point.hz).toFixed(1)+' '+topScale(point.level).toFixed(1));
        previous=point.note;
      }
      chart.append(svg('path',{class:'acoustic-line device',d:path.join(' ')}));
    }
    const left=MARGIN.left,right=WIDTH-MARGIN.right,top=HEIGHT*TOP_HEIGHT+12,height=HEIGHT-MARGIN.bottom-top;
    const orders=[6,5,4,3,2];
    const rowHeight=height/orders.length;
    for(const [index,order] of orders.entries()){
      const y=top+index*rowHeight,center=y+rowHeight/2;
      chart.append(svg('text',{class:'acoustic-axis-text strong',x:left-8,y:dense()?center+4:center-1,'text-anchor':'end'},'×'+order));
      if(!dense())chart.append(svg('text',{class:'acoustic-range-text',x:left-8,y:center+10,'text-anchor':'end'},hertz(model.noteHz(28)*order)+'–'+hertz(model.noteHz(65)*order)));
    }
    for(const row of rows){
      for(const [index,order] of orders.entries()){
        const value=row.levels[order-2];
        const color=cellColor(value);
        const x=plotX(row.hz)-columnWidth()/2,y=top+index*rowHeight+1;
        if(color)chart.append(svg('rect',{class:'acoustic-cell',x,y,width:columnWidth(),height:rowHeight-2,rx:2,fill:color}));
        else chart.append(svg('rect',{class:'acoustic-cell-missing',x,y,width:columnWidth(),height:rowHeight-2,rx:2}));
      }
    }
    for(const tick of WIDTH<460?[50,100,200,300]:[50,75,100,150,200,300]){
      const x=plotX(tick);
      chart.append(svg('line',{class:'acoustic-tick',x1:x,x2:x,y1:HEIGHT-MARGIN.bottom,y2:HEIGHT-MARGIN.bottom+5}));
      chart.append(svg('text',{class:'acoustic-axis-text',x,y:HEIGHT-MARGIN.bottom+18,'text-anchor':'middle'},hertz(tick)));
    }
    axisTitle(chart,t('acoustic.axisFrequency')+' [Hz]',(left+right)/2,HEIGHT-4,false);
    if(state.hover!==null)hoverBands(chart,rows,after);
  }
  function hoverBands(chart,rows,after){
    const row=rows.find(item=>item.note===state.hover);
    if(!row)return;
    const x=plotX(row.hz);
    chart.append(svg('rect',{class:'acoustic-column',x:x-columnWidth()/2-1,y:MARGIN.top-4,width:columnWidth()+2,height:HEIGHT-MARGIN.bottom-MARGIN.top+8,rx:3}));
    const parts=[['strong',t('acoustic.tip',{note:model.noteName(row.note),hz:decimal(row.hz,row.hz<100?1:0)})]];
    if(row.f0!==null)parts.push(['plain',t('acoustic.tipF0',{value:decimal(row.f0)})]);
    if(row.low!==null)parts.push(['plain',t('acoustic.tipRange',{low:decimal(row.low),high:decimal(row.high)})]);
    row.levels.forEach((value,index)=>{
      const order=index+2;
      if(value!==null)parts.push(['cell',cellColor(value)??NEUTRAL,t('acoustic.harmonic',{order})+' '+hertz(row.hz*order),decimal(value,1)]);
    });
    const measured=after.find(point=>point.note===row.note);
    if(measured)parts.push(['plain',t('acoustic.legendDevice')+': '+decimal(measured.level)+' dBFS']);
    showTip(x/WIDTH*100,topScale(row.f0??row.high??-40)/HEIGHT*100,parts);
  }
  function showTip(left,top,lines){
    const {tip}=state.nodes;
    tip.replaceChildren();
    for(const line of lines){
      if(line[0]==='strong')tip.append(el('strong',{},line[1]));
      else if(line[0]==='key')tip.append(el('span',{class:'acoustic-tip-key'},el('i',{style:`background:${MOTOR_COLOR[line[1]]}`}),line[2]));
      else if(line[0]==='cell')tip.append(el('span',{class:'acoustic-tip-row'},el('i',{class:'box',style:`background:${line[1]}`}),el('b',{},line[3]+' dB'),' '+line[2]));
      else tip.append(el('span',{class:'acoustic-tip-row'},line[1]));
    }
    tip.hidden=false;
    tip.style.setProperty('--tip-x',left+'%');
    tip.style.setProperty('--tip-y',top+'%');
    tip.classList.toggle('flip',left>58);
  }
  function renderChart(){
    const {chart,tip}=state.nodes;
    if(!chart)return;
    measure();
    chart.setAttribute('viewBox',`0 0 ${WIDTH} ${HEIGHT}`);
    tip.hidden=true;
    if(state.view==='equalize')drawEqualization(chart);
    else drawBands(chart);
    chart.setAttribute('aria-label',t('acoustic.panelAria'));
  }
  function key(color,text,shape='line'){
    return el('span',{class:'acoustic-key'},el('i',{class:'acoustic-key-'+shape,style:`background:${color}`}),text);
  }
  function renderLegend(){
    const {legend}=state.nodes;
    legend.replaceChildren();
    if(state.view==='equalize'){
      const used=new Set((equalization()?.rows??[]).map(row=>row.motor));
      const names={Z:'legendZ',A:'legendA',B:'legendB'};
      for(const motor of model.MOTORS)if(used.has(motor))legend.append(key(MOTOR_COLOR[motor],t('acoustic.'+names[motor]),'dot'));
      legend.append(key('#a49bb5',t(live()?'acoustic.legendRange':'acoustic.legendRangePreview'),'bar'),key('#3f3762',t('acoustic.legendTarget'),'dash'));
      legend.append(el('span',{class:'acoustic-key'},t('acoustic.legendQuiet')),el('span',{class:'acoustic-key'},t('acoustic.legendLoud')));
    }else{
      legend.append(key('#4733a8',t('acoustic.legendF0'),'line'),key('#6a4ce2',t('acoustic.legendBand'),'bar'));
      if(live()&&model.fundamentalAfter(state.device,state.motor).length>1)legend.append(key('#292545',t('acoustic.legendDevice'),'dash'));
      const scale=el('span',{class:'acoustic-scale'});
      scale.append(el('span',{class:'acoustic-scale-label'},t('acoustic.scaleWeaker')));
      for(const [index,color] of [...WEAKER].reverse().entries())scale.append(el('i',{style:`background:${color}`,title:'−'+STEPS[3-index]+' dB'}));
      scale.append(el('i',{style:`background:${NEUTRAL}`}));
      for(const [index,color] of STRONGER.entries())scale.append(el('i',{style:`background:${color}`,title:'+'+STEPS[index]+' dB'}));
      scale.append(el('span',{class:'acoustic-scale-label'},t('acoustic.scaleStronger')));
      legend.append(el('span',{class:'acoustic-key'},t('acoustic.scaleTitle')),scale);
    }
  }
  function renderSummary(){
    const {summary,note,unsupported,combos,mode}=state.nodes;
    const data=equalization();
    summary.textContent='';
    summary.hidden=state.view!=='equalize'||!data;
    if(data&&state.view==='equalize'){
      let text=t('acoustic.summary',{target:decimal(data.target),ok:data.within,total:data.rows.length,limit:decimal(data.limit,0)});
      if(data.quiet||data.loud)text+=t(live()?'acoustic.summaryLimited':'acoustic.summaryLimitedPreview',{quiet:data.quiet,loud:data.loud});
      if(data.approximate)text+=t('acoustic.summaryApproximate',{count:data.approximate});
      summary.textContent=text;
    }
    mode.textContent=state.loading?t('acoustic.refreshing'):live()?t('acoustic.modeDevice'):t('acoustic.modePreview');
    mode.classList.toggle('live',live());
    note.textContent=(state.failed&&!live()?t('acoustic.unavailable')+' '+t('acoustic.reference'):t('acoustic.reference'))+(state.device?.loudness_reference?' · '+state.device.loudness_reference.name+' (MIN/MAX)':'');
    unsupported.textContent=t('acoustic.unsupported');
    const [title,body]=[combos.querySelector('summary'),combos.querySelector('p')];
    title.textContent=t('acoustic.combinationsTitle');
    body.textContent=t('acoustic.combinations');
  }
  function renderTable(){
    const container=state.nodes.table.querySelector('.acoustic-table-wrap');
    const table=el('table',{class:'acoustic-table'});
    const head=el('tr');
    for(const column of ['colNote','colHz','colMotor','colLevel','colRelative','colFundamental','colDeviation','colNotes'])
      head.append(el('th',{scope:'col'},t('acoustic.'+column)));
    table.append(el('thead',{},head));
    const body=el('tbody');
    for(const row of model.table(source())){
      const tr=el('tr');
      const cells=[model.noteName(row.note),decimal(row.hz,1)];
      const chosen=row.chosen;
      if(chosen){
        cells.push(chosen.motor,decimal(chosen.level*100,0)+'%',decimal(chosen.weighted),
          chosen.f0===null?'—':decimal(chosen.f0),decimal(chosen.deviation));
        const notes=[t('acoustic.status.'+(live()?chosen.status:'preview')),t('acoustic.class.'+chosen.class)];
        if(chosen.limited)notes.push(t('acoustic.limited.'+chosen.limited));
        for(const flag of chosen.flags??[])notes.push(t('acoustic.flag.'+flag));
        cells.push(notes.join(', '));
      }else{
        cells.push('—','—','—','—','—');
        const reasons=[...new Set(model.MOTORS.map(motor=>{
          const reason=row.states[motor]?.reason;
          return reason?motor+': '+t('acoustic.reason.'+reason):null;
        }).filter(Boolean))];
        cells.push(reasons.join('; ')||'—');
      }
      for(const cell of cells)tr.append(el('td',{},cell));
      body.append(tr);
    }
    table.append(body);
    container.replaceChildren(table);
  }
  function render(){
    if(!mount())return;
    document.getElementById('tuningDialog')?.classList.toggle('acoustic-ready',live());
    const n=state.nodes;
    n.title.textContent=t('tuning.graphTitle');
    n.description.textContent=t(live()?'tuning.graphDescription':'acoustic.previewDescription');
    n.tabEqualize.textContent=t('acoustic.tabEqualize');
    n.tabBands.textContent=t('acoustic.tabBands');
    n.tabEqualize.setAttribute('aria-selected',String(state.view==='equalize'));
    n.tabBands.setAttribute('aria-selected',String(state.view==='bands'));
    n.motors.hidden=state.view!=='bands';
    n.motors.setAttribute('aria-label',t('acoustic.motorChoice'));
    for(const motor of model.MOTORS){
      n.motorButtons[motor].setAttribute('aria-pressed',String(state.motor===motor));
      n.motorButtons[motor].title=t('acoustic.'+({Z:'legendZ',A:'legendA',B:'legendB'})[motor]);
    }
    n.table.querySelector('summary').textContent=t('acoustic.table');
    renderLegend();
    renderSummary();
    renderChart();
    if(n.table.open)renderTable();
  }
  async function fetchDevice(context){
    const {invoke,selected,trusted,installed}=context??{};
    if(invoke){
      if(!selected||!trusted||!installed)return null;
      const result=await invoke('ssh_manage',{ip:selected.ip,serial:selected.serial,
        credentials:{useDefault:true,username:'lava',password:null},action:'acoustic'});
      return result?.acoustic??null;
    }
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),8000);
    try{
      const response=await fetch('/api/v1/acoustic',{signal:controller.signal,cache:'no-store'});
      return response.ok?await response.json():null;
    }finally{clearTimeout(timer);}
  }
  const contextIdentity=context=>[
    context?.selected?.ip??'',context?.selected?.serial??'',
    context?.calibration?.profile?.ready===true?'ready':'not-ready',
    context?.calibration?.profile?.printer_serial??'',context?.calibration?.run_id??'',
    context?.calibration?.profile?.notes??'',context?.invoke?'native':'web',
    context?.trusted?'trusted':'untrusted',context?.installed?'installed':'not-installed'
  ].join('|');
  async function refresh(force=false){
    const context=state.context;
    if(!context||!model.reference)return;
    const profileReady=context.calibration?.profile?.ready===true;
    const identity=state.identity;
    if(!profileReady){
      if(state.key!==''||state.device){state.key='';state.device=null;state.failed=false;render();}
      state.retryAt=0;
      return;
    }
    if(state.loading){
      if(force||state.activeIdentity!==identity)state.pending=true;
      return;
    }
    if(!force&&(state.key===identity||Date.now()<state.retryAt))return;
    state.loading=true;
    state.activeIdentity=identity;
    renderIfMounted();
    try{
      const result=await fetchDevice(context);
      if(identity!==state.identity)return;
      const reference=result?.reference;
      const valid=result?.ready===true
        &&reference?.id===model.reference.reference_id
        &&reference?.version===model.reference.reference_version
        &&reference?.sha256===window.SNAPPHONIC_ACOUSTIC_REFERENCE_SHA256
        &&result.device?.notes&&typeof result.device.notes==='object'
        &&Object.keys(result.device.notes).length>0
        &&model.finite(result.device.target);
      state.device=valid?result.device:null;
      state.failed=!valid;
      state.key=valid?identity:'';
      state.retryAt=valid?0:Date.now()+20000;
    }catch{
      if(identity===state.identity){
        state.device=null;
        state.failed=true;
        state.key='';
        state.retryAt=Date.now()+20000;
      }
    }finally{
      state.loading=false;
      state.activeIdentity=null;
      state.hover=null;
      const pending=state.pending||identity!==state.identity;
      state.pending=false;
      render();
      if(pending)refresh(true);
    }
  }
  function renderIfMounted(){if(state.mounted)render();}

  function update(context,force=false){
    const identity=contextIdentity(context);
    if(identity!==state.identity){
      state.identity=identity;
      state.generation++;
      state.device=null;
      state.failed=false;
      state.key='';
      state.retryAt=0;
    }
    state.context=context;
    if(!document.getElementById('acousticCard'))return;
    render();
    refresh(force);
  }

  return {update,render,get state(){return state;}};
})();

window.SnapphonicTuningLive=(()=>{
  const NS='http://www.w3.org/2000/svg';
  // Single motors keep their colours; map-max tuning plays notes with mixes from the motor map.
  const COLOR={Z:'#0f8f78',A:'#6a4ce2',B:'#e06a1c',AB:'#2f62d8',AZ:'#8a4fd0',BZ:'#c2621a',ABZ:'#1f8a4c'};
  const MOTORS=['ABZ','AB','AZ','BZ','Z','A','B'];
  const STAGES=[{name:'max_scan',counted:true},{name:'solo_z',motor:'Z'},{name:'solo_a',motor:'A'},{name:'solo_b',motor:'B'},{name:'analysis'},{name:'save'}];
  const VIEWS=['level','pitch','harmonics'];
  const LOW=38,MARGIN={left:52,right:24,top:26,bottom:36};
  let HIGH=365;
  const motorName=motor=>motor.length>1?motor.split('').join('+'):t('tuning.live.motor.'+motor);
  const state={view:'level',run:null,serial:null,data:null,points:[],map:false,seen:new Map(),fresh:new Map(),focus:null,
    keyboard:false,table:false,width:640,height:280,locale:null,nodes:null,scale:null,baseKey:'',panelKey:'',
    stale:false,lost:false,lastOk:0,latestSeq:0,latestAt:0,announced:'',inspectorKey:'',onResult:null};

  const t=(key,vars)=>I18N.t(key,vars);
  const el=(tag,attributes={},...children)=>{
    const node=document.createElement(tag);
    for(const [name,value] of Object.entries(attributes)){
      if(value===null||value===undefined||value===false)continue;
      if(name==='class')node.className=value;
      else if(name.startsWith('on')&&typeof value==='function')node.addEventListener(name.slice(2),value);
      else node.setAttribute(name,value===true?'':String(value));
    }
    for(const child of children)if(child!==null&&child!==undefined&&child!==false)node.append(child);
    return node;
  };
  const svg=(tag,attributes={},...children)=>{
    const node=document.createElementNS(NS,tag);
    for(const [name,value] of Object.entries(attributes))if(value!==null&&value!==undefined)node.setAttribute(name,String(value));
    for(const child of children)if(child!==null&&child!==undefined)node.append(child);
    return node;
  };
  const finite=value=>typeof value==='number'&&Number.isFinite(value);
  const number=(value,digits=1)=>{
    const text=Number(value).toFixed(digits).replace('-','−');
    return I18N.language==='pl'?text.replace('.',','):text;
  };
  const signed=(value,digits=1)=>{
    const rounded=Number(Number(value).toFixed(digits));
    return (rounded>0?'+':'')+number(rounded,digits);
  };
  const significant=value=>value>0?number(value,Math.min(5,Math.max(0,2-Math.floor(Math.log10(value))))):number(0,0);
  const noteHz=note=>440*2**((note-69)/12);
  const noteName=note=>window.SnapphonicAcousticModel?.noteName?.(note)??String(note);
  const frequency=value=>number(value,value<100?2:1)+' Hz';
  const median=values=>{
    const sorted=values.filter(finite).sort((a,b)=>a-b);
    if(!sorted.length)return null;
    const middle=sorted.length>>1;
    return sorted.length%2?sorted[middle]:(sorted[middle-1]+sorted[middle])/2;
  };
  const geometric=values=>{
    const positive=values.filter(value=>value>0);
    return positive.length?Math.exp(positive.reduce((sum,value)=>sum+Math.log(value),0)/positive.length):0;
  };
  const cents=point=>point.hz?1200*Math.log2(point.hz/noteHz(point.note)):null;
  const plotWidth=()=>state.width-MARGIN.left-MARGIN.right;
  const plotHeight=()=>state.height-MARGIN.top-MARGIN.bottom;
  const x=hz=>MARGIN.left+Math.log2(hz/LOW)/Math.log2(HIGH/LOW)*plotWidth();
  const y=(value,scale)=>MARGIN.top+(1-(Math.min(scale.high,Math.max(scale.low,value))-scale.low)/(scale.high-scale.low))*plotHeight();

  function normalize(data){
    const points=[];
    if(Array.isArray(data?.points)){
      for(const item of data.points){
        if(!Array.isArray(item)||item.length!==10)continue;
        const [seq,note,motor,level,values,hz,snr,thd,harmonics,time]=item;
        if(!Number.isInteger(seq)||!Number.isInteger(note)||note<28||note>84||!COLOR[motor]||(level!==0&&level!==1)
          ||!Array.isArray(values)||!values.length||!values.every(value=>finite(value)&&value>=0))continue;
        const last=values[values.length-1],positive=values.filter(value=>value>0);
        points.push({key:motor+level+'-'+note,seq,note,motor,level,rms:geometric(values)/1000,
          spread:positive.length>1?20*Math.log10(Math.max(...positive)/Math.min(...positive)):null,
          hz:finite(hz)&&hz>0?hz:null,snr:finite(snr)?snr:null,thd:finite(thd)&&thd>=0?thd:null,
          harmonics:Array.isArray(harmonics)?harmonics.slice(0,4).map(value=>finite(value)&&value>0&&last>0?20*Math.log10(value/last):null):[],
          time:finite(time)?time:null});
      }
    }else if(Array.isArray(data?.curve)){
      for(const row of data.curve){
        if(!Number.isInteger(row?.note))continue;
        for(const motor of MOTORS)for(const level of [0,1]){
          const value=row[motor+(level?'':'min')];
          if(finite(value)&&value>=0)points.push({key:motor+level+'-'+row.note,seq:null,note:row.note,motor,level,
            rms:value/1000,spread:null,hz:null,snr:null,thd:null,harmonics:[],time:null});
        }
      }
    }
    return points;
  }
  function valueOf(point,view=state.view){
    if(view==='level')return point.rms>0?Math.log10(point.rms):null;
    if(view==='pitch')return cents(point);
    return point.thd>0?Math.log10(point.thd*100):null;
  }
  function domain(view,points){
    const values=points.map(point=>valueOf(point,view)).filter(finite);
    if(view==='pitch'){
      const largest=Math.max(0,...values.map(Math.abs));
      const span=[10,25,50].find(limit=>largest<=limit)??100;
      return {low:-span,high:span,ticks:[-span,-span/2,0,span/2,span].map(value=>({value,strong:value===0,
        label:(value>0?'+':'')+number(value,Number.isInteger(value)?0:1)}))};
    }
    const level=view==='level';
    let low=values.length?Math.floor((Math.min(...values)-.1)*2)/2:level?-1:0;
    let high=values.length?Math.ceil((Math.max(...values)+.1)*2)/2:level?1:1.5;
    if(high-low<1){low-=.5;high=Math.max(high,low+1);}
    const steps=(level?[.001,.003,.01,.03,.1,.3,1,3,10,30,100]:[.1,.3,1,3,10,30,100,300,1000])
      .filter(value=>high-low<=2.5||Number.isInteger(Math.log10(value)));
    return {low,high,ticks:steps.map(value=>({value:Math.log10(value),
      label:level?number(value,Math.max(0,Math.ceil(-Math.log10(value)-1e-9))):number(value,value<1?1:0)+' %'}))
      .filter(tick=>tick.value>=low-1e-9&&tick.value<=high+1e-9)};
  }
  function latest(){
    let best=null;
    for(const point of state.points)if(point.seq&&(!best||point.seq>best.seq))best=point;
    return best;
  }
  function stageList(data){
    if(Array.isArray(data?.stages)&&data.stages.length)return data.stages.filter(stage=>Number.isInteger(stage?.completed)&&Number.isInteger(stage?.total)&&stage.total>0);
    const current=STAGES.findIndex(stage=>stage.name===data?.stage);
    return STAGES.map((stage,index)=>({name:stage.name,completed:data?.state==='completed'||index<current?1:index===current?(data?.stage_completed??0):0,
      total:index===current?Math.max(1,data?.stage_total??1):1}));
  }
  function estimate(data){
    const stages=Array.isArray(data?.stages)?data.stages:null;
    const timed=state.points.filter(point=>point.seq&&point.time).sort((a,b)=>a.seq-b.seq).slice(-48);
    if(!stages||timed.length<6)return null;
    const first=timed[0],last=timed[timed.length-1];
    const each=(last.time-first.time)/(last.seq-first.seq);
    if(!(each>.5&&each<120))return null;
    const remaining=stages.filter(stage=>String(stage.name).startsWith('solo_')||stage.name==='max_scan').reduce((sum,stage)=>sum+Math.max(0,stage.total-stage.completed),0);
    return remaining>0?remaining*each:null;
  }

  function ingest(data){
    if(!data||data.available!==true||typeof data.run_id!=='string')return;
    if(data.run_id!==state.run||data.printer_serial!==state.serial){
      state.run=data.run_id;state.serial=data.printer_serial;state.seen=new Map();state.focus=null;
      state.latestSeq=0;state.latestAt=0;state.announced='';state.table=false;
    }
    state.data=data;
    state.points=normalize(data);
    state.map=Array.isArray(data.stages)&&data.stages.some(stage=>stage?.name==='max_scan');
    HIGH=state.map||state.points.some(point=>point.note>65)?1100:365;
    const initial=state.seen.size===0;
    const ordered=[...state.points].sort((a,b)=>(a.seq??0)-(b.seq??0)||a.note-b.note);
    ordered.forEach((point,index)=>{
      if(!state.seen.has(point.key))state.fresh.set(point.key,initial?Math.round(index/Math.max(1,ordered.length)*650):0);
      state.seen.set(point.key,point.seq);
    });
    const newest=Math.max(0,...state.points.map(point=>point.seq??0));
    if(newest>state.latestSeq){state.latestSeq=newest;state.latestAt=Date.now();}
  }

  function mount(){
    const card=document.getElementById('tuningLiveCard');
    if(!card)return null;
    if(state.nodes&&state.locale===I18N.language&&card.contains(state.nodes.root))return state.nodes;
    state.nodes?.observer?.disconnect();
    state.locale=I18N.language;
    const nodes={tabs:{}};
    nodes.title=el('strong',{id:'tuningLiveTitle'},t('tuning.live.title'));
    nodes.badge=el('span',{class:'tl-badge',hidden:true},el('i',{'aria-hidden':'true'}),t('tuning.live.badge'));
    nodes.connection=el('span',{class:'tl-chip ok'});
    nodes.shaper=el('span',{class:'tl-chip'});
    nodes.eta=el('span',{class:'tl-chip tl-eta',hidden:true});
    nodes.rail=el('ol',{class:'tl-rail','aria-label':t('tuning.live.stagesAria')});
    nodes.banner=el('div',{class:'tl-banner',hidden:true});
    const tabs=el('div',{class:'acoustic-tabs tl-tabs',role:'group','aria-label':t('tuning.live.viewsAria')});
    for(const view of VIEWS){
      const button=el('button',{type:'button',class:'acoustic-tab','aria-pressed':'false',
        onclick:()=>{if(state.view===view)return;state.view=view;state.focus=null;render(true);}},t('tuning.live.view.'+view));
      nodes.tabs[view]=button;
      tabs.append(button);
    }
    nodes.legend=el('div',{class:'tl-legend'});
    nodes.base=svg('g');
    nodes.overlay=svg('g',{class:'tl-overlay'});
    nodes.chart=svg('svg',{class:'tl-chart',role:'img',tabindex:'0',viewBox:`0 0 ${state.width} ${state.height}`},nodes.base,nodes.overlay);
    nodes.empty=el('p',{class:'tl-empty',hidden:true});
    nodes.wrap=el('div',{class:'tl-chart-wrap'},nodes.chart,nodes.empty);
    nodes.inspector=el('div',{class:'tl-inspector','aria-live':'off'});
    nodes.balance=el('p',{class:'tl-balance',hidden:true});
    nodes.tableButton=el('button',{type:'button',class:'tl-link','aria-expanded':'false',
      onclick:()=>{state.table=!state.table;render(true);}});
    nodes.table=el('div',{class:'tl-table-wrap',hidden:true});
    nodes.announce=el('p',{class:'tl-sr',role:'status','aria-live':'polite'});
    nodes.subtitle=el('p',{class:'tl-subtitle'},t('tuning.live.subtitle'));
    nodes.root=el('section',{class:'tl','aria-labelledby':'tuningLiveTitle'},
      el('div',{class:'tl-head'},el('div',{class:'tl-heading'},nodes.title,nodes.badge),
        el('div',{class:'tl-chips'},nodes.connection,nodes.shaper,nodes.eta)),
      nodes.subtitle,
      nodes.rail,nodes.banner,el('div',{class:'tl-toolbar'},tabs,nodes.legend),
      nodes.wrap,nodes.inspector,nodes.balance,el('div',{class:'tl-foot'},nodes.tableButton),nodes.table,nodes.announce);
    card.replaceChildren(nodes.root);
    nodes.chart.addEventListener('pointermove',pointer);
    nodes.chart.addEventListener('pointerleave',()=>{if(state.focus&&!state.keyboard){state.focus=null;overlay();}});
    nodes.chart.addEventListener('keydown',keyboard);
    nodes.chart.addEventListener('blur',()=>{state.keyboard=false;nodes.inspector.setAttribute('aria-live','off');});
    if(window.ResizeObserver){
      nodes.observer=new ResizeObserver(()=>{if(measure())render(true);});
      nodes.observer.observe(nodes.wrap);
    }
    state.nodes=nodes;
    state.baseKey='';
    state.panelKey='';
    state.inspectorKey='';
    return nodes;
  }
  function measure(){
    const available=Math.round(state.nodes?.wrap.clientWidth||0);
    if(!available)return false;
    const width=Math.max(280,Math.min(760,available));
    const height=Math.round(Math.max(210,Math.min(290,width*.48)));
    if(width===state.width&&height===state.height)return false;
    state.width=width;
    state.height=height;
    return true;
  }

  function header(nodes,data){
    const running=data?.state==='running';
    const age=state.lastOk?Math.max(0,Math.round((Date.now()-state.lastOk)/1000)):null;
    const lost=state.lost;
    nodes.badge.hidden=!running||lost;
    nodes.connection.className='tl-chip '+(lost?'warn':'ok');
    nodes.connection.replaceChildren(el('i',{'aria-hidden':'true'}),
      lost?(age===null?t('tuning.live.offline'):t('tuning.live.stale',{seconds:age})):t('tuning.live.connected'));
    nodes.connection.title=lost&&running?t('tuning.live.staleSafety'):'';
    nodes.shaper.hidden=data?.shaper?.supported!==true;
    nodes.shaper.textContent=t(data?.shaper?.active===true?'tuning.live.shaperPaused':'tuning.live.shaperActive');
    const eta=running&&!lost?estimate(data):null;
    nodes.eta.hidden=eta===null;
    if(eta!==null)nodes.eta.textContent=eta<60?t('tuning.live.etaSoon'):t('tuning.live.eta',{minutes:Math.ceil(eta/60)});
  }
  function rail(nodes,data){
    const list=stageList(data);
    const halted=['failed','cancelled'].includes(data?.state);
    const current=data?.state==='completed'?null:list.find(stage=>stage.completed<stage.total)?.name??null;
    nodes.rail.replaceChildren(...STAGES.map(stage=>{
      const item=list.find(entry=>entry.name===stage.name);
      if(!item)return null;
      const done=item.completed>=item.total,active=stage.name===current;
      return el('li',{class:'tl-step'+(done?' done':'')+(active?halted?' halted':' active':''),
        'aria-current':active?'step':null,style:stage.motor?`--motor:${COLOR[stage.motor]}`:null},
        el('span',{class:'tl-step-label'},t('tuning.live.stage.'+stage.name)),
        el('span',{class:'tl-step-bar','aria-hidden':'true'},el('i',{style:`width:${Math.round(item.completed/item.total*100)}%`})),
        el('span',{class:'tl-step-count'},stage.motor||stage.counted?`${item.completed}/${item.total}`:done?'✓':active&&!halted?'…':'·'));
    }).filter(Boolean));
  }
  function banner(nodes,data){
    const status=data?.state;
    let tone='',content=null;
    if(status==='running'&&state.lost){
      tone='halted';
      content=[el('strong',{},t('tuning.live.offlineTitle')),el('span',{},t('tuning.live.staleSafety'))];
    }else if(status==='completed'&&data.profile?.method==='map-max'){
      tone='done';
      const check=Array.isArray(data.profile.check)?data.profile.check.filter(item=>Number.isInteger(item?.note)):[];
      content=[el('strong',{},t('tuning.live.doneTitle')),
        el('span',{},t('tuning.live.doneMap',{ok:data.profile.notes??'—',planned:data.profile.planned??57})),
        check.length?el('span',{},t('tuning.live.checkNotes',{notes:check.map(item=>noteName(item.note)).join(', ')})):null,
        data.profile.map_changed===true?el('span',{},t('tuning.live.mapChanged')):null];
    }else if(status==='completed'){
      tone='done';
      content=[el('strong',{},t('tuning.live.doneTitle')),
        el('span',{},t('tuning.live.doneText',{notes:data.profile?.notes??'—',limited:data.profile?.limited??0})),
        state.onResult?el('button',{type:'button',class:'button mint',onclick:()=>state.onResult?.()},t('tuning.live.showResult')):null];
    }else if(status==='failed'||status==='cancelled'){
      tone='halted';
      content=[el('strong',{},t('tuning.live.haltedTitle')),
        el('span',{},t('tuning.live.haltedText',{completed:data.completed,total:data.total}))];
    }else if(status==='running'&&['analysis','save'].includes(data.stage)){
      tone='wait';
      content=[el('strong',{},t('tuning.live.analysisTitle')),el('span',{},t('tuning.live.analysisText'))];
    }else if(status==='running'&&!state.points.length){
      tone='wait';
      content=[el('strong',{},t('tuning.live.preparingTitle')),el('span',{},t('tuning.live.preparingText'))];
    }
    nodes.banner.hidden=!content;
    nodes.banner.className='tl-banner '+tone;
    nodes.banner.replaceChildren(...(content||[]).filter(Boolean));
  }
  function legend(nodes,data){
    const list=stageList(data);
    nodes.subtitle.textContent=t(state.map?'tuning.live.mapSubtitle':'tuning.live.subtitle');
    nodes.legend.replaceChildren(...MOTORS.map(motor=>{
      const stage=motor.length===1?list.find(item=>item.name==='solo_'+motor.toLowerCase()):null;
      if(!stage&&!state.points.some(point=>point.motor===motor))return null;
      return el('span',{class:'tl-key',style:`--motor:${COLOR[motor]}`},el('i',{'aria-hidden':'true'}),
        motorName(motor),stage?el('small',{},`${stage.completed}/${stage.total}`):null);
    }).filter(Boolean),
    el('span',{class:'tl-shape max'},el('i',{'aria-hidden':'true'}),t('tuning.live.max')));
    if(!state.map)nodes.legend.append(el('span',{class:'tl-shape min'},el('i',{'aria-hidden':'true'}),t('tuning.live.min')));
    for(const view of VIEWS)nodes.tabs[view].setAttribute('aria-pressed',String(state.view===view));
  }
  function balance(nodes){
    const strongest=state.points.filter(point=>point.level===1&&point.rms>0);
    const levels=motor=>new Map(strongest.filter(point=>point.motor===motor).map(point=>[point.note,point.rms]));
    const reference=levels('A'),motors=[],quality=[];
    for(const motor of state.map?[]:['Z','B']){
      const differences=[...levels(motor)].filter(([note])=>reference.has(note))
        .map(([note,value])=>20*Math.log10(value/reference.get(note)));
      if(differences.length>=3)motors.push(t('tuning.live.versusA',{motor,value:signed(median(differences),1)}));
    }
    const spreads=state.points.map(point=>point.spread).filter(finite);
    if(spreads.length>=4)quality.push(t('tuning.live.repeatability',{value:number(median(spreads)/2,1)}));
    const snr=state.points.map(point=>point.snr).filter(finite);
    if(snr.length>=4)quality.push(t('tuning.live.medianSnr',{value:number(median(snr),0)}));
    const group=(label,parts)=>parts.length?el('span',{},el('b',{},t(label)),' '+parts.join(' · ')):null;
    nodes.balance.hidden=!motors.length&&!quality.length;
    nodes.balance.replaceChildren(...[group('tuning.live.motorsLabel',motors),group('tuning.live.qualityLabel',quality)].filter(Boolean));
  }
  function table(nodes){
    nodes.tableButton.textContent=t(state.table?'tuning.live.hideTable':'tuning.live.showTable');
    nodes.tableButton.setAttribute('aria-expanded',String(state.table));
    nodes.tableButton.hidden=!state.points.length;
    nodes.table.hidden=!state.table||!state.points.length;
    if(nodes.table.hidden){nodes.table.replaceChildren();return;}
    const rows=[...state.points].sort((a,b)=>(b.seq??0)-(a.seq??0)||a.note-b.note);
    nodes.table.replaceChildren(el('table',{class:'acoustic-table tl-table'},
      el('caption',{class:'tl-sr'},t('tuning.live.tableCaption')),
      el('thead',{},el('tr',{},...['seq','note','motor','level','rms','frequency','cents','snr','thd']
        .map(key=>el('th',{scope:'col'},t('tuning.live.column.'+key))))),
      el('tbody',{},...rows.map(point=>{
        const deviation=cents(point);
        return el('tr',{},el('td',{},point.seq??'—'),el('td',{},`${noteName(point.note)} · ${number(noteHz(point.note),1)}`),
          el('td',{},point.motor.split('').join('+')),el('td',{},t(point.level?'tuning.live.max':'tuning.live.min')),el('td',{},significant(point.rms)),
          el('td',{},point.hz?number(point.hz,2):'—'),el('td',{},deviation===null?'—':signed(deviation,1)),
          el('td',{},point.snr===null?'—':number(point.snr,0)),el('td',{},point.thd===null?'—':number(point.thd*100,1)));
      }))));
  }

  function base(nodes){
    const width=state.width,height=state.height,view=state.view;
    const plotted=state.points.filter(point=>finite(valueOf(point)));
    const scale=domain(view,plotted);
    state.scale=scale;
    nodes.chart.setAttribute('viewBox',`0 0 ${width} ${height}`);
    nodes.chart.setAttribute('aria-label',t('tuning.live.chartAria',{view:t('tuning.live.view.'+view),count:plotted.length}));
    const layer=document.createDocumentFragment();
    const grid=svg('g',{class:'tl-grid'});
    for(const tick of scale.ticks){
      const position=y(tick.value,scale);
      grid.append(svg('line',{x1:MARGIN.left,x2:width-MARGIN.right,y1:position,y2:position,class:tick.strong?'strong':null}),
        svg('text',{x:MARGIN.left-8,y:position+4,'text-anchor':'end',class:'tl-tick'},tick.label));
    }
    for(const value of HIGH>400?[50,100,200,500,1000]:[50,100,200,300]){
      const position=x(value);
      grid.append(svg('line',{x1:position,x2:position,y1:MARGIN.top,y2:height-MARGIN.bottom,class:'vertical'}),
        svg('text',{x:position,y:height-MARGIN.bottom+16,'text-anchor':'middle',class:'tl-tick'},String(value)));
    }
    grid.append(svg('text',{x:width-MARGIN.right,y:height-4,'text-anchor':'end',class:'tl-axis'},t('tuning.live.axis.frequency')),
      svg('text',{x:MARGIN.left-8,y:12,'text-anchor':'start',class:'tl-axis'},t('tuning.live.axis.'+view)));
    layer.append(grid);
    const series=(motor,level)=>plotted.filter(point=>point.motor===motor&&point.level===level).sort((a,b)=>a.note-b.note);
    const coordinates=point=>[x(noteHz(point.note)),y(valueOf(point),scale)];
    const path=list=>list.map((point,index)=>{const [px,py]=coordinates(point);return (index?'L':'M')+px.toFixed(1)+' '+py.toFixed(1);}).join('');
    if(view==='level')for(const motor of MOTORS){
      const strong=series(motor,1),weak=new Map(series(motor,0).map(point=>[point.note,point]));
      const pairs=strong.filter(point=>weak.has(point.note));
      if(pairs.length<2)continue;
      const top=pairs.map(coordinates),bottom=pairs.map(point=>coordinates(weak.get(point.note))).reverse();
      layer.append(svg('polygon',{class:'tl-band',fill:COLOR[motor],points:[...top,...bottom].map(([px,py])=>px.toFixed(1)+','+py.toFixed(1)).join(' ')}));
    }
    if(view==='level')for(const motor of MOTORS)for(const level of [0,1]){
      const list=series(motor,level);
      if(list.length<2)continue;
      const last=list[list.length-1];
      const growing=state.fresh.has(last.key)&&state.fresh.get(last.key)===0;
      layer.append(svg('path',{class:'tl-line'+(level?'':' min'),stroke:COLOR[motor],d:path(growing?list.slice(0,-1):list)}));
      if(growing)layer.append(svg('path',{class:'tl-line tl-seg-new'+(level?'':' min'),stroke:COLOR[motor],pathLength:1,d:path(list.slice(-2))}));
    }
    if(view==='level')for(const point of plotted){
      if(!(point.spread>=.3))continue;
      const px=x(noteHz(point.note)),value=valueOf(point),offset=point.spread/40;
      layer.append(svg('line',{class:'tl-whisker',stroke:COLOR[point.motor],x1:px,x2:px,
        y1:y(value+offset,scale),y2:y(value-offset,scale)}));
    }
    const newest=latest(),compact=width<460;
    for(const point of plotted.sort((a,b)=>a.level-b.level)){
      const [px,py]=coordinates(point);
      const delay=state.fresh.get(point.key);
      layer.append(svg('circle',{cx:px.toFixed(1),cy:py.toFixed(1),r:point.level?compact?3.6:4.5:compact?2.9:3.6,
        class:'tl-dot'+(point.level?' max':' min')+(delay!==undefined?' is-new':''),
        style:`--motor:${COLOR[point.motor]}`+(delay?`;--delay:${delay}ms`:'')}));
    }
    if(newest&&finite(valueOf(newest))&&state.data?.state==='running'&&!state.lost){
      const [px,py]=coordinates(newest);
      layer.append(svg('circle',{cx:px.toFixed(1),cy:py.toFixed(1),r:6,class:'tl-halo',stroke:COLOR[newest.motor]}));
    }
    if(view==='level')for(const motor of MOTORS){
      const list=series(motor,1);
      if(!list.length)continue;
      const [px,py]=coordinates(list[list.length-1]);
      const right=px<width-MARGIN.right-18;
      layer.append(svg('text',{x:right?px+9:px-9,y:py-7,'text-anchor':right?'start':'end',class:'tl-label'},motor.split('').join('+')));
    }
    state.fresh=new Map();
    nodes.base.replaceChildren(layer);
    const empty=!plotted.length;
    nodes.empty.hidden=!empty;
    if(empty)nodes.empty.textContent=state.points.length&&view!=='level'?t('tuning.live.noTelemetry'):
      state.data?.state==='running'?t('tuning.live.waiting'):t('tuning.live.noData');
  }
  function overlay(){
    const nodes=state.nodes;
    if(!nodes)return;
    const point=state.focus?state.points.find(item=>item.key===state.focus):null;
    const value=point?valueOf(point):null;
    if(!point||!finite(value)||!state.scale)nodes.overlay.replaceChildren();
    else{
      const px=x(noteHz(point.note)),py=y(value,state.scale);
      nodes.overlay.replaceChildren(svg('line',{x1:px,x2:px,y1:MARGIN.top,y2:state.height-MARGIN.bottom,class:'tl-cross'}),
        svg('circle',{cx:px,cy:py,r:8.5,class:'tl-focus',stroke:COLOR[point.motor]}));
    }
    inspector();
  }
  function harmonicBars(point){
    if(!point.harmonics.length)return null;
    const label=value=>value===null?'—':signed(value,0)+' dB';
    return el('div',{class:'tl-harmonics',style:`--motor:${COLOR[point.motor]}`},
      el('span',{class:'tl-harmonics-title'},t('tuning.live.harmonicsTitle')),
      el('div',{class:'tl-bars',role:'img','aria-label':t('tuning.live.harmonicsAria',{values:point.harmonics.map((value,index)=>`H${index+2} ${label(value)}`).join(', ')})},
        el('span',{class:'tl-bar fundamental',style:'--h:100%'},el('b',{},'H1')),
        ...point.harmonics.map((value,index)=>el('span',{class:'tl-bar',title:`H${index+2}: ${label(value)}`,
          style:`--h:${value===null?0:Math.round(Math.max(3,Math.min(100,(value+60)/60*100)))}%`},el('b',{},'H'+(index+2))))));
  }
  function inspector(){
    const nodes=state.nodes;
    if(!nodes)return;
    const selected=state.focus?state.points.find(point=>point.key===state.focus):null;
    const point=selected||latest();
    const age=point&&!selected&&state.latestAt&&state.data?.state==='running'?Math.max(0,Math.round((Date.now()-state.latestAt)/1000)):null;
    const key=[point?.key,point?.seq,!!selected,age,state.locale,state.baseKey].join('|');
    if(key===state.inspectorKey)return;
    state.inspectorKey=key;
    if(!point){nodes.inspector.replaceChildren(el('span',{class:'tl-muted'},t('tuning.live.inspectEmpty')));return;}
    const deviation=cents(point);
    const fields=[
      [t('tuning.live.field.rms'),significant(point.rms)+' m/s²',point.spread===null?null:t('tuning.live.repeats',{value:number(point.spread/2,1)})],
      [t('tuning.live.field.frequency'),point.hz?frequency(point.hz):'—',deviation===null?null:t('tuning.live.cents',{value:signed(deviation,1)})],
      [t('tuning.live.field.snr'),point.snr===null?'—':number(point.snr,0)+' dB',null],
      [t('tuning.live.field.thd'),point.thd===null?'—':number(point.thd*100,point.thd<.1?1:0)+' %',null]];
    nodes.inspector.replaceChildren(
      el('div',{class:'tl-inspect-head',style:`--motor:${COLOR[point.motor]}`},
        el('span',{class:'tl-tag'},`${point.motor.split('').join('+')} · ${t(point.level?'tuning.live.max':'tuning.live.min')}`),
        el('strong',{},`${noteName(point.note)} · ${frequency(noteHz(point.note))}`),
        el('small',{},selected?t('tuning.live.inspectSelected'):age===null?t('tuning.live.inspectLatest'):t('tuning.live.inspectAge',{seconds:age}))),
      el('dl',{class:'tl-fields'},...fields.map(([label,value,extra])=>el('div',{},el('dt',{},label),el('dd',{},value,extra?el('small',{},extra):null)))),
      harmonicBars(point)??'');
  }
  function pointer(event){
    if(!state.scale)return;
    const rect=state.nodes.chart.getBoundingClientRect();
    if(!rect.width||!rect.height)return;
    const ratio=state.width/rect.width;
    const px=(event.clientX-rect.left)*ratio,py=(event.clientY-rect.top)*state.height/rect.height;
    let best=null,distance=28*ratio;
    for(const point of state.points){
      const value=valueOf(point);
      if(!finite(value))continue;
      const gap=Math.hypot(x(noteHz(point.note))-px,y(value,state.scale)-py);
      if(gap<distance){distance=gap;best=point;}
    }
    const key=best?.key??null;
    if(key!==state.focus){state.focus=key;state.keyboard=false;overlay();}
  }
  function keyboard(event){
    const ordered=state.points.filter(point=>finite(valueOf(point)))
      .sort((a,b)=>a.note-b.note||MOTORS.indexOf(a.motor)-MOTORS.indexOf(b.motor)||b.level-a.level);
    if(!ordered.length)return;
    let index=ordered.findIndex(point=>point.key===state.focus);
    if(event.key==='ArrowRight'||event.key==='ArrowDown')index=index<0?0:Math.min(ordered.length-1,index+1);
    else if(event.key==='ArrowLeft'||event.key==='ArrowUp')index=index<0?ordered.length-1:Math.max(0,index-1);
    else if(event.key==='Home')index=0;
    else if(event.key==='End')index=ordered.length-1;
    else if(event.key==='Escape'&&state.focus){
      event.preventDefault();
      state.focus=null;state.keyboard=false;
      state.nodes.inspector.setAttribute('aria-live','off');
      overlay();
      return;
    }else return;
    event.preventDefault();
    state.focus=ordered[index].key;
    state.keyboard=true;
    state.nodes.inspector.setAttribute('aria-live','polite');
    overlay();
  }
  function announce(nodes,data){
    const key=data?.state==='running'?'stage:'+data.stage:'';
    if(!key||key===state.announced)return;
    const first=!state.announced;
    state.announced=key;
    if(!first)nodes.announce.textContent=t('tuning.live.announceStage',{stage:t('tuning.live.stage.'+data.stage)});
  }

  function render(force=false){
    const card=document.getElementById('tuningLiveCard');
    if(!card||card.hidden)return;
    const nodes=mount();
    if(!nodes)return;
    measure();
    const data=state.data;
    state.lost=state.stale&&(!state.lastOk||Date.now()-state.lastOk>=6000);
    header(nodes,data);
    const baseKey=[state.run,state.latestSeq,state.points.length,state.view,state.width,state.height,state.locale,data?.state,state.lost].join('|');
    if(force||baseKey!==state.baseKey){state.baseKey=baseKey;base(nodes);}
    const panelKey=[baseKey,data?.completed,data?.stage,state.table,data?.profile?.notes,data?.profile?.map_changed,!!state.onResult].join('|');
    if(force||panelKey!==state.panelKey){
      state.panelKey=panelKey;
      rail(nodes,data);banner(nodes,data);legend(nodes,data);balance(nodes);table(nodes);
    }
    overlay();
    announce(nodes,data);
  }
  function update({data=null,stale=false,lastOk=0,onResult=null}={}){
    state.onResult=onResult;
    state.stale=stale;
    state.lastOk=lastOk;
    ingest(data);
    render();
  }
  function reset(){
    Object.assign(state,{run:null,serial:null,data:null,points:[],map:false,seen:new Map(),fresh:new Map(),focus:null,
      table:false,latestSeq:0,latestAt:0,announced:'',baseKey:'',panelKey:''});
  }
  setInterval(()=>{
    const card=document.getElementById('tuningLiveCard');
    if(!state.nodes||!state.data||!card||card.hidden||!document.getElementById('tuningDialog')?.open)return;
    render();
  },1000);

  return {update,reset,render,get state(){return state;}};
})();
