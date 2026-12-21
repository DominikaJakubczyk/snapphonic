'use strict';

window.SnapphonicAcousticModel=(()=>{
  const reference=window.SNAPPHONIC_ACOUSTIC_REFERENCE||null;
  const preview=window.SNAPPHONIC_ACOUSTIC_PREVIEW||null;
  const MOTORS=['Z','A','B'];
  const GAINS=['high','mid','low'];
  const ORDERS=[1,2,3,4,5,6];
  const FIRST_NOTE=28,LAST_NOTE=65;
  const names=['C','C♯','D','D♯','E','F','F♯','G','G♯','A','A♯','B'];
  const noteHz=note=>440*2**((note-69)/12);
  const noteName=note=>names[((note%12)+12)%12]+(Math.floor(note/12)-1);
  const finite=value=>typeof value==='number'&&Number.isFinite(value);
  const source=motor=>motor==='B'?'A':motor;

  function entries(motor){
    return reference?.motors?.[source(motor)]?.notes??[];
  }
  function strongest(entry){
    const usable=new Set(entry.curve?.usable_levels??[]);
    const gain=GAINS.find(item=>usable.has(item));
    return gain?{gain,point:entry.levels[gain]}:null;
  }
  function spectrum(motor){
    const rows=[];
    for(const entry of entries(motor)){
      const choice=strongest(entry);
      if(!choice?.point.burst)continue;
      const burst=choice.point.burst;
      const usable=(entry.curve?.usable_levels??[]).map(gain=>entry.levels[gain])
        .filter(point=>point.burst&&['good','fair'].includes(point.quality_f0)).map(point=>point.burst.f0);
      const reliable=['good','fair'].includes(choice.point.quality_f0);
      const harmonics=burst.harmonics.map(level=>finite(level)&&finite(burst.f0)?level-burst.f0:null);
      rows.push({note:entry.note,hz:noteHz(entry.note),gain:choice.gain,f0:reliable?burst.f0:null,
        low:usable.length?Math.min(...usable):null,high:usable.length?Math.max(...usable):null,
        levels:harmonics,absolute:burst.harmonics});
    }
    return rows;
  }
  function fundamentalAfter(device,motor){
    const rows=device?.motors?.[motor];
    if(!rows)return [];
    const points=[];
    for(const [key,row] of Object.entries(rows)){
      const value=row.f0?.[1];
      if(finite(value))points.push({note:Number(key),hz:noteHz(Number(key)),level:value});
    }
    return points.sort((a,b)=>a.note-b.note);
  }
  function equalization(device){
    if(!device?.notes||!finite(device.target))return null;
    const rows=Object.entries(device.notes).map(([key,item])=>{
      const note=Number(key),motorRow=device.motors?.[item.motor]?.[key];
      return {note,hz:noteHz(note),motor:item.motor,value:item.weighted,range:motorRow?.weighted??null,
        limited:item.limited,deviation:item.deviation,level:item.level,f0:item.f0,
        pitch:item.class,status:item.status,flags:item.flags??[]};
    }).sort((a,b)=>a.note-b.note);
    if(!rows.length)return null;
    const limit=device.limit_db??3;
    return {target:device.target,limit,rows,
      within:rows.filter(row=>Math.abs(row.deviation)<=limit).length,
      quiet:rows.filter(row=>row.limited==='quiet').length,
      loud:rows.filter(row=>row.limited==='loud').length,
      approximate:rows.filter(row=>row.status==='approximate').length};
  }
  function table(device){
    const rows=[];
    for(let note=FIRST_NOTE;note<=LAST_NOTE;note++){
      const key=String(note),chosen=device?.notes?.[key]??null;
      const states={};
      for(const motor of MOTORS)states[motor]=device?.motors?.[motor]?.[key]??null;
      rows.push({note,hz:noteHz(note),chosen,states});
    }
    return rows;
  }
  function referenceSummary(){
    if(!reference)return null;
    return {id:reference.reference_id,version:reference.reference_version,points:reference.source?.results??0,
      counts:reference.quality_counts};
  }

  return {reference,preview,MOTORS,ORDERS,FIRST_NOTE,LAST_NOTE,noteHz,noteName,finite,
    spectrum,fundamentalAfter,equalization,table,referenceSummary};
})();
