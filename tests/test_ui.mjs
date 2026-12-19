import { spawn } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const base = process.env.UI_TEST_URL;
if (!base) throw Error('Run tests/ui_fixture.py to start the synthetic test server.');
const chrome = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe';
const profile = await mkdtemp(join(tmpdir(), 'screenroom-chrome-'));
const child = spawn(chrome, ['--headless=new','--no-first-run','--no-default-browser-check',
  '--disable-background-networking','--disable-component-update','--autoplay-policy=no-user-gesture-required',
  '--remote-debugging-pipe','--user-data-dir='+profile,'about:blank'],
  { windowsHide:true, stdio:['ignore','ignore','ignore','pipe','pipe'] });
const sleep = ms => new Promise(resolve => setTimeout(resolve,ms));
let id=0, sessionId, buffer='', launchError;
const pending=new Map(), errors=[];
child.on('error',e=>launchError=e);
child.stdio[4].setEncoding('utf8');
child.stdio[4].on('data',chunk=>{
  buffer+=chunk;let end;
  while((end=buffer.indexOf('\0'))!==-1){
    const m=JSON.parse(buffer.slice(0,end));buffer=buffer.slice(end+1);
    if(m.method==='Runtime.exceptionThrown')errors.push(m.params.exceptionDetails.text);
    if(m.id&&pending.has(m.id)){
      const p=pending.get(m.id);pending.delete(m.id);clearTimeout(p.timer);
      if(m.error)p.reject(Error(m.error.message));else p.resolve(m.result);
    }
  }
});
function send(method,params={},root=false){
  if(launchError)return Promise.reject(launchError);
  const n=++id;
  return new Promise((resolve,reject)=>{
    const timer=setTimeout(()=>{pending.delete(n);reject(Error('Timed out '+method))},12000);
    pending.set(n,{resolve,reject,timer});
    child.stdio[3].write(JSON.stringify({id:n,method,params,...(!root&&sessionId?{sessionId}:{})})+'\0');
  });
}
async function evaluate(expression){
  const r=await send('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
  if(r.exceptionDetails)throw Error(r.exceptionDetails.text);
  return r.result.value;
}
async function until(fn,label,timeout=20000){
  const end=Date.now()+timeout;
  while(Date.now()<end){try{const v=await fn();if(v)return v}catch{}await sleep(100)}
  throw Error('Timed out: '+label);
}
function assert(value,label){if(!value)throw Error(label)}
async function touch(x,y){
  await send('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[{x,y}]});
  await sleep(40);
  await send('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
}
async function click(selector){
  const r=await evaluate('(()=>{const r=document.querySelector('+JSON.stringify(selector)+').getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2}})()');
  await touch(r.x,r.y);
}
try{
  await send('Browser.getVersion',{},true);
  const target=await send('Target.createTarget',{url:'about:blank'},true);
  ({sessionId}=await send('Target.attachToTarget',{targetId:target.targetId,flatten:true},true));
  await send('Page.enable');await send('Runtime.enable');
  await send('Emulation.setDeviceMetricsOverride',{width:430,height:850,deviceScaleFactor:1,mobile:true});
  await send('Emulation.setTouchEmulationEnabled',{enabled:true,maxTouchPoints:5});
  await send('Page.navigate',{url:base});
  await until(()=>evaluate("document.querySelectorAll('.movie-card').length===3"),'library rendering');
  await evaluate("document.querySelector('#search').value='Beta';document.querySelector('#search').dispatchEvent(new Event('input'))");
  assert(await evaluate("document.querySelectorAll('.movie-card').length===1 && document.querySelector('.card-title').textContent==='Beta Film'"),'Search failed');
  await evaluate("document.querySelector('#search').value='';document.querySelector('#search').dispatchEvent(new Event('input'))");
  await click('#photos-tab');
  await until(()=>evaluate("document.querySelectorAll('.photo-card').length===2"),'photo gallery');
  await evaluate("document.querySelector('#search').value='Blue';document.querySelector('#search').dispatchEvent(new Event('input'))");
  assert(await evaluate("document.querySelectorAll('.photo-card').length===1"),'Photo search failed');
  await evaluate("document.querySelector('#search').value='';document.querySelector('#search').dispatchEvent(new Event('input'));document.querySelector('.photo-card').click()");
  await until(()=>evaluate("document.querySelector('#photo-viewer').open && document.querySelector('#photo-image').naturalWidth>0"),'photo viewer');
  assert(await evaluate("document.querySelector('#photo-title').textContent==='Amber Photo'"),'Wrong first photo');
  await evaluate("document.querySelector('#next-photo').click()");
  await until(()=>evaluate("document.querySelector('#photo-title').textContent==='Blue Photo' && document.querySelector('#photo-image').naturalWidth>0"),'next photo');
  await evaluate("document.querySelector('#previous-photo').click();document.querySelector('#close-photo').click()");
  await click('#movies-tab');
  await click('#feature-play');
  await until(()=>evaluate("!document.querySelector('#video').paused && document.querySelector('#video').currentTime>0.5"),'direct playback');
  assert(await evaluate("getComputedStyle(document.querySelector('#tap-layer')).webkitTapHighlightColor==='rgba(0, 0, 0, 0)'"),'Player tap highlight is visible');
  await evaluate("document.querySelector('#video').currentTime=25");
  await until(()=>evaluate("Math.abs(document.querySelector('#video').currentTime-25)<2"),'initial seek');
  await evaluate("document.querySelector('#settings').click();document.querySelector('#skip').value='15';document.querySelector('#skip').dispatchEvent(new Event('change'));document.querySelector('#close-settings').click()");
  assert(await evaluate("JSON.parse(localStorage.getItem('screenroom.prefs')).skip===15"),'Skip setting not saved');
  const rect=await evaluate("(()=>{const r=document.querySelector('#player').getBoundingClientRect();return {x:r.x,y:r.y,w:r.width,h:r.height}})()");
  await touch(rect.x+rect.w*.8,rect.y+rect.h*.42);await sleep(500);
  assert(await evaluate("document.querySelector('#player').classList.contains('is-hidden')"),'Single tap did not hide controls');
  await touch(rect.x+rect.w*.8,rect.y+rect.h*.42);await sleep(500);
  assert(await evaluate("!document.querySelector('#player').classList.contains('is-hidden')"),'Single tap did not show controls');
  const before=await evaluate("document.querySelector('#video').currentTime");
  await touch(rect.x+rect.w*.8,rect.y+rect.h*.42);await sleep(70);await touch(rect.x+rect.w*.8,rect.y+rect.h*.42);
  await until(()=>evaluate("document.querySelector('#video').currentTime>"+(before+13)),'double-tap forward');
  const after=await evaluate("document.querySelector('#video').currentTime");
  await touch(rect.x+rect.w*.2,rect.y+rect.h*.42);await sleep(70);await touch(rect.x+rect.w*.2,rect.y+rect.h*.42);
  await until(()=>evaluate("document.querySelector('#video').currentTime<"+(after-13)),'double-tap rewind');
  await evaluate("document.querySelector('#speed').value='1.5';document.querySelector('#speed').dispatchEvent(new Event('change'));document.querySelector('#volume').value='.35';document.querySelector('#volume').dispatchEvent(new Event('input'))");
  assert(await evaluate("document.querySelector('#video').playbackRate===1.5 && Math.abs(document.querySelector('#video').volume-.35)<.01"),'Speed or volume failed');
  await evaluate("document.querySelector('#seek').value=40;document.querySelector('#seek').dispatchEvent(new Event('input'));document.querySelector('#seek').dispatchEvent(new Event('change'));document.querySelector('#video').pause()");
  await until(()=>evaluate("Math.abs(document.querySelector('#video').currentTime-40)<1"),'progress bar seek');
  await evaluate("window.dispatchEvent(new Event('pagehide'))");
  const alphaId=await evaluate("location.hash");
  await send('Page.reload');
  await until(()=>evaluate("document.querySelector('#video').readyState>=2 && document.querySelector('#video').currentTime>=39"),'resume after reload');
  assert(await evaluate("location.hash==="+JSON.stringify(alphaId)),'Watch route lost');
  await evaluate("showControls()");
  await click('#fullscreen');
  await sleep(500);
  const full=await evaluate("!!(document.fullscreenElement||document.webkitFullscreenElement)");
  if(full)await evaluate("document.exitFullscreen()");
  await evaluate("location.hash=''");
  await until(()=>evaluate("!document.querySelector('#library-view').hidden"),'back to library');
  await evaluate("document.querySelectorAll('.movie-card')[1].click()");
  await until(()=>evaluate("document.querySelector('#video').getAttribute('src')?.startsWith('/media/prepared/') && document.querySelector('#video').readyState>=2"),'MKV preparation and playback',60000);
  assert(await evaluate("document.querySelector('#audio').options.length===2 && document.querySelector('#subtitles').options.length===2"),'Track controls missing');
  await evaluate("document.querySelector('#subtitles').value=document.querySelector('#subtitles').options[1].value;document.querySelector('#subtitles').dispatchEvent(new Event('change'))");
  await until(()=>evaluate("document.querySelector('video track')?.readyState===2"),'subtitle loading');
  assert(errors.length===0,'Browser exceptions: '+errors.join(','));
  console.log('Passed simulated tablet search, playback, double-tap skip, seek, speed, volume, resume, MKV and subtitles.');
  console.log('Fullscreen observed: '+full+'; physical orientation and tablet hardware were not tested.');
}finally{
  await send('Browser.close',{},true).catch(()=>{});
  child.kill();await sleep(700);
  await rm(profile,{recursive:true,force:true,maxRetries:5,retryDelay:200}).catch(()=>{});
}
