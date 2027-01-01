// One set of stops for Canvas, on-screen legends and exported PNGs.
// The exposure scale uses the same colour stops for each time window.
const mapColours = (() => {
  const sequential = [0, 15, 30, 45, 60, 75, 90, 100];
  const tables = {
    exposure:  ['#000004','#280b53','#681c81','#a92e5e','#dc5039','#f98e09','#f7d13d','#fcffa4'],
    treatment: ['#020c16','#073439','#015750','#007a55','#209d4c','#64c739','#aee842','#e4ff8f'],
    energy:    ['#150509','#480b22','#851333','#be292d','#e9581b','#fa8f14','#ffbc36','#ffe587'],
    water:     ['#040821','#191b5b','#123c98','#0066cb','#008fe6','#0bbde8','#32e4e4','#9dfff7'],
    velocity:  ['#100621','#331361','#53299e','#813fd0','#b45ce7','#df7eed','#ffa9e3','#ffe2f4'],
    insulationK:['#36327e','#65439f','#9852a3','#c44e80','#df6743','#e78c0c'],
    insulation:['#0a0f17','#253349','#385577','#457d8b','#699f93','#a6b993','#dccf9e','#fff1d7'],
    temperature:['#17419b','#127bcc','#009fad','#26a65b','#dfb832','#ee6b23','#bf1b35'],
    signed:    ['#b71e36','#e58b33','#b7b7b7','#4298cc','#16489b']
  };
  const ramps = {};
  for (const [group, hex] of Object.entries(tables)) {
    const offsets = hex.length===sequential.length ? sequential :
      hex.map((_,i)=>i*100/(hex.length-1));
    const rgb = hex.map(c=>[1,3,5].map(j=>parseInt(c.slice(j,j+2),16)));
    const stops = hex.map((c,i)=>[offsets[i]/100,c]);
    const css = 'linear-gradient(90deg,'+hex.map((c,i)=>c+' '+offsets[i]+'%').join(',')+')';
    // Quantise only the display. Raw values, rankings and cut-offs remain independent.
    const lut = Array.from({length:1001},(_,n)=>{
      const percent = n/10;
      let j=1;
      while (percent>offsets[j]) j++;
      const f=(percent-offsets[j-1])/(offsets[j]-offsets[j-1]);
      const channels=rgb[j-1].map((v,k)=>v+(rgb[j][k]-v)*f);
      const [r,g,b]=channels;
      return {colour:'rgb('+channels.map(v=>v.toFixed(2)).join(',')+')',
              bright:(.2126*r+.7152*g+.0722*b)>162};
    });
    ramps[group]={stops,css,at:t=>lut[Math.max(0,Math.min(1000,Math.round(t*1000)))]};
  }
  function get(key) {
    if (['temp','temperature','inner','peakInner'].includes(key)) return ramps.temperature;
    if (key==='rw'||key==='net') return ramps.signed;
    if (key==='insulationK') return ramps.insulationK;
    if (key==='insulation') return ramps.insulation;
    if (key==='velocity'||key==='maxV') return ramps.velocity;
    if (key.startsWith('heat')) return ramps.energy;
    if (key.startsWith('wall')||key.startsWith('bulk')) return ramps.exposure;
    if (key==='fixedTreatment'||key.startsWith('lr')) return ramps.treatment;
    return ramps.water;
  }
  // Suppress floating-point remnants at exact multiples of 5 °C.
  function temperatures(min,max) {
    const low=Math.floor(min/5+1e-9)*5;
    return [low,Math.max(low+5,Math.ceil(max/5-1e-9)*5)];
  }
  return {get,temperatures};
})();
